"""Verify a sealed Actions build on the maintainer's Linux host and publish privately.

Run from the matching public workflow checkout. No GitHub write token enters CI.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

CI = Path(__file__).resolve().parent
REPOS = {"mywinc/my_winc_pub", "mywinc/my_winc_android_pub"}
WORKFLOW = ".github/workflows/candidate.yml"
LIMIT = 3 * 1024**3
COMMON = {"commit.txt", "SHA256SUMS"}
DESKTOP = COMMON | {
    "MyWinc-Windows-x64-Portable.zip", "MyWinc-OpenSSH-Windows-x64-Portable.zip",
    "MyWinc-macOS-Universal-Portable.zip", "MyWinc-Linux-x64-Portable.tar.gz",
    "mywinc-relay-linux-x64.tar.gz", "mywinc.claude-code.zip", "mywinc.codex.zip",
    "cargo-dependencies.tsv", "cargo-licenses.zip", "native-dependencies.json",
    "openssh-imports.txt", "macos-imports.json", "runtime-imports.tsv",
}
ANDROID = COMMON | {
    "dependencies.json", "NOTICES.txt", "LICENSE", "verification-metadata.xml",
    "tablet-preview.zip",
}


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def state_value(path, pattern):
    entry = path.lstat()
    require(stat.S_ISREG(entry.st_mode) and entry.st_uid == os.getuid()
            and not entry.st_mode & 0o077 and entry.st_size <= 512,
            "状态文件必须属于当前用户且仅限本人读取。")
    value = path.read_text(encoding="ascii").strip()
    require(re.fullmatch(pattern, value), "状态文件格式不正确。")
    return value


def public_checkout():
    origin = subprocess.check_output(
        ["git", "remote", "get-url", "origin"], stderr=subprocess.DEVNULL,
        text=True, timeout=15).strip()
    repo, = [repo for repo in REPOS if origin == f"https://github.com/{repo}.git"]
    require(CI.parent == Path.cwd(), "请从发布工作流仓库根目录运行。")
    return repo


class GitHub:
    def __init__(self):
        account = os.environ.get("MYWINC_GITAS_ACCOUNT", "")
        require(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", account),
                "请先设置 MYWINC_GITAS_ACCOUNT。")
        profile = Path("/etc/profile").read_text()
        alias = re.search(r"(?m)^alias pm='([^'\n]+)'", profile)
        require(alias, "找不到系统 pm 代理配置。")
        self.command = [*shlex.split(alias[1]), "gitas", "-a", account, "gh"]
        self.env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1",
                        GIT_TERMINAL_PROMPT="0", GH_NO_UPDATE_NOTIFIER="1")

    def invoke(self, *args, output=subprocess.PIPE, timeout=120):
        # Never echo CLI diagnostics or untrusted response bodies. The local proxy
        # occasionally exits with 22 even when the child completed successfully.
        try:
            result = subprocess.run([*self.command, *args], env=self.env,
                                    stdout=output, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        if result.returncode in (0, 22):
            return result.stdout
        return None

    def read(self, endpoint):
        for wait in (0, 2, 5):
            time.sleep(wait)
            raw = self.invoke("api", "--hostname", "github.com", endpoint)
            try:
                obj = json.loads(raw or b"")
            except (ValueError, UnicodeError):
                continue
            # An annotated Git tag has a genuine "message" alongside its object.
            if isinstance(obj, list) or isinstance(obj, dict) and (
                "message" not in obj or ("object" in obj and "sha" in obj and "tag" in obj)
            ):
                return obj
        raise SystemExit("GitHub 读取失败，请检查网络及仓库权限。未重试写操作。")

    def tag(self, repo, tag, expected):
        ref = self.read(f"repos/{repo}/git/ref/tags/{tag}")
        require(ref["ref"] == "refs/tags/" + tag, "标签名称不符。")
        obj = ref["object"]
        if obj["type"] == "tag":
            obj = self.read(f"repos/{repo}/git/tags/{obj['sha']}")["object"]
        require(obj["type"] == "commit" and obj["sha"] == expected,
                "标签未指向调度时核准的提交。")

    def private_target(self, repo, tag, sha):
        meta = self.read(f"repos/{repo}")
        require(meta["full_name"] == repo and meta["visibility"] == "private"
                and meta["private"] and meta["permissions"]["push"],
                "目标仓库不再是已授权的私有仓库。")
        self.tag(repo, tag, sha)

    def releases(self, repo, tag):
        result = []
        page = 1
        while True:
            records = self.read(f"repos/{repo}/releases?per_page=100&page={page}")
            result.extend(record for record in records if record["tag_name"] == tag)
            if len(records) < 100:
                return result
            page += 1

    def verify_run(self, repo, tag, run_id, sha):
        meta = self.read(f"repos/{repo}")
        require(meta["full_name"] == repo and meta["visibility"] == "public",
                "工作流仓库不符。")
        self.tag(repo, tag, sha)
        run = self.read(f"repos/{repo}/actions/runs/{run_id}")
        require(run["id"] == int(run_id) and run["repository"]["full_name"] == repo
                and run["head_repository"]["full_name"] == repo
                and run["path"] == WORKFLOW and run["event"] == "push"
                and run["head_branch"] == tag and run["head_sha"] == sha
                and run["status"] == "completed" and run["conclusion"] == "success",
                "工作流身份或版本不符，或本次构建未成功。")

    def download(self, repo, run_id, name, root):
        label = "sealed-" + name
        listing = self.read(f"repos/{repo}/actions/runs/{run_id}/artifacts?name={label}")
        require(listing["total_count"] == 1, "缺少唯一的加密发行文件。")
        artifact, = listing["artifacts"]
        size = artifact["size_in_bytes"]
        require(artifact["name"] == label and not artifact["expired"]
                and 0 < size <= LIMIT and re.fullmatch(r"sha256:[a-f0-9]{64}", artifact.get("digest") or ""),
                "发行文件已过期、缺少摘要或大小异常。")
        archive = root / "sealed.zip"
        for delay in (0, 3, 8):
            time.sleep(delay)
            with archive.open("wb") as stream:
                self.invoke("api", "--hostname", "github.com",
                            f"repos/{repo}/actions/artifacts/{artifact['id']}/zip",
                            output=stream, timeout=900)
            if archive.stat().st_size == size and "sha256:" + sha256(archive) == artifact["digest"]:
                break
        else:
            raise SystemExit("下载失败或 GitHub 提供的 SHA-256 与文件不符。")
        incoming = root / "incoming"
        incoming.mkdir()
        with zipfile.ZipFile(archive) as zipped:
            entry, = zipped.infolist()
            require(entry.orig_filename == name + ".gpg" and 0 < entry.file_size <= LIMIT
                    and not stat.S_ISLNK(entry.external_attr >> 16), "加密发行文件结构异常。")
            with zipped.open(entry) as src, (incoming / entry.filename).open("xb") as dst:
                shutil.copyfileobj(src, dst)
        print("已核对工作流身份和密文摘要。", flush=True)


def unpack(root, name, args, repo, source, workflow):
    (root / "source.sha").write_text(source + "\n", encoding="ascii")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL") if k in os.environ}
    env.update(GITHUB_REPOSITORY=repo, GITHUB_REF_NAME=args.public_tag, GITHUB_RUN_ID=args.run_id,
               GITHUB_SHA=workflow, TRANSFER_KEY=state_value(args.state / "transfer.key", "[0-9a-f]{64}"))
    result = subprocess.run([sys.executable, "-I", str(CI / "transfer.py"), "unpack", name + "=dist"],
                            env=env, cwd=root, capture_output=True, timeout=600)
    require(result.returncode == 0, "密文解包失败，请核对本次调度的状态目录。")
    return root / "work" / "dist"


def validate(dist, expected, source):
    require(dist.is_dir() and not dist.is_symlink()
            and {p.name for p in dist.iterdir()} == expected, "发行文件清单不符。")
    for path in dist.iterdir():
        require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size < 2**31,
                "发行包中存在无效的附件。")
    require((dist / "commit.txt").stat().st_size <= 64
            and (dist / "commit.txt").read_text(encoding="ascii").strip() == source,
            "发行包来自其他提交。")
    manifest = dist / "SHA256SUMS"
    require(manifest.stat().st_size <= 65536, "校验文件过大。")
    rows = manifest.read_text(encoding="ascii").splitlines()
    digests = {name: sha256(dist / name) for name in sorted(expected)}
    require(sorted(rows) == sorted(f"{h}  {name}" for name, h in digests.items()
                                   if name != "SHA256SUMS"), "发行附件摘要不符。")
    return digests


def missing_assets(release, digests, dist):
    assets = release["assets"]
    names = {a["name"] for a in assets}
    require(len(assets) == len(names) and names <= set(digests), "远端附件清单异常，已停止发布。")
    for asset in assets:
        name = asset["name"]
        require(asset["state"] == "uploaded" and asset["size"] == (dist / name).stat().st_size
                and asset.get("digest") == "sha256:" + digests[name], "远端附件摘要不符，已停止发布。")
    return sorted(set(digests) - names)


def draft_marker(args, repo, source, workflow, creating):
    # A state directory belongs to one run. A release with the same tag alone
    # never authorizes a resume. Preserve the marker across ambiguous writes.
    scope = f"{repo}@{source}/{args.tag}/{args.run_id}/{workflow}"
    path = args.state / "publication"
    if creating:
        require(not path.exists(), "上一次创建结果不明，请先核对私仓草稿。")
        with path.open("x", encoding="ascii") as out:
            out.write(scope + "\n" + secrets.token_hex(16) + "\n")
            out.flush()
            os.fsync(out.fileno())
    require(path.is_file(), "已有同名发布或草稿，未覆盖。")
    marker = state_value(path, re.escape(scope) + r"\n[0-9a-f]{32}").splitlines()[1]
    return "<!-- mywinc-" + marker + " -->"


def publish(gh, repo, args, source, workflow, dist, digests, android):
    tag = args.tag
    rc = "-rc." in tag
    title = ("MyWinc Android " if android else "MyWinc ") + tag
    note = ("手机和平板共用同一份签名 APK。" if android else
            "提供 Windows、macOS 和 Linux 便携包。Windows OpenSSH 建议使用密钥登录。")
    gh.private_target(repo, tag, source)
    matches = gh.releases(repo, tag)
    marker = draft_marker(args, repo, source, workflow, not matches)
    note += f"请用 SHA256SUMS 核对下载的附件。\n\n源码提交 `{source}`，构建编号 `{args.run_id}`。\n\n{marker}"
    if not matches:
        print("已验证发行清单，正在创建私仓草稿。", flush=True)
        gh.invoke("release", "create", tag, "-R", repo, "--draft", "--verify-tag",
                  *(["--prerelease"] if rc else []), "--title", title, "--notes", note)
        # Never replay creation on an ambiguous result. Reconcile with GitHub first.
        for wait in (0, 3, 8):
            time.sleep(wait)
            matches = gh.releases(repo, tag)
            if matches:
                break
    require(len(matches) == 1, "无法确认唯一草稿，未重复创建。")
    draft = matches[0]
    require(draft["draft"] and draft["body"] == note and draft["prerelease"] == rc,
            "草稿与本次发布不匹配。")
    draft_id = args.state / "draft-id"
    if not draft_id.exists():
        with draft_id.open("x", encoding="ascii") as out:
            out.write(str(draft["id"]) + "\n")
    require(state_value(draft_id, "[1-9][0-9]*") == str(draft["id"]), "私仓草稿编号已改变。")
    endpoint = f"repos/{repo}/releases/{draft['id']}"
    # Never clobber an asset. A failed batch can only be resumed with matching
    # uploaded digests and the same local receipt, tag, workflow and run.
    for delay in (0, 5):
        time.sleep(delay)
        missing = missing_assets(draft, digests, dist)
        if not missing:
            break
        print(f"正在上传 {len(missing)} 个私仓附件。", flush=True)
        gh.private_target(repo, tag, source)
        gh.invoke("release", "upload", tag, "-R", repo,
                  *(str(dist / name) for name in missing), timeout=1200)
        draft = gh.read(endpoint)
        require(draft["draft"] and draft["tag_name"] == tag and draft["body"] == note,
                "草稿在上传期间发生变化。")
    gh.private_target(repo, tag, source)
    current = gh.read(endpoint)
    require(current["draft"] and current["tag_name"] == tag and current["body"] == note
            and current["prerelease"] == rc, "草稿已变化，未发布。")
    require(not missing_assets(current, digests, dist), "附件未上传完成，请保留状态目录重试。")
    receipt = args.state / "verified.json"
    if not receipt.exists():
        with receipt.open("x", encoding="ascii") as output:
            json.dump(digests, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
    info = receipt.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077 and 0 < info.st_size <= 65536
            and json.loads(receipt.read_text(encoding="ascii")) == digests, "已保存的附件记录不符。")
    gh.invoke("api", "--hostname", "github.com", "--method", "PATCH", endpoint,
              "-F", "draft=false", *(["-f", "make_latest=false"] if rc else []))
    final = gh.read(endpoint)
    require(not final["draft"] and final["tag_name"] == tag and final["prerelease"] == rc
            and marker in final["body"], "GitHub 未确认发布，请检查私仓中的草稿。")
    require(not missing_assets(final, digests, dist), "远端附件清单不完整。")
    print(f"已验证 {len(digests)} 个附件。https://github.com/{repo}/releases/tag/{tag}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("run_id")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--sign-android", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[0-9]+)?", args.tag)
            and re.fullmatch("[1-9][0-9]*", args.run_id), "标签或构建编号无效。")
    state = args.state.lstat()
    require(args.state.is_absolute() and stat.S_ISDIR(state.st_mode)
            and state.st_uid == os.getuid() and not state.st_mode & 0o077,
            "请提供当前用户专用的绝对状态目录。")
    lock = os.open(args.state, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    source = state_value(args.state / "source.sha", "[0-9a-f]{40}")
    workflow = state_value(args.state / "workflow.sha", "[0-9a-f]{40}")
    require(state_value(args.state / "run.id", "[1-9][0-9]*") == args.run_id,
            "构建编号与调度记录不符。")
    repo = public_checkout()
    target = repo[:-4]
    android = repo == "mywinc/my_winc_android_pub"
    require(android or not args.sign_android, "非 Android 包不能使用签名开关。")
    name = "unsigned" if android else "release"
    gh = GitHub()
    record = args.state / "public.tag"
    args.public_tag = (state_value(record, re.escape(args.tag) + r"(?:\+ci\.[1-9][0-9]*)?")
                       if record.exists() else args.tag)
    gh.verify_run(repo, args.public_tag, args.run_id, workflow)
    gh.private_target(target, args.tag, source)
    with tempfile.TemporaryDirectory(prefix="mywinc-publish-") as directory:
        root = Path(directory)
        gh.download(repo, args.run_id, name, root)
        dist = unpack(root, name, args, repo, source, workflow)
        digests = validate(dist, ANDROID | {"unsigned.apk"} if android else DESKTOP, source)
        if android and not args.sign_android:
            print("已验证未签名 APK、提交和全部附件摘要，未签名或发布。")
            return
        if android:
            signed = subprocess.run([sys.executable, "-I", str(CI / "sign.py"), str(dist), args.tag],
                                    capture_output=True, timeout=300)
            require(signed.returncode == 0, "Android 签名未通过，未上传附件。")
            digests = validate(dist, ANDROID | {"my_winc_android.apk", "signature.txt"}, source)
        publish(gh, target, args, source, workflow, dist, digests, android)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"发布未完成（{type(error).__name__}），请检查本地状态和远端记录。") from None
