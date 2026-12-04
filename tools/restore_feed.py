"""Populate the project-local NuGet feed with the pinned build packages."""
from pathlib import Path
import shutil
import urllib.request
import zipfile

FEED = Path(".build/nuget/feed")
PACKAGES = {"pkhex.core": "26.8.26", "microsoft.netcore.app.runtime.win-x64": "10.0.15"}

FEED.mkdir(parents=True, exist_ok=True)
for package, version in PACKAGES.items():
    filename = f"{package}.{version}.nupkg"
    path = FEED / filename
    if path.is_file():
        continue
    pending = path.with_suffix(".part")
    url = f"https://api.nuget.org/v3-flatcontainer/{package}/{version}/{filename}"
    try:
        with urllib.request.urlopen(url, timeout=45) as response, pending.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        with zipfile.ZipFile(pending) as archive:
            if not any(name.lower() == f"{package}.nuspec" for name in archive.namelist()):
                raise ValueError(f"Unexpected package contents: {filename}")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
