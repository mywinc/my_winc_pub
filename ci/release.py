"""Start or resume one tagged build, verify its private release and remove its ciphertext."""
import argparse
import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

sys.dont_write_bytecode = True
CI = Path(__file__).resolve().parent
sys.path.insert(0, str(CI))
from publish import GitHub, Publication, WORKFLOW, public_checkout, require, state_value, write_once
from start import NAMES, dispatch_lock, find_run, secret_names

TAG = r"v[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[0-9]+)?"
DESKTOP_ARTIFACTS = {"source", "linux", "windows", "openssh", "verified-windows",
                     "mac-arm64", "mac-x86_64", "mac-verified", "release"}


def helper(name, *args):
    command = [sys.executable, "-I", "-B", str(CI / name), *map(str, args)]
    result = subprocess.run(command)
    require(result.returncode == 0, "本次操作未完成。请保留状态目录，核对上面的提示。")


def wait_for_run(gh, repo, public_tag, run_id, workflow):
    print(f"https://github.com/{repo}/actions/runs/{run_id}", flush=True)
    last = None
    failures = 0
    while True:
        try:
            run = gh.read(f"repos/{repo}/actions/runs/{run_id}")
        except SystemExit:
            failures += 1
            if failures >= 4:
                raise
            print("暂时无法读取运行记录，将继续等待。", flush=True)
            time.sleep(45)
            continue
        failures = 0
        require(run["id"] == int(run_id) and run["repository"]["full_name"] == repo
                and run["head_repository"]["full_name"] == repo and run["event"] == "push"
                and run["path"] == WORKFLOW and run["head_sha"] == workflow
                and run["head_branch"] == public_tag, "运行记录和本次调度不符。")
        if run["status"] == "completed":
            require(run["conclusion"] == "success", "构建未通过，未发布。请检查本次运行记录。")
            return
        if run["status"] != last:
            last = run["status"]
            print("构建正在运行。" if last == "in_progress" else "等待构建。", flush=True)
        time.sleep(40)


def published(gh, target, args, source, workflow, android):
    if not os.path.lexists(args.state / "draft-id"):
        return False
    publication = Publication(gh, target, args, source, workflow, android)
    item = publication.lookup()
    if not item or item["draft"]:
        return False
    publication.describe(item)
    return True


def cleanup(gh, repo, run_id, workflow, names):
    allowed = {"sealed-" + name for name in names}
    # Only use IDs returned by this run's endpoint. Never list or remove artifacts
    # across an entire repository, even if multiple runs use identical names.
    endpoint = f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"
    for attempt, delay in enumerate((0, 3, 8, 15)):
        time.sleep(delay)
        listing = gh.read(endpoint)
        require(len(listing["artifacts"]) == listing["total_count"], "本次附件列表不完整。")
        pending = []
        for entry in listing["artifacts"]:
            if entry["name"] not in allowed:
                continue
            related = entry.get("workflow_run") or {}
            require(related.get("id", int(run_id)) == int(run_id)
                    and related.get("head_sha", workflow) == workflow
                    and type(entry["id"]) is int and entry["id"] > 0,
                    "附件来源不匹配，已停止清理。")
            pending.append(entry["id"])
        if not pending:
            print("已核实本次指定的加密附件已移除。", flush=True)
            return
        if attempt < 3:
            for identifier in pending:
                gh.invoke("api", "--hostname", "github.com", "--method", "DELETE",
                          f"repos/{repo}/actions/artifacts/{identifier}")
    raise SystemExit("本次加密附件尚未清理完成。请使用同一状态目录重试。")


def recover_run(gh, repo, state, tag, public_tag, source, workflow):
    # Reconcile a lost push response without repushing the tag or rewriting secrets.
    state_value(state / "transfer.key", "[a-f0-9]{64}")
    with dispatch_lock(repo):
        require(not secret_names(gh, repo).intersection(NAMES),
                "仍有临时配置，请先核对上次调度和清理记录。")
        gh.private_target(repo[:-4], tag, source)
        gh.tag(repo, public_tag, workflow)
        run_id = find_run(gh, repo, workflow, public_tag)
        require(run_id, "未找到对应构建，请核对标签和 Actions 记录。未重新推送。")
        write_once(state / "run.id", run_id)
        print("已通过公仓和私仓标签恢复运行编号。", flush=True)


def run(args):
    require(re.fullmatch(TAG, args.tag), "版本标签格式错误。")
    require(args.state.is_absolute() and not args.state.is_symlink(), "请提供状态目录的绝对路径。")
    require(args.attempt is None or args.attempt >= 1, "调度次数需要大于零。")
    repo = public_checkout()
    android = repo == "mywinc/my_winc_android_pub"
    require(android or not args.sign_android, "只有 Android 发行包可使用签名开关。")
    if not args.state.exists():
        attempt = ["--attempt", args.attempt] if args.attempt is not None else []
        helper("start.py", args.tag, "--state", args.state, *attempt)
    directory = args.state.lstat()
    require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid()
            and not directory.st_mode & 0o077, "状态目录必须属于当前用户且仅限本人访问。")
    # Separate lock from publish.py's directory lock so the child can take its own.
    lock = os.open(args.state / "release.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        resume(args, repo, android)
    finally:
        os.close(lock)


def resume(args, repo, android):
    source = state_value(args.state / "source.sha", "[a-f0-9]{40}")
    workflow = state_value(args.state / "workflow.sha", "[a-f0-9]{40}")
    record = args.state / "public.tag"
    public_tag = state_value(record, re.escape(args.tag) + r"(?:\+ci\.[1-9][0-9]*)?") if record.exists() else args.tag
    if args.attempt is not None:
        expected = args.tag if args.attempt == 1 else f"{args.tag}+ci.{args.attempt}"
        require(public_tag == expected, "指定的调度次数与已有记录不符，请为新调度指定新状态目录。")
    gh = GitHub()
    target = repo[:-4]
    if not (args.state / "run.id").exists():
        recover_run(gh, repo, args.state, args.tag, public_tag, source, workflow)
    args.run_id = state_value(args.state / "run.id", "[1-9][0-9]*")
    wait_for_run(gh, repo, public_tag, args.run_id, workflow)
    gh.verify_run(repo, public_tag, args.run_id, workflow)
    gh.private_target(target, args.tag, source)
    done = published(gh, target, args, source, workflow, android)
    if not done:
        sign = ["--sign-android"] if args.sign_android else []
        helper("publish.py", args.tag, args.run_id, "--state", args.state, *sign)
    if not done and android and not args.sign_android:
        cleanup(gh, repo, args.run_id, workflow, {"source"})
        print("未启用 APK 签名，本次不清理未签名密文和传输密钥。")
        return
    if not done:
        require(published(gh, target, args, source, workflow, android), "未确认私仓发布，已保留状态。")
    names = {"source", "unsigned"} if android else DESKTOP_ARTIFACTS
    cleanup(gh, repo, args.run_id, workflow, names)
    key = args.state / "transfer.key"
    if key.exists():
        state_value(key, "[a-f0-9]{64}")
        key.unlink()
    print("本次发布完成，已删除本地临时传输密钥。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--attempt", type=int, help="Use a new state directory for each new attempt")
    parser.add_argument("--sign-android", action="store_true")
    os.umask(0o077)
    run(parser.parse_args())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("已停止等待。可用相同命令和状态目录继续，远端作业不会被取消。") from None
    except BlockingIOError:
        raise SystemExit("已有进程在处理此状态目录。") from None
    except Exception as error:
        raise SystemExit(f"未完成（{type(error).__name__}），请保留状态目录并检查运行记录。") from None
