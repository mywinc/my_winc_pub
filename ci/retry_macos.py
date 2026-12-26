"""Retry one unassigned macOS job. This command never creates a release."""
import argparse
import os
from pathlib import Path
import re
import stat
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish import GitHub, WORKFLOW, public_checkout, require, state_value
from release import TAG
from start import NAMES, cleanup, dispatch_lock, managed, secret_names

REPO = "mywinc/my_winc_pub"
BASE = "repos/" + REPO
MAC = {"mac (macos-26, arm64)", "mac (macos-26-intel, x86_64)"}


def capacity_job(gh, run_id, workflow):
    path = f"{BASE}/actions/runs/{run_id}"
    jobs = gh.read(path + "/jobs?filter=latest&per_page=100")
    items = jobs["jobs"]
    require(jobs["total_count"] == len(items) and all(j["status"] == "completed" for j in items),
            "请等待整次构建结束。")
    candidates = [j for j in items if j["conclusion"] not in ("success", "skipped")]
    require(len(candidates) == 1, "存在其他失败项或没有可重试的任务。")
    job = candidates[0]
    require(job["name"] in MAC and job["run_id"] == int(run_id)
            and job["head_sha"] == workflow and job["conclusion"] == "cancelled"
            and not job["runner_name"] and not job["steps"] and type(job["id"]) is int,
            "仅允许重试尚未分配运行器的 macOS 任务。")
    notes = gh.read(f"{BASE}/check-runs/{job['id']}/annotations")
    require(any("not acquired by Runner of type hosted" in note["message"] for note in notes),
            "GitHub 未确认托管运行器分配失败。")
    artifacts = gh.read(path + "/artifacts?per_page=100")
    required = {"sealed-source", "sealed-linux", "sealed-windows", "sealed-openssh",
                "sealed-verified-windows"}
    required.add("sealed-mac-x86_64" if "arm64" in job["name"] else "sealed-mac-arm64")
    names = [a["name"] for a in artifacts["artifacts"] if not a["expired"]]
    require(len(artifacts["artifacts"]) == artifacts["total_count"] and set(names) == required
            and len(names) == len(required), "构建附件已清理、过期或与预期不符，请用新编号重新构建。")
    return job["id"]


def retry(gh, state, tag):
    info = state.lstat()
    require(state.is_absolute() and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077 and re.fullmatch(TAG, tag), "请核对版本和状态目录。")
    source = state_value(state / "source.sha", "[0-9a-f]{40}")
    workflow = state_value(state / "workflow.sha", "[0-9a-f]{40}")
    public = state_value(state / "public.tag", re.escape(tag) + r"(?:\+ci\.[1-9][0-9]*)?")
    run_id = state_value(state / "run.id", "[1-9][0-9]*")
    path = f"{BASE}/actions/runs/{run_id}"
    gh.private_target(REPO[:-4], tag, source)
    gh.tag(REPO, public, workflow)
    run = gh.read(path)
    require(run["id"] == int(run_id) and run["repository"]["full_name"] == REPO
            and run["head_repository"]["full_name"] == REPO and run["head_sha"] == workflow
            and run["head_branch"] == public and run["path"] == WORKFLOW and run["event"] == "push"
            and run["status"] == "completed" and run["conclusion"] in ("cancelled", "failure"),
            "构建身份或状态不符。")
    job_id = capacity_job(gh, run_id, workflow)
    key = state_value(state / "transfer.key", "[0-9a-f]{64}")
    require(not NAMES.intersection(secret_names(gh, REPO)), "已有临时配置，未覆盖。")
    try:
        managed(gh, "gh", "secret", "set", "TRANSFER_KEY", "-R", REPO, data=key.encode("ascii"))
        require("TRANSFER_KEY" in secret_names(gh, REPO), "临时配置缺失。")
        current = gh.read(path)
        require(current["run_attempt"] == run["run_attempt"] and current["status"] == "completed",
                "运行记录已变化，未再次请求重试。")
        gh.invoke("api", "--method", "POST", f"{BASE}/actions/jobs/{job_id}/rerun")
        for delay in (0, 3, 5, 10, 15):
            time.sleep(delay)
            if gh.read(path)["run_attempt"] == run["run_attempt"] + 1:
                print(f"已请求重试，原运行编号不变。https://github.com/{REPO}/actions/runs/{run_id}")
                return
        raise SystemExit("未确认重试请求，请先核对 Actions 记录。没有重复提交。")
    finally:
        cleanup(gh, REPO, {"TRANSFER_KEY"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    require(public_checkout() == REPO, "仅适用于桌面工作流。")
    try:
        with dispatch_lock(REPO):
            retry(GitHub(), args.state, args.tag)
    except Exception as error:
        raise SystemExit(f"未能确认调度（{type(error).__name__}），请核对运行记录和临时配置。") from None
