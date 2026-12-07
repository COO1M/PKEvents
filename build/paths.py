"""Locations shared by the build tools."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".build"
CACHE = ROOT / "build/cache"
OUTPUT = ROOT / "build/output"
DOTNET = CACHE / "dotnet"
FEED = CACHE / "nuget/feed"
PACKAGING_DEPS = CACHE / "packaging-deps"
