"""Build the Windows x64 helper or publish a portable PKEvents release."""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
from secrets import token_hex
import shutil
import subprocess
import sys
import sysconfig
from zipfile import BadZipFile, ZipFile


sys.dont_write_bytecode = True
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from build.paths import CACHE, DOTNET, FEED, OUTPUT, PACKAGING_DEPS, ROOT, WORK


PYINSTALLER_VERSION = "6.22.0"


def build_environment():
    locations = {
        "TEMP": WORK / "tmp",
        "TMP": WORK / "tmp",
        "APPDATA": WORK / "roaming",
        "LOCALAPPDATA": WORK / "local",
        "DOTNET_CLI_HOME": WORK / "cli-home",
        "NUGET_PACKAGES": CACHE / "nuget/packages",
        "NUGET_HTTP_CACHE_PATH": CACHE / "nuget/http",
        "NUGET_PLUGINS_CACHE_PATH": WORK / "nuget/plugins",
        "NUGET_SCRATCH": WORK / "nuget/scratch",
        "PIP_CACHE_DIR": CACHE / "pip",
        "PYINSTALLER_CONFIG_DIR": WORK / "pyinstaller-cache",
        "PYTHONPYCACHEPREFIX": WORK / "pycache",
        "PYTHONUSERBASE": WORK / "python-user",
    }
    for directory in set(locations.values()):
        directory.mkdir(parents=True, exist_ok=True)
    return {
        **os.environ,
        **{name: str(path) for name, path in locations.items()},
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_NOLOGO": "1",
        "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE": "true",
        "DOTNET_CLI_FORCE_UTF8_ENCODING": "1",
        "DOTNET_ADD_GLOBAL_TOOLS_TO_PATH": "false",
        "PYTHONIOENCODING": "utf-8",
    }


def report(message, log):
    log.write(message)
    log.flush()
    if sys.stdout is not None:
        try:
            print(message, end="", flush=True)
        except UnicodeEncodeError:
            encoding = sys.stdout.encoding
            print(message.encode(encoding, "replace").decode(encoding), end="", flush=True)


def run_command(command, env, log, *, capture=False):
    lines = []
    with subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace") as child:
        for line in child.stdout:
            report(line, log)
            if capture:
                lines.append(line.rstrip())
        if code := child.wait():
            raise subprocess.CalledProcessError(code, command)
    return lines


def build_helper(staging, env, log):
    dotnet = DOTNET / "dotnet.exe"
    if not dotnet.is_file():
        run_command([sys.executable, "-B", "-m", "build.bootstrap_sdk"], env, log)

    lines = run_command([dotnet, "nuget", "locals", "all", "--list", "--force-english-output"],
                        env, log, capture=True)
    locations = dict(line.split(": ", 1) for line in lines if ": " in line)
    options = {
        "http-cache": "NUGET_HTTP_CACHE_PATH",
        "global-packages": "NUGET_PACKAGES",
        "temp": "NUGET_SCRATCH",
        "plugins-cache": "NUGET_PLUGINS_CACHE_PATH",
    }
    for name, option in options.items():
        location = locations.get(name)
        if not location or Path(location).resolve() != Path(env[option]).resolve():
            raise ValueError(f"Unexpected NuGet location for {name}: {location}")

    run_command([sys.executable, "-B", "-m", "build.restore_feed"], env, log)
    config = WORK / "NuGet.Config"
    feed = Path(os.path.relpath(FEED, config.parent)).as_posix()
    config.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<configuration><packageSources><clear />'
        f'<add key="local-feed" value="{feed}" />'
        '</packageSources></configuration>\n',
        encoding="utf-8",
    )
    project = ROOT / "helper/SaveEditor.csproj"
    artifacts = WORK / "dotnet-artifacts"
    run_command([dotnet, "restore", project, "--locked-mode", "--runtime", "win-x64",
                 "--configfile", config, "--artifacts-path", artifacts, "-p:SelfContained=true"], env, log)
    helper = staging / "helper"
    run_command([dotnet, "publish", project, "-c", "Release", "-r", "win-x64", "--self-contained", "true",
                 "--no-restore", "--disable-build-servers", "--artifacts-path", artifacts, "-o", helper],
                env, log)
    if not (helper / "PKEvents.SaveEditor.exe").is_file():
        raise FileNotFoundError("The helper build did not produce PKEvents.SaveEditor.exe.")


def build_release(staging, env, log):
    if not (PACKAGING_DEPS / f"pyinstaller-{PYINSTALLER_VERSION}.dist-info").is_dir():
        run_command([sys.executable, "-B", "-m", "pip", "--isolated", "install",
                     "--cache-dir", CACHE / "pip", "--disable-pip-version-check", "--upgrade",
                     "--target", PACKAGING_DEPS, f"pyinstaller=={PYINSTALLER_VERSION}"], env, log)

    run_command([sys.executable, "-B", "-m", "build.package_app", staging], env, log)
    archive, = staging.glob("PKEvents-win-x64-*.zip")
    with ZipFile(archive) as bundle:
        required = {"PKEvents.exe", "helper/PKEvents.SaveEditor.exe", "data/activity-calendar.json"}
        if not required.issubset(bundle.namelist()) or bundle.testzip() is not None:
            raise ValueError(f"Invalid release archive {archive.name}")
    return archive


def publish(staging, artifacts):
    with ExitStack() as rollback:
        for source, destination in artifacts:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if source.is_file() or not destination.is_dir():
                    raise FileExistsError(f"Output already exists at {destination}")
                previous = staging / f"previous-{destination.name}"
                destination.rename(previous)
                rollback.callback(previous.rename, destination)
            source.rename(destination)
            rollback.callback(destination.rename, source)
        rollback.pop_all()


def build(helper_only, log):
    env = build_environment()
    # Windows retains the directory ACL when staged outputs are moved into place.
    staging = WORK / f"publish-{token_hex(6)}"
    staging.mkdir()
    build_helper(staging, env, log)
    artifacts = [(staging / "helper", OUTPUT / "helper")]
    if not helper_only:
        archive = build_release(staging, env, log)
        artifacts += [(staging / "PKEvents", OUTPUT / "PKEvents"),
                      (archive, OUTPUT / "releases" / archive.name)]

    publish(staging, artifacts)
    shutil.rmtree(staging, ignore_errors=True)
    for _, destination in artifacts:
        report(f"{destination.relative_to(ROOT)}\n", log)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helper-only", action="store_true", help="build only the save editor helper")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 13) or sysconfig.get_platform() != "win-amd64":
        parser.exit(1, f"Use Python 3.13 x64 on Windows. Current interpreter is {sys.version.split()[0]} "
                       f"on {sysconfig.get_platform()}.\n")

    import msvcrt

    CACHE.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(exist_ok=True)
    with (CACHE / "build.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            parser.exit(1, "Could not acquire the build lock. Check whether another build is running.\n")
        with (WORK / "build.log").open("w", encoding="utf-8") as log:
            try:
                build(args.helper_only, log)
            except (OSError, subprocess.CalledProcessError, BadZipFile, ValueError, RuntimeError) as error:
                report(f"Build failed. {error}\n", log)
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
