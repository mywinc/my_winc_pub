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


def write_once(path, value):
    # Never expose a truncated record after a crash, or replace an existing one.
    # The publisher holds the state directory lock throughout this operation.
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="ascii") as out:
        out.write(value + "\n")
        out.flush()
        os.fsync(out.fileno())
        os.link(out.name, path)
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def publication_record(args, repo, source, workflow, creating=False):
    scope = f"{repo}@{source}/{args.tag}/{args.run_id}/{workflow}"
    path = args.state / "publication"
    if creating:
        write_once(path, f"v2\n{scope}\n{secrets.token_hex(16)}")
    require(path.is_file(), "缺少本次发布记录，未覆盖同名发布。")
    lines = state_value(path, r"(?:v2\n)?" + re.escape(scope) + r"\n[0-9a-f]{32}").splitlines()
    # Legacy records were written immediately before 'gh release create'. They
    # cannot distinguish a prepared request from one accepted by GitHub.
    return "<!-- mywinc-" + lines[-1] + " -->", len(lines) == 2


def draft_marker(args, repo, source, workflow, creating):
    return publication_record(args, repo, source, workflow, creating)[0]


def read_receipt(path, names):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077 and 0 < info.st_size <= 65536, "附件记录权限或大小异常。")
    hashes = json.loads(path.read_text(encoding="ascii"))
    require(isinstance(hashes, dict) and set(hashes) == names
            and all(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h)
                    for h in hashes.values()), "已保存的附件记录不符。")
    return hashes


def missing_assets(release, names, digests=None, dist=None):
    assets = release["assets"]
    present = {a["name"] for a in assets}
    require(len(assets) == len(present) and present <= names, "远端附件清单异常，已停止发布。")
    for asset in assets:
        name = asset["name"]
        digest = asset.get("digest") or ""
        require(asset["state"] == "uploaded" and 0 < asset["size"] < 2**31
                and re.fullmatch("sha256:[a-f0-9]{64}", digest)
                and (digests is None or digest == "sha256:" + digests[name])
                and (dist is None or asset["size"] == (dist / name).stat().st_size),
                "远端附件摘要或大小不符，已停止发布。")
    return sorted(names - present)


class Publication:
    """Reconcile one run with one private release. Construction and lookup are read-only."""

    def __init__(self, gh, repo, args, source, workflow, android):
        self.gh, self.repo, self.args = gh, repo, args
        self.source, self.workflow = source, workflow
        self.names = ANDROID | {"my_winc_android.apk", "signature.txt"} if android else DESKTOP
        self.rc = "-rc." in args.tag
        self.title = ("MyWinc Android " if android else "MyWinc ") + args.tag
        self.note = ("手机和平板共用同一份签名 APK。" if android else
                     "提供 Windows、macOS 和 Linux 便携包。Windows OpenSSH 建议使用密钥登录。")
        self.note += (f"请用 SHA256SUMS 核对下载的附件。\n\n源码提交 `{source}`，"
                      f"构建编号 `{args.run_id}`。\n\n")
        self.request = args.state / "create-requested"
        self.record = args.state / "draft-id"
        self.receipt = args.state / "verified.json"
        self.marker, self.requested = None, False
        if os.path.lexists(args.state / "publication"):
            self.marker, self.requested = publication_record(args, repo, source, workflow)
        if os.path.lexists(self.request):
            require(self.marker and state_value(self.request, re.escape(self.marker)),
                    "请求记录与本次发布不匹配。")
            self.requested = True
        self.identifier = None
        if os.path.lexists(self.record):
            require(self.requested, "缺少原始创建请求，已停止发布。")
            self.identifier = int(state_value(self.record, "[1-9][0-9]*"))
        self.verified = None
        if os.path.lexists(self.receipt):
            require(self.identifier, "附件记录缺少草稿编号。")
            self.verified = read_receipt(self.receipt, self.names)

    def check_identity(self, item, identifier):
        require(self.marker and type(identifier) is int and identifier > 0
                and item["id"] == identifier and self.identifier in (None, identifier)
                and item["tag_name"] == self.args.tag and item["name"] == self.title
                and item["body"] == self.note + self.marker and item["prerelease"] is self.rc
                and type(item["draft"]) is bool, "私仓发布与本次调度的记录不符。")
        require(item["draft"] or self.verified, "无法确认已发布版本的原始附件记录。")

    def lookup(self):
        self.gh.private_target(self.repo, self.args.tag, self.source)
        # GitHub may have accepted a timed-out create or may not yet list a draft.
        for delay in ((0, 3, 8) if self.requested and not self.identifier else (0,)):
            time.sleep(delay)
            matches = self.gh.releases(self.repo, self.args.tag)
            if matches:
                break
        if not matches:
            require(not self.identifier, "已记录的私仓草稿消失，未重新创建。")
            return None
        require(len(matches) == 1 and self.requested, "发现不属于本次调度的同名发布或草稿。")
        identifier = matches[0]["id"]
        self.check_identity(matches[0], identifier)
        item = self.gh.read(f"repos/{self.repo}/releases/{identifier}")
        self.check_identity(item, identifier)
        missing = missing_assets(item, self.names, self.verified)
        require(not self.verified or not missing, "私仓附件与上次核验结果不同。")
        return item

    def describe(self, item):
        if item is None:
            if self.requested:
                raise SystemExit("创建结果仍不明确，未找到草稿。请人工核实后再决定是否使用 --retry-create。")
            print("已准备发布，尚未请求创建草稿。" if self.marker else "尚未开始发布。")
        elif item["draft"]:
            count = len(item["assets"])
            status = "已与本地摘要逐项核对。" if self.verified else "尚无完整校验记录，需恢复发布以核对内容。"
            print(f"已找到本次草稿，包含 {count}/{len(self.names)} 个附件。{status}")
        else:
            print(f"已复核私仓发布 https://github.com/{self.repo}/releases/tag/{self.args.tag}")

    def create(self):
        args = self.args
        require(not self.identifier, "已关联的草稿不能重复创建。")
        require(not self.requested or args.retry_create,
                "上次创建结果未知，请先使用 --check-only 核对，确认不存在后才能使用 --retry-create。")
        if not self.marker:
            self.marker = draft_marker(args, self.repo, self.source, self.workflow, True)
        self.gh.private_target(self.repo, args.tag, self.source)
        require(not self.gh.releases(self.repo, args.tag), "私仓同名发布状态已变化，请重新核对。")
        if not os.path.lexists(self.request):
            write_once(self.request, self.marker)
        state_value(self.request, re.escape(self.marker))
        self.requested = True
        print("已验证发行清单，正在创建私仓草稿。", flush=True)
        self.gh.invoke("release", "create", args.tag, "-R", self.repo, "--draft", "--verify-tag",
                       *(["--prerelease"] if self.rc else []), "--title", self.title,
                       "--notes", self.note + self.marker)
        item = self.lookup()
        require(item, "无法确认草稿，请用 --check-only 核对。未重复创建。")
        return item


def publish(gh, repo, args, source, workflow, dist, digests, android):
    state = Publication(gh, repo, args, source, workflow, android)
    require(set(digests) == state.names and state.verified in (None, digests),
            "当前附件与预期清单或上次核验结果不符。")
    draft = state.lookup() or state.create()
    missing = missing_assets(draft, state.names, digests, dist)
    if not draft["draft"]:
        state.describe(draft)
        return
    if not state.identifier:
        write_once(state.record, str(draft["id"]))
        state.identifier = int(state_value(state.record, "[1-9][0-9]*"))
    state.check_identity(draft, state.identifier)
    endpoint = f"repos/{repo}/releases/{state.identifier}"
    # Address the checked ID directly. A tag lookup by 'gh release upload' could
    # select a different draft if someone created a duplicate after our check.
    if missing:
        print(f"正在上传 {len(missing)} 个私仓附件。", flush=True)
    for name in missing:
        gh.private_target(repo, args.tag, source)
        current = gh.read(endpoint)
        state.check_identity(current, state.identifier)
        require(current["draft"], "草稿状态已变化，已停止上传。")
        if name in missing_assets(current, state.names, digests, dist):
            gh.invoke("api", "--hostname", "github.com", "--method", "POST",
                      f"https://uploads.github.com/{endpoint}/assets?name={name}",
                      "-H", "Content-Type: application/octet-stream", "--input", str(dist / name),
                      timeout=1200)
    current = state.lookup()
    require(current["draft"], "草稿已变化，未发布。")
    require(not missing_assets(current, state.names, digests, dist),
            "附件未上传完成，请保留状态目录重试。")
    if not state.verified:
        write_once(state.receipt, json.dumps(digests, sort_keys=True))
    state.verified = read_receipt(state.receipt, state.names)
    require(state.verified == digests, "已保存的附件记录不符。")
    gh.invoke("api", "--hostname", "github.com", "--method", "PATCH", endpoint,
              "-F", "draft=false", *(["-f", "make_latest=false"] if state.rc else []))
    final = gh.read(endpoint)
    state.check_identity(final, state.identifier)
    require(not final["draft"], "GitHub 未确认发布，请检查私仓中的草稿。")
    require(not missing_assets(final, state.names, digests, dist), "远端附件清单不完整。")
    print(f"已验证 {len(digests)} 个附件。https://github.com/{repo}/releases/tag/{args.tag}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("run_id")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--sign-android", action="store_true")
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument("--check-only", action="store_true",
                          help="Only reconcile release metadata and any saved hashes")
    recovery.add_argument("--retry-create", action="store_true",
                          help="Allow one new request after checking an uncertain draft creation")
    args = parser.parse_args()
    os.umask(0o077)
    require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[0-9]+)?", args.tag)
            and re.fullmatch("[1-9][0-9]*", args.run_id), "标签或构建编号无效。")
    state = args.state.lstat()
    require(args.state.is_absolute() and stat.S_ISDIR(state.st_mode)
            and state.st_uid == os.getuid() and not state.st_mode & 0o077,
            "请提供当前用户专用的绝对状态目录。")
    lock = os.open(args.state, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args)
    finally:
        os.close(lock)


def run(args):
    source = state_value(args.state / "source.sha", "[0-9a-f]{40}")
    workflow = state_value(args.state / "workflow.sha", "[0-9a-f]{40}")
    require(state_value(args.state / "run.id", "[1-9][0-9]*") == args.run_id,
            "构建编号与调度记录不符。")
    repo = public_checkout()
    target = repo[:-4]
    android = repo == "mywinc/my_winc_android_pub"
    require(android or not args.sign_android, "非 Android 包不能使用签名开关。")
    require(not (args.check_only and args.sign_android), "只读检查不能同时签名。")
    require(not args.retry_create or not android or args.sign_android,
            "Android 重试发布需显式启用 APK 签名。")
    name = "unsigned" if android else "release"
    gh = GitHub()
    record = args.state / "public.tag"
    args.public_tag = (state_value(record, re.escape(args.tag) + r"(?:\+ci\.[1-9][0-9]*)?")
                       if record.exists() else args.tag)
    gh.verify_run(repo, args.public_tag, args.run_id, workflow)
    gh.private_target(target, args.tag, source)
    # Re-check an accepted PATCH even if the encrypted artifact has expired.
    if args.check_only or args.retry_create or os.path.lexists(args.state / "draft-id"):
        publication = Publication(gh, target, args, source, workflow, android)
        item = publication.lookup()
        if args.check_only or (item and not item["draft"]):
            publication.describe(item)
            return
        require(not args.retry_create or (publication.requested and not item),
                "只有创建结果未知且未找到草稿时才可重试创建。已有草稿可直接恢复。")
    with tempfile.TemporaryDirectory(prefix="mywinc-publish-") as directory:
        root = Path(directory)
        gh.download(repo, args.run_id, name, root)
        dist = unpack(root, name, args, repo, source, workflow)
        digests = validate(dist, ANDROID | {"unsigned.apk"} if android else DESKTOP, source)
        if android and not args.sign_android:
            print("已验证未签名 APK、提交和全部附件摘要，未签名或发布。")
            return
        if android:
            signed = subprocess.run([sys.executable, "-I", "-B", str(CI / "sign.py"),
                                     str(dist), args.tag, source], capture_output=True, timeout=300)
            if signed.returncode:
                stages = {b"input": "输入套件", b"source": "私仓版本", b"tools": "签名工具",
                          b"identity": "包名和版本", b"credentials": "签名文件权限",
                          b"certificate": "正式证书", b"alignment": "APK 对齐", b"sign": "签名",
                          b"verify": "验签", b"manifest": "附件清单"}
                marker = re.fullmatch(rb"SIGN_FAILED:([a-z]+)", signed.stderr.strip())
                stage = stages.get(marker[1] if marker else None, "未知阶段")
                raise SystemExit(f"Android 签名未通过（{stage}），未上传附件。")
            digests = validate(dist, ANDROID | {"my_winc_android.apk", "signature.txt"}, source)
        publish(gh, target, args, source, workflow, dist, digests, android)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"发布未完成（{type(error).__name__}），请检查本地状态和远端记录。") from None
