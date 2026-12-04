"""Prepare and load the pinned activity payloads used in tests."""

from hashlib import sha256
import json
from pathlib import Path

from pkevents import activities, storage
from pkevents.storage import UserError


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tests/fixtures/manifest.json"
CACHE = ROOT / ".build/test-events"
PREPARE_COMMAND = r".\.venv\Scripts\python.exe -B -m tools.prepare_test_fixtures"


def read_manifest():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def verify_file(path, data, checksum):
    if sha256(data).hexdigest() != checksum:
        raise UserError(f"测试数据 SHA-256 校验失败：{path}")


def read_verified_file(path, checksum):
    try:
        data = path.read_bytes()
    except OSError as error:
        raise UserError(f"无法读取测试数据：{path}") from error
    verify_file(path, data, checksum)
    return data


def load_fixture(name):
    """Load a complete verified fixture without making network requests."""
    files = read_manifest()["fixtures"][name]["files"]
    try:
        return {filename: read_verified_file(CACHE / name / filename, checksum)
                for filename, checksum in files.items()}
    except UserError as error:
        raise UserError(f"{error}\n请在项目根目录运行 {PREPARE_COMMAND}") from error


def prepare(cache):
    manifest = read_manifest()
    for name, fixture in manifest["fixtures"].items():
        directory = cache / name
        files = fixture["files"]
        pending = {}
        for filename, checksum in files.items():
            try:
                read_verified_file(directory / filename, checksum)
            except UserError:
                pending[filename] = checksum

        if pending:
            try:
                downloaded = activities.fetch_files(manifest["revision"], fixture["directory"], pending)
            except (OSError, UserError) as error:
                raise UserError(f"无法下载测试数据 {name}（{'、'.join(pending)}）：{error}") from error
            for filename, checksum in pending.items():
                verify_file(directory / filename, downloaded[filename], checksum)
            directory.mkdir(parents=True, exist_ok=True)
            for filename in pending:
                storage.replace_bytes(directory / filename, downloaded[filename])

        print(f"{name} 复用 {len(files) - len(pending)} 个文件，下载 {len(pending)} 个。")


def main():
    try:
        prepare(CACHE)
    except (OSError, UserError, ValueError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
