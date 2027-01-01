"""Build and check the portable desktop distribution on disposable Actions runners.

Each job receives a verified source tree in work/. Never forward the compiler,
test harness, shell, or package output to the public workflow log.
"""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent.parent
TARGET = Path("target/release")
STAGE = Path("stage")
DIST = Path("dist")
SCRIPTS = Path("integrations/openssh")
PROVENANCE = Path("integrations/provenance")
WIN_ZIP = "MyWinc-Windows-x64-Portable.zip"
SSH_ZIP = "MyWinc-OpenSSH-Windows-x64-Portable.zip"
LINUX_TAR = "MyWinc-Linux-x64-Portable.tar.gz"
RELAY_TAR = "mywinc-relay-linux-x64.tar.gz"
TOOLS = ("winc", "winc-pty", "winc-agent")
PLUGINS = ("claude-code", "codex")
RELEASE_CHECK = "release manifest and binary imports"
PORTABLE_ARCHIVES = {WIN_ZIP, SSH_ZIP, LINUX_TAR, RELAY_TAR, "MyWinc-macOS-Universal-Portable.zip",
                     *(f"mywinc.{plugin}.zip" for plugin in PLUGINS)}
LINUX_SERVER = "winc-server-Linux-x86_64"
WIN_SERVER = "winc-server-Windows-x86_64"
phase = "workflow configuration"


def progress(label):
    global phase
    phase = label
    print("Checking", label, flush=True)


def release_diagnostics(log):
    # Archive names, failed comparisons and traceback source text stay on the runner.
    names = re.findall(r"(?m)^Verified portable archive ([A-Za-z0-9_.-]+): [1-9][0-9]* files\r?$", log)
    print("Verified portable archives", len(PORTABLE_ARCHIVES.intersection(names)), "of", len(PORTABLE_ARCHIVES))
    frames = re.findall(
        r'(?m)^  File "(?:[^"\r\n]*[/\\])?(check_release|runtime_imports)\.py", line ([1-9][0-9]{0,4})'
        r'(?:, in [^\r\n]+)?\r?$', log)
    for script, line in frames[-6:]:
        label = "Release check line" if script == "check_release" else "Runtime imports line"
        print(label, int(line))


def run(label, *args, timeout=None):
    progress(label)
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, timeout=timeout)
    if result.returncode:
        log = result.stdout.decode("utf-8", "replace")
        failure = SystemExit(f"Failed during {phase} (exit {result.returncode})")
        if label == RELEASE_CHECK:
            # Manifest values can resemble compiler diagnostics or Windows error numbers.
            release_diagnostics(log)
            raise failure
        for code in sorted(set(re.findall(r"\b(?:E|MSB|C|LNK|CS)\d{4}\b", log)))[:8]:
            print("Diagnostic", code)
        if re.search(r"\b1314\b", log):
            print("Windows error 1314: a required privilege is not held by the client")
        # Only expose the fixture line, never the path, source excerpt or exception.
        for kind, line in re.findall(
                r"(?i)\btest-(ui|password)\.ps1:\s*(?:line\s+)?([1-9][0-9]{0,4})\b", log)[:5]:
            print("Fixture", kind.lower(), "line", int(line))
        for line, column in re.findall(r"\.rs:(\d{1,6}):(\d{1,5})\b", log)[:5]:
            print(f"Rust diagnostic at line {line}, column {column}")
        failed = re.findall(r"(?m)^test [a-z0-9_:]+ \.\.\. FAILED\s*$", log)
        if failed:
            print("Failed cases", len(failed))
        raise failure
    return result.stdout


def python():
    # The macOS system interpreter may predate tomllib.
    if sys.version_info >= (3, 11):
        return sys.executable
    return next(p for v in (14, 13, 12, 11) if (p := shutil.which(f"python3.{v}")))


def copy_files(destination, *files):
    destination.mkdir(parents=True, exist_ok=True)
    for file in files:
        shutil.copy2(file, destination)


def powershell(label, script, *args, desktop=False):
    shell = ["powershell.exe", "-STA"] if desktop else ["pwsh"]
    path = ROOT / "ci/panel.ps1" if desktop and script == "test-ui.ps1" else SCRIPTS / script
    run(label, *shell, "-NoProfile", "-NonInteractive", "-File", path, *args)


def panel_diagnostics(output):
    # Read only the isolated numeric report. No private paths, test text or exception strings.
    report = output / "panel.failure"
    if report.is_symlink() or not report.is_file() or report.stat().st_size > 48:
        return
    data = report.read_bytes()
    match = re.fullmatch(rb"(-?[0-9]{1,10}) ((?:[1-9][0-9]{0,4}(?:,[1-9][0-9]{0,4}){0,4})?)", data)
    if not match or not -(2**31) <= int(match[1]) < 2**31:
        return
    print("Panel HRESULT", int(match[1]))
    for line in match[2].split(b","):
        if line:
            print("Fixture ui line", int(line))


def panel_checks(root):
    # Count only this invocation's complete images. The images stay on the runner.
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as folder:
        output = Path(folder)
        try:
            powershell("panel and key management", "test-ui.ps1", "-Root", root.resolve(),
                       "-Output", output, desktop=True)
        except SystemExit:
            panel_diagnostics(output)
            raise
        finally:
            rendered = set()
            for image in output.glob("*.png"):
                match = re.fullmatch(r"0([1-6])-[a-z]+\.png", image.name)
                if not match or image.is_symlink() or not image.is_file() or image.stat().st_size < 4096:
                    continue
                with image.open("rb") as stream:
                    if stream.read(8) == b"\x89PNG\r\n\x1a\n":
                        rendered.add(match[1])
            print("Panel renders", len(rendered), "of 6", flush=True)
        if len(rendered) != 6:
            raise ValueError("missing panel previews")


def cargo_test(label, *args):
    return run(label, "cargo", "test", "--release", "--frozen", *args)


def windows_editor_tests():
    # Match the offline editor and navigation checks in desktop-settings.
    for label, package, filters in (
        ("editor and proxy regression", "winc-editor",
         ("proxy::tests::", "same_named_tool_output", "readonly_rejects_edits_but_moves",
          "read_only_documents_and_oversized_ranges_are_refused")),
        ("project navigation", "winc-app",
         ("go_to_definition_beside_keeps", "a_member_call_goes_to_the_receiver_type")),
    ):
        report = cargo_test(label, "-p", package, "--lib", "--", *filters)
        totals = re.findall(rb"test result: ok\. (\d+) passed; 0 failed", report)
        if not totals or not all(map(int, totals)):
            raise ValueError("missing test results")
        print(f"Passed {sum(map(int, totals))} checks", flush=True)


def layout_tests(*target):
    cargo_test("appearance and layout", *target, "-p", "winc-config", "-p", "winc-layout",
               "-p", "winc-theme", "--lib", "--no-fail-fast", "--", "mywinc_",
               "a_new_theme_file_reproduces_its_source_theme")


def ui_tests(*target):
    images = Path(os.environ["RUNNER_TEMP"]) / "mywinc-snapshots"
    os.environ["WINC_SNAPSHOT_DIR"] = str(images)
    cases = ["mywinc_", "app::plugins::", "app::terminal::run::", "view::popup_menu::"]
    if target:
        cases.append("app::remote::programs::")
    else:
        cases.extend(["app::terminal::split_layout::", "app::snapshot::terminal_area::",
                      "app::snapshot::git_layout::", "http_response_json_body_is_pretty_printed",
                      "choosing_an_app_icon_is_saved", "deleting_a_custom_theme_confirms_",
                      "settings_window_header_clears_window_controls"])
    cargo_test("desktop user interface", *target, "-p", "winc-app", "--lib", "--no-fail-fast",
               "--", *cases)
    if not any(images.glob("mywinc-*.png")):
        raise ValueError("missing snapshots")


def prepare():
    run("locked source archives", python(), PROVENANCE / "verify_sources.py")
    run("offline dependencies", python(), PROVENANCE / "cargo_vendor.py")
    run("toolchain", "rustup", "toolchain", "install")


def desktop(system):
    prepare()
    windows = system == "windows"
    if not windows:
        run("dependency validation tests", python(), PROVENANCE / "test_cargo_vendor.py")
        run("license inventory", python(), PROVENANCE / "cargo_inventory.py", STAGE / "inventory")
        run("Linux package index", "sudo", "apt-get", "update")
        run("Linux tools and fonts", "sudo", "apt-get", "install", "-y", "--no-install-recommends",
            "openssh-server", "fonts-dejavu-core", "fonts-noto-cjk", "zsh", "fish", "poppler-utils")
    run("desktop programs", "cargo", "build", "--release", "--frozen", "-p", "winc",
        "-p", "winc-pty", "-p", "winc-server", "-p", "winc-relay", "-p", "winc-watch")
    cargo_test("remote files and relay", "-p", "winc-relay", "-p", "winc-server", "--no-fail-fast")
    cargo_test("translations", "-p", "winc-i18n", "--lib")
    if windows:
        windows_editor_tests()
    else:
        cargo_test("Markdown boundaries", "-p", "winc-preview", "--lib", "--",
                   "currency_and_cross_cell_dollars_do_not_merge_cells_or_form_math",
                   "pipes_in_table_formulas_stay_in_the_cell")
        (STAGE / DIST).mkdir()
        for plugin in PLUGINS:
            source = Path("integrations/plugins") / plugin
            run("plugin validation", TARGET / "winc", "plugin", "check", source)
            run("plugin package", TARGET / "winc", "plugin", "pack", source,
                "-o", STAGE / DIST / f"mywinc.{plugin}.zip")
        run("Linux relay and file transfers", "bash", "integrations/relay/test-linux.sh", timeout=480)
    layout_tests()
    ui_tests()
    progress("portable components")
    bundle = STAGE / "bundle"
    copy_files(bundle / "data", "integrations/desktop/MyWinc.portable")
    for plugin in PLUGINS:
        shutil.copytree(Path("integrations/plugins") / plugin, bundle / "data/plugins" / plugin)
    copy_files(bundle, "LICENSE", "NOTICE", "integrations/relay/README.zh-CN.md",
               "integrations/relay/studio.conf")
    suffix = ".exe" if windows else ""
    copy_files(bundle, *(TARGET / (name + suffix) for name in TOOLS))
    shutil.copy2(TARGET / ("winc-server" + suffix), bundle / (WIN_SERVER if windows else LINUX_SERVER))
    if windows:
        harness = STAGE / "harness"
        harness.mkdir()
        run("assistant fixture", "rustc", "--edition=2024", "crates/winc-app/tests/fixtures/assistant.rs",
            "-o", harness / "mock.exe")
        for name, flags in (("winc-app", ["--lib"]), ("winc-server", ["--test", "windows_host"])):
            output = run("Windows test harness", "cargo", "test", "--release", "--frozen", "-p",
                         name, *flags, "--no-run", "--message-format=json", "--quiet")
            matches = []
            for line in output.splitlines():
                if not line.startswith(b"{"):
                    continue
                item = json.loads(line)
                if item.get("executable") and item.get("profile", {}).get("test"):
                    matches.append(item["executable"])
            executable, = matches
            shutil.copy2(executable, harness / f"{name}.exe")
    else:
        copy_files(bundle, TARGET / "winc-watch", TARGET / "winc-relay-server")
        run("relay bundle", "tar", "-czf", STAGE / DIST / RELAY_TAR,
            "-C", bundle, "winc-agent", "winc-relay-server", "README.zh-CN.md", "studio.conf",
            "LICENSE", "NOTICE")


def mac(arch):
    if platform.machine() != arch:
        raise ValueError("unexpected architecture")
    prepare()
    triple = ("aarch64" if arch == "arm64" else arch) + "-apple-darwin"
    target = ("--target", triple)
    run("macOS target", "rustup", "target", "add", triple)
    run("macOS programs", "cargo", "build", "--release", "--frozen", *target,
        "-p", "winc", "-p", "winc-pty", "-p", "winc-server", "-p", "winc-relay")
    copy_files(STAGE, *(Path("target") / triple / "release" / name for name in (*TOOLS, "winc-server")))
    run("native launch", python(), "integrations/macos/smoke.py", STAGE)
    cargo_test("macOS terminal", *target, "-p", "winc-pty", "--test", "helper")
    if arch == "arm64":
        run("application icon", "cargo", "run", "--frozen", "--release", *target,
            "-p", "xtask", "--", "mac-icon", STAGE)
        cargo_test("macOS relay and remote files", *target, "-p", "winc-relay",
                   "-p", "winc-server", "--no-fail-fast")
        layout_tests(*target)
        ui_tests(*target)


def verify_windows():
    progress("Windows integration staging")
    DIST.mkdir()
    for path in ("bundle", "harness"):
        (Path("windows") / path).rename(path)
    bundle = Path("bundle")
    payload = Path("payload")
    linux = Path("linux")
    copy_files(payload, bundle / "winc-agent.exe")
    copy_files(TARGET, bundle / "winc-pty.exe")
    shutil.copy2(bundle / WIN_SERVER, TARGET / "winc-server.exe")
    copy_files(bundle, linux / "bundle" / LINUX_SERVER)
    archive = DIST / SSH_ZIP
    powershell("portable SSH package", "package.ps1", "-Payload", payload.resolve(),
               "-Output", archive.resolve())
    powershell("Windows SSH, ConPTY and assistants", "test-windows.ps1", "-Archive", archive.resolve())
    shutil.copy2(payload / "imports.txt", DIST / "openssh-imports.txt")
    copy_files(DIST, payload / "native-dependencies.json", *(linux / DIST).iterdir())
    shutil.make_archive(str(DIST / WIN_ZIP.removesuffix(".zip")), "zip", bundle)


def package():
    progress("cross-platform staging")
    mac_files = Path("mac")
    linux = Path("linux/bundle")
    darwin = sorted(mac_files.glob("winc-server-Darwin-*"))
    copy_files(DIST, *Path("linux/inventory").iterdir(), *mac_files.glob("*.zip"),
               mac_files / "macos-imports.json")
    copy_files(linux, *darwin, Path("windows/bundle") / WIN_SERVER)
    with ZipFile(DIST / WIN_ZIP, "a") as archive:
        for path in darwin:
            archive.write(path, path.name)
    for name in (*TOOLS, "winc-watch", "winc-relay-server", LINUX_SERVER):
        (linux / name).chmod(0o755)
    (linux / "data").chmod(0o700)
    run("Linux portable archive", "tar", "-czf", DIST / LINUX_TAR, "-C", linux, ".")
    run(RELEASE_CHECK, python(), PROVENANCE / "check_release.py", DIST)
    (DIST / "commit.txt").write_text(os.environ["GITHUB_SHA"] + "\n", encoding="ascii")
    checksums = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
                        for p in sorted(DIST.iterdir()))
    (DIST / "SHA256SUMS").write_text(checksums, encoding="ascii")


def main(task):
    os.chdir(ROOT / "work")
    revision = (ROOT / "source.sha").read_text(encoding="ascii").strip()
    if not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("invalid source identity")
    version_tag = os.environ["GITHUB_REF_NAME"].split("+", 1)[0]
    if "v" + Path("VERSION").read_text().strip() != version_tag:
        raise ValueError("version mismatch")
    # Private jobs must not inherit transfer settings or public workflow output channels.
    for key in ("TRANSFER_KEY", "SOURCE_TREE", "SOURCE_ARCHIVE", "GITHUB_TOKEN", "GH_TOKEN",
                "GITHUB_STEP_SUMMARY", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STATE"):
        os.environ.pop(key, None)
    os.environ.update(GITHUB_REPOSITORY="mywinc/my_winc", GITHUB_SHA=revision, GITHUB_REF_NAME=version_tag,
                      GITHUB_WORKSPACE=str(Path.cwd()), PYTHONUTF8="1")
    if task == "openssh":
        powershell("static Windows OpenSSH", "build.ps1", "-Destination", STAGE.resolve())
        powershell("portable WPF panel", "build-ui.ps1", "-Destination", STAGE.resolve())
    elif task in ("key", "password"):
        powershell(f"standard-user {task} login and SFTP", "test-password.ps1", "-Root",
                   Path("SSH Panel").resolve(), "-Mode", task)
    elif task == "panel":
        panel_checks(Path("SSH Panel"))
    elif task in ("linux", "windows"):
        desktop(task)
    elif task in ("arm64", "x86_64"):
        mac(task)
    elif task == "universal":
        run("Universal 2 signing, contents and launch", python(), "integrations/macos/package.py")
    elif task == "verify":
        verify_windows()
    elif task == "package":
        package()
    else:
        raise ValueError("unknown job")
    print("Checks completed", flush=True)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        raise SystemExit(f"Failed during {phase} ({type(exc).__name__})") from None
