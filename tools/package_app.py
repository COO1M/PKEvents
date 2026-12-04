"""Publish the portable folder and Windows x64 ZIP from project-local artifacts."""
from datetime import datetime
from pathlib import Path
import os
import shutil
import sys
import urllib.request
from zipfile import ZipFile

ROOT = Path.cwd()
BUILD = ROOT / ".build"
sys.path.insert(0, str(BUILD / "packaging-deps"))
sys.path.insert(0, str(ROOT))
os.environ["PKEVENTS_RELEASE_CACHE"] = "1"
import PyInstaller.__main__
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
)
from pkevents import APP_NAME
from release_cache import copy_to, prepare

packages = prepare()
build_version = datetime.now().strftime("%Y.%m%d.%H%M.%S")
version_parts = tuple(map(int, build_version.split(".")))
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=version_parts, prodvers=version_parts),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("FileDescription", APP_NAME),
            StringStruct("FileVersion", build_version),
            StringStruct("OriginalFilename", "PKEvents.exe"),
            StringStruct("ProductName", APP_NAME),
            StringStruct("ProductVersion", build_version),
        ])]),
        VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
    ],
)
version_file = BUILD / "PKEvents-version.txt"
version_file.write_text(str(version_info), encoding="utf-8")

PyInstaller.__main__.run([
    "--onedir", "--windowed", "--noconfirm",
    "--name", "PKEvents",
    "--version-file", str(version_file),
    "--distpath", str(BUILD / "dist"),
    "--workpath", str(BUILD / "pyinstaller-work"),
    "--specpath", str(BUILD),
    "--paths", str(ROOT),
    str(ROOT / "app.py"),
])

distribution = BUILD / "dist/PKEvents"
copy_to(distribution / "data", packages)
shutil.copytree(BUILD / "helper/PKEvents", distribution / "helper", dirs_exist_ok=True)
shutil.copyfile(ROOT / "README.md", distribution / "README.md")
licenses = distribution / "licenses"
licenses.mkdir(exist_ok=True)
dotnet = BUILD / "dotnet"
shutil.copyfile(dotnet / "LICENSE.txt", licenses / "dotnet.txt")
shutil.copyfile(dotnet / "ThirdPartyNotices.txt", licenses / "dotnet-third-party.txt")
python_license = Path(sys.base_prefix) / "LICENSE.txt"
if python_license.is_file():
    shutil.copyfile(python_license, licenses / "Python.txt")
for license_file in (BUILD / "packaging-deps").glob("*.dist-info/license*"):
    if license_file.is_dir():
        shutil.copytree(license_file, licenses / license_file.parent.name, dirs_exist_ok=True)
    else:
        shutil.copyfile(license_file, licenses / (license_file.parent.name + "-" + license_file.name))

source = distribution / "source"
source.mkdir(exist_ok=True)
shutil.copytree(ROOT / "helper", source / "helper", dirs_exist_ok=True)
upstream = BUILD / "PKHeX-26.08.26-source.zip"
if not upstream.is_file():
    candidate = upstream.with_suffix(".part")
    url = "https://codeload.github.com/kwsch/PKHeX/zip/refs/tags/26.08.26"
    with urllib.request.urlopen(url, timeout=60) as response, candidate.open("wb") as stream:
        shutil.copyfileobj(response, stream)
    candidate.replace(upstream)
shutil.copyfile(upstream, source / upstream.name)
with ZipFile(upstream) as archive:
    license_name = next(name for name in archive.namelist() if name.count("/") == 1 and name.endswith("/LICENSE"))
    (licenses / "PKHeX.txt").write_bytes(archive.read(license_name))

zip_path = shutil.make_archive(str(BUILD / f"PKEvents-win-x64-{build_version}"), "zip", root_dir=distribution)
print(zip_path)
