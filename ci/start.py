"""Start a private release build from the two pinned, reviewed Git revisions."""
import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish import GitHub, public_checkout, require, write_once, WORKFLOW

NAMES = {"SOURCE_ARCHIVE", "SOURCE_TREE", "TRANSFER_KEY"}


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL, text=True).strip()


@contextmanager
def dispatch_lock(repo):
    # Repo secrets are shared by every tag, including across local checkouts.
    path = Path.home() / ".local/state/mywinc-release/.locks" / repo.split("/")[1]
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "调度锁目录必须仅当前用户可读写。")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("该仓库已有调度在写入临时配置，请稍后再试。") from None
        yield
    finally:
        os.close(fd)


def find_run(gh, repo, workflow, public_tag):
    endpoint = (f"repos/{repo}/actions/workflows/candidate.yml/runs"
                f"?event=push&head_sha={workflow}&per_page=100")
    matches = []
    page = 1
    while True:
        data = gh.read(f"{endpoint}&page={page}")
        for item in data["workflow_runs"]:
            if item["head_branch"] != public_tag:
                continue
            require(item["head_sha"] == workflow and item["path"] == WORKFLOW
                    and item["event"] == "push" and item["repository"]["full_name"] == repo
                    and item["head_repository"]["full_name"] == repo
                    and type(item["id"]) is int and item["id"] > 0, "候选构建来源不符。")
            matches.append(str(item["id"]))
        if page * 100 >= data["total_count"]:
            break
        require(page < 10, "同一工作流提交下的构建过多，请先核对运行记录。")
        page += 1
    require(len(matches) <= 1, "同一标签存在多个构建，无法自动选择。")
    return matches[0] if matches else None


def secret_names(gh, repo):
    result = gh.read(f"repos/{repo}/actions/secrets?per_page=100")
    require(result["total_count"] == len(result["secrets"]), "请先核对仓库密钥配置。")
    return {s["name"] for s in result["secrets"]}


def managed(gh, *args, data=None):
    result = subprocess.run([*gh.command[:-1], *args], input=data, capture_output=True,
                            env=gh.env, timeout=100)
    require(result.returncode in (0, 22), "GitHub 操作失败，请检查授权和网络。")


def cleanup(gh, repo, owned):
    for attempt in range(3):
        for name in owned:
            gh.invoke("api", "-X", "DELETE", f"repos/{repo}/actions/secrets/{name}")
        if not secret_names(gh, repo).intersection(owned):
            print("已确认本次临时配置全部移除。", flush=True)
            return
        time.sleep(2)
    raise SystemExit("未能确认清理，请立即核对当前公仓的临时密钥。")


def archive_url(gh, target, source):
    query = ('query($repo:String!,$sha:GitObjectID!){repository(owner:"mywinc",name:$repo)'
             '{object(oid:$sha){... on Commit{tarballUrl}}}}')
    raw = gh.invoke("api", "graphql", "-f", "query=" + query, "-f", "repo=" + target.split("/")[1],
                    "-f", "sha=" + source, "--jq", ".data.repository.object.tarballUrl")
    link = (raw or b"").strip()
    prefix = f"https://codeload.github.com/{target}/legacy.tar.gz/{source}?".encode()
    require(link.startswith(prefix) and len(link) > len(prefix) and not any(c <= 32 for c in link),
            "无法获取指定提交的临时归档。")
    return link


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    require(1 <= args.attempt <= 9999, "构建次数不在允许范围内。")
    public_tag = args.tag if args.attempt == 1 else f"{args.tag}+ci.{args.attempt}"
    tag = args.tag
    os.umask(0o077)
    require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[0-9]+)?", tag), "版本标签格式错误。")
    repo = public_checkout()
    target = repo[:-4]
    private = Path.cwd().parent / target.split("/")[1]
    require(git("-C", str(private), "remote", "get-url", "origin") == f"https://github.com/{target}.git",
            "需要在同一父目录下检出对应的私有仓库。")
    require(git("branch", "--show-current") == "main" and not git("status", "--porcelain"),
            "仅从已复核且干净的 main 调度。")
    require(args.state.is_absolute() and not args.state.exists() and
            not any(p == args.state.resolve() or p in args.state.resolve().parents
                    for p in (Path.cwd(), private.resolve())), "请指定仓库外未使用的绝对路径。")
    source = git("-C", str(private), "rev-parse", f"refs/tags/{tag}^{{commit}}")
    tree = git("-C", str(private), "rev-parse", f"{source}^{{tree}}")
    workflow = git("rev-parse", "HEAD")
    gh = GitHub()
    gh.private_target(target, tag, source)
    require(not gh.releases(target, tag), "私仓中已有同名发布。")
    meta = gh.read(f"repos/{repo}")
    require(meta["full_name"] == repo and meta["visibility"] == "public" and meta["permissions"]["push"]
            and gh.read(f"repos/{repo}/commits/main")["sha"] == workflow, "公仓不匹配。")
    refs = gh.read(f"repos/{repo}/git/matching-refs/tags/{public_tag}")
    ref = "refs/tags/" + public_tag
    require(all(entry["ref"] != ref for entry in refs) and not git("tag", "--list", public_tag),
            "不能覆盖已有标签。")
    flows = gh.read(f"repos/{repo}/actions/workflows")
    require(flows["total_count"] == 2 and {x["path"] for x in flows["workflows"] if x["state"] == "active"}
            == {WORKFLOW, ".github/workflows/verify.yml"}, "请先复核公仓的工作流。")
    with dispatch_lock(repo):
        require(not NAMES.intersection(secret_names(gh, repo)), "有在用的同名配置，不能覆盖。")
        args.state.mkdir(mode=0o700, parents=True)
        key = secrets.token_hex(32)
        for file, text in (("source.sha", source), ("workflow.sha", workflow),
                           ("public.tag", public_tag), ("transfer.key", key)):
            write_once(args.state / file, text)
        managed(gh, "git", "tag", "-a", public_tag, workflow, "-m", f"MyWinc release checks {public_tag}")
        require(git("rev-parse", f"{ref}^{{commit}}") == workflow, "本地标签不符。")
        print("已核对私仓标签和公仓工作流，正在调度。", flush=True)
        owned = set()
        try:
            for name, value in (("SOURCE_TREE", tree.encode()), ("TRANSFER_KEY", key.encode()),
                                ("SOURCE_ARCHIVE", None)):
                if value is None:
                    value = archive_url(gh, target, source)
                owned.add(name)
                managed(gh, "gh", "secret", "set", name, "-R", repo, data=value)
            require(owned <= secret_names(gh, repo), "临时配置不完整。")
            try:
                managed(gh, "git", "push", "origin", f"{ref}:{ref}")
            except (subprocess.TimeoutExpired, SystemExit):
                # The server may already have received the tag. Never re-push blindly.
                pass
            for attempt in range(14):
                run_id = find_run(gh, repo, workflow, public_tag)
                if run_id:
                    write_once(args.state / "run.id", run_id)
                    print(f"https://github.com/{repo}/actions/runs/{run_id}", flush=True)
                    return
                time.sleep(4)
            raise SystemExit("无法确认构建已排队，请核对公仓标签和 Actions 记录。")
        finally:
            if owned:
                cleanup(gh, repo, owned)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"调度中止（{type(error).__name__}），请核对公仓工作流和临时配置。") from None
