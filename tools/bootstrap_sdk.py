"""Fetch and verify the workspace-local Windows SDK."""
import hashlib
import json
from pathlib import Path
import shutil
import urllib.request
import zipfile

BUILD = Path(".build")
VERSION = "10.0.404"
MANIFEST = "https://builds.dotnet.microsoft.com/dotnet/release-metadata/10.0/releases.json"

with urllib.request.urlopen(MANIFEST, timeout=30) as response:
    manifest = json.load(response)
sdk = next(sdk for release in manifest["releases"] for sdk in release.get("sdks", [])
           if sdk["version"] == VERSION)
download = next(file for file in sdk["files"]
                if file["rid"] == "win-x64" and file["url"].endswith(".zip"))
archive = BUILD / "dotnet-sdk.zip"
if not archive.is_file():
    candidate = BUILD / "dotnet-sdk.zip.part"
    with urllib.request.urlopen(download["url"], timeout=60) as response, candidate.open("wb") as output:
        shutil.copyfileobj(response, output)
    candidate.replace(archive)
with archive.open("rb") as stream:
    digest = hashlib.file_digest(stream, "sha512").hexdigest()
if digest != download["hash"].lower():
    raise ValueError("The portable SDK archive does not match Microsoft's SHA-512.")
with zipfile.ZipFile(archive) as bundle:
    bundle.extractall(BUILD / "dotnet")
