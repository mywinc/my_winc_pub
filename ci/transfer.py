"""Exchange authenticated, encrypted build inputs between clean jobs of one run.

No checkout token or publishing credential is needed. Only this helper receives the
one-use transfer secret. Never pass secret values as command-line arguments.
"""
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

WORK = Path("work")
LIMIT = 3 * 1024**3
SOURCE_LIMIT = 512 * 1024**2
PHASE = "configuration"


def check(condition):
    if not condition:
        raise ValueError()


def scope():
    repo = os.environ["GITHUB_REPOSITORY"]
    ref = os.environ["GITHUB_REF_NAME"]
    run = os.environ["GITHUB_RUN_ID"]
    sha = os.environ["GITHUB_SHA"]
    check(repo in ("mywinc/my_winc_pub", "mywinc/my_winc_android_pub"))
    check(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[0-9]+)?(?:\+ci\.[1-9][0-9]*)?", ref))
    check(run.isdigit() and re.fullmatch("[0-9a-f]{40}", sha))
    return f"{repo}@{sha}/{ref}/{run}"


def git(*args):
    result = subprocess.run(["git", "-c", "core.autocrlf=false", *args],
                            cwd=WORK, check=True, capture_output=True)
    return result.stdout.decode("ascii").strip()


def initialize(tree):
    global PHASE
    PHASE = "source tree verification"
    git("init", "-q")
    git("add", "-f", "--", ".")
    if os.name == "nt":
        files = [p.relative_to(WORK).as_posix() for p in executables]
        for start in range(0, len(files), 40):
            git("update-index", "--chmod=+x", "--", *files[start:start + 40])
    check(git("write-tree") == tree)
    commit = git("-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                 "commit-tree", tree, "-m", "Verified snapshot")
    git("update-ref", "HEAD", commit)


def safe_parts(text):
    check("\\" not in text and ":" not in text and "\0" not in text)
    parts = text.split("/")
    check(all(p not in ("", ".", "..") and p.casefold() != ".git" and
              not p.endswith((" ", ".")) for p in parts))
    return parts


def extract(archive, root, *, strip=False):
    size = 0
    for entry in archive:
        check(entry.isdir() or entry.isreg())
        parts = safe_parts(entry.name)
        if entry.isdir():
            continue
        size += entry.size
        check(0 <= entry.size and size <= (SOURCE_LIMIT if strip else LIMIT))
        if strip:
            parts = parts[1:]
        check(parts)
        out = root.joinpath(*parts)
        out.parent.mkdir(parents=True, exist_ok=True)
        check(root.resolve() in out.resolve().parents)
        with archive.extractfile(entry) as src, out.open("xb") as dest:
            shutil.copyfileobj(src, dest)
        if entry.mode & 0o111:
            out.chmod(0o755)
            executables.append(out)
    check(size > 0)


def crypt(src, dst, *, encrypt):
    global PHASE
    PHASE = "encryption" if encrypt else "authenticated decryption"
    # Git for Windows bundles MSYS GnuPG, which expects POSIX paths. Avoid
    # mixing a native Windows home, an MSYS agent and backslash file names.
    msys = Path(os.environ.get("ProgramFiles", "")) / "Git/usr/bin"
    if os.name == "nt":
        gpg = msys / "gpg.exe"
        check(gpg.is_file() and (msys / "cygpath.exe").is_file())
    else:
        gpg = shutil.which("gpg") or next(
            str(p) for p in map(Path, ("/opt/homebrew/bin/gpg", "/usr/local/bin/gpg")) if p.is_file())

    def local(path):
        if os.name != "nt":
            return str(path)
        return subprocess.check_output([msys / "cygpath.exe", "-u", str(Path(path).resolve())],
                                       stderr=subprocess.PIPE, text=True).strip()

    with tempfile.TemporaryDirectory(dir="/tmp" if os.name == "posix" else ".") as home:
        env = dict(os.environ, GNUPGHOME=local(home))
        args = [gpg, "--no-options", "--batch", "--no-tty", "--pinentry-mode", "loopback",
                "--passphrase-fd", "0", "--no-symkey-cache", "--output", local(dst)]
        if encrypt:
            args += ["--symmetric", "--cipher-algo", "AES256", "--compress-algo", "none"]
        else:
            args += ["--decrypt"]
        try:
            result = subprocess.run([*args, local(src)], input=key + b"\n", env=env, capture_output=True)
            if result.returncode:
                for signal in (b"invalid option", b"No such file", b"Permission denied", b"agent",
                               b"Bad session key", b"Bad passphrase", b"invalid packet", b"IPC connect"):
                    if signal.lower() in result.stderr.lower():
                        print("Diagnostic GnuPG:", signal.decode("ascii"))
                raise ValueError()
            check(dst.is_file() and not dst.is_symlink() and 0 < dst.stat().st_size <= LIMIT)
        finally:
            if os.name == "nt" and (msys / "gpgconf.exe").is_file():
                subprocess.run([msys / "gpgconf.exe", "--kill", "gpg-agent"], env=env,
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=15)


def pack(name, folder, tree=""):
    global PHASE
    PHASE = "archive creation"
    sha = Path("source.sha").read_text().strip()
    check(re.fullmatch("[0-9a-f]{40}", sha))
    check(folder.is_dir() and not folder.is_symlink())
    header = {"mywinc.scope": scope(), "mywinc.name": name, "mywinc.sha": sha}
    if tree:
        header["mywinc.tree"] = tree
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp) / "payload.tar.gz"
        size = 0
        with tarfile.open(archive, "w:gz", compresslevel=2, format=tarfile.PAX_FORMAT,
                          pax_headers=header) as output:
            for entry in sorted(folder.rglob("*")):
                local = entry.relative_to(folder)
                if tree and local.parts[0] == ".git":
                    continue
                check(not entry.is_symlink())
                if entry.is_dir():
                    continue
                check(entry.is_file())
                safe_parts(local.as_posix())
                size += entry.stat().st_size
                check(size <= LIMIT)
                output.add(entry, arcname=local.as_posix(), recursive=False)
        check(size > 0)
        sealed = Path("sealed")
        sealed.mkdir(exist_ok=True)
        check(not sealed.is_symlink())
        dst = sealed / (name + ".gpg")
        check(not dst.exists())
        crypt(archive, dst, encrypt=True)


def unpack(name, folder):
    global PHASE
    encrypted = Path("incoming") / (name + ".gpg")
    check(encrypted.is_file() and not encrypted.is_symlink() and encrypted.stat().st_size <= LIMIT)
    with tempfile.TemporaryDirectory() as temp:
        payload = Path(temp) / "payload"
        crypt(encrypted, payload, encrypt=False)
        PHASE = "archive verification"
        with tarfile.open(payload, "r:gz") as archive:
            header = archive.pax_headers
            check(header["mywinc.scope"] == scope() and header["mywinc.name"] == name)
            sha = header["mywinc.sha"]
            check(re.fullmatch("[0-9a-f]{40}", sha))
            identity = Path("source.sha")
            if identity.exists():
                check(identity.read_text().strip() == sha)
            else:
                identity.write_text(sha + "\n", encoding="ascii")
            executables.clear()
            extract(archive, folder)
            if name == "source":
                check(folder == WORK)
                initialize(header["mywinc.tree"])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def snapshot(url, tree):
    global PHASE
    repo = os.environ["GITHUB_REPOSITORY"].removesuffix("_pub")
    parsed = urllib.parse.urlsplit(url)
    match = re.fullmatch("/" + re.escape(repo) + r"/legacy\.tar\.gz/([0-9a-f]{40})", parsed.path)
    check(parsed.scheme == "https" and parsed.netloc == "codeload.github.com" and
          match and parsed.query and not parsed.fragment and re.fullmatch("[0-9a-f]{40}", tree))
    PHASE = "snapshot download"
    with urllib.request.build_opener(NoRedirect).open(url, timeout=120) as response:
        with tarfile.open(fileobj=response, mode="r|gz") as archive:
            PHASE = "source identity"
            check(archive.pax_headers.get("comment") == match[1])
            extract(archive, WORK, strip=True)
    initialize(tree)
    PHASE = "tag verification"
    if repo.endswith("_android"):
        gradle = (WORK / "app/build.gradle").read_text(encoding="utf-8")
        version, = re.findall(r"""(?m)^\s*versionName\s+["']([^"']+)["']\s*$""", gradle)
    else:
        version = (WORK / "VERSION").read_text().strip()
    check("v" + version == os.environ["GITHUB_REF_NAME"].split("+", 1)[0])
    Path("source.sha").write_text(match[1] + "\n", encoding="ascii")
    pack("source", WORK, tree)


if __name__ == "__main__":
    try:
        os.umask(0o077)
        key = os.environ.pop("TRANSFER_KEY").strip().encode("ascii")
        check(re.fullmatch(b"[a-f0-9]{64}", key))
        url = os.environ.pop("SOURCE_ARCHIVE", "").strip()
        tree = os.environ.pop("SOURCE_TREE", "").strip()
        executables = []
        scope()
        action, *specs = sys.argv[1:]
        if action == "snapshot":
            check(not specs and not WORK.exists())
            snapshot(url, tree)
        else:
            check(specs and action in ("pack", "unpack"))
            for spec in specs:
                name, target = spec.split("=", 1)
                check(re.fullmatch("[a-zA-Z0-9_-]+", name))
                folder = WORK if target == "." else WORK.joinpath(*safe_parts(target))
                if action == "pack":
                    check(name != "source" and folder != WORK)
                    pack(name, folder)
                else:
                    unpack(name, folder)
        print("Verified transfer:", action)
    except Exception as exc:
        raise SystemExit(f"Transfer failed during {PHASE} ({type(exc).__name__})") from None
