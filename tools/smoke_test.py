"""Run end-to-end save checks on user-supplied copies and official archive payloads."""
import argparse
from pathlib import Path
import re
import shutil
from unittest.mock import patch
import zipfile

from pkevents import activities, distribution, storage
from pkevents.storage import UserError
from tools.prepare_test_fixtures import load_fixture


def expect_error(action, message):
    try:
        action()
    except (UserError, OSError) as error:
        assert message in str(error), str(error)
    else:
        raise AssertionError(f"Operation should fail: {message}")


def apply_event(target, backup, game, kind, payload, clear=False):
    before = storage.inspect_save(target, game)

    def operation(work, source, output):
        folder = work / "event"
        activities.stage_payload(folder, payload, kind, before.revision, clear)
        storage.helper("clear" if clear else "event", source, kind, folder, output)

    return storage.transaction(target, backup, game, operation, expected=before.main)


def apply_items(target, backup, game, edits):
    before = storage.inspect_save(target, game)

    def operation(work, source, output):
        changes = work / "edits.json"
        storage.write_json(changes, edits)
        storage.helper("items", source, changes, output)

    return storage.transaction(target, backup, game, operation, expected=before.main)


def test_game(work, game, sample, raid, old_raid, outbreak, old_outbreak):
    target = work / game
    target.mkdir()
    backup = work / "backups"
    main = target / "main"
    shutil.copyfile(sample, main)
    if game == "violet":
        (target / "backup").write_bytes(b"original backup")
        (target / "poke_trade").write_bytes(b"original trade")
    original = storage.inspect_save(target, game, include_activities=True)
    other = "violet" if game == "scarlet" else "scarlet"
    expect_error(lambda: storage.inspect_save(target, other), "对应的游戏标签")
    first = apply_event(target, backup, game, "raid", raid)
    after_raid = storage.inspect_save(target, game, include_activities=True).activities
    assert after_raid["raid"] == distribution.describe("raid", game, original.revision, raid)[1]
    assert after_raid["outbreak"] == original.activities["outbreak"]
    assert re.fullmatch(storage.GAMES[game] + r" [0-9]{17}\.zip", first.name)
    with zipfile.ZipFile(first) as archive:
        assert set(archive.namelist()) == set(original.names)
        assert archive.read("main") == original.main

    apply_event(target, backup, game, "outbreak", outbreak)
    after_outbreak = storage.inspect_save(target, game, include_activities=True).activities
    assert after_outbreak["outbreak"] == distribution.describe("outbreak", game, original.revision, outbreak)[1]
    assert after_outbreak["raid"] == after_raid["raid"]
    apply_event(target, backup, game, "raid", old_raid)
    apply_event(target, backup, game, "outbreak", old_outbreak)
    before_clear = storage.inspect_save(target, game, include_activities=True).activities
    apply_event(target, backup, game, "raid", activities.clear_payload("raid", original.revision), True)
    after_clear = storage.inspect_save(target, game, include_activities=True).activities
    assert after_clear == {"raid": [], "outbreak": before_clear["outbreak"]}
    apply_event(target, backup, game, "outbreak", activities.clear_payload("outbreak", original.revision), True)
    before = storage.inspect_save(target, game, include_activities=True)
    assert before.activities == {"raid": [], "outbreak": []}
    items = {row["id"]: row for row in storage.read_inventory(before)}
    assert (items[4]["name"], items[4]["english"]) == ("精灵球", "Poké Ball")
    assert items[2550]["name"] == "幻之桃桃果" and items[2550]["addOnly"]
    ball = next(item for item in items.values() if item["pouch"] == "Balls" and item["editable"])
    identity = ball["id"]
    apply_items(target, backup, game, [{"id": identity, "count": 7}, {"id": 2550, "count": 1}])
    rows = {row["id"]: row for row in storage.read_inventory(storage.inspect_save(target, game))}
    assert rows[identity]["count"] == 7 and rows[2550]["count"] == 1
    apply_items(target, backup, game, [{"id": identity, "count": None}, {"id": 2550, "count": 1}])
    rows = {row["id"]: row for row in storage.read_inventory(storage.inspect_save(target, game))}
    assert rows[identity]["count"] == 0 and rows[2550]["count"] == 1

    before_failure = main.read_bytes()
    broken = dict(raid)
    del broken[next(name for name in raid if name.startswith("raid_enemy_array"))]
    expect_error(lambda: apply_event(target, backup, game, "raid", broken), "缺少")
    assert main.read_bytes() == before_failure
    corrupt = dict(raid)
    key = next(name for name in raid if name.startswith("raid_enemy_array"))
    corrupt[key] = bytes(len(corrupt[key]))
    expect_error(lambda: apply_event(target, backup, game, "raid", corrupt), "结构无效")
    assert main.read_bytes() == before_failure
    expect_error(lambda: apply_items(target, backup, game, [{"id": identity, "count": 10000}]), "超过")
    expect_error(lambda: apply_items(target, main, game, [{"id": identity, "count": 1}]), "")
    with patch.object(storage, "ensure_emulator_closed", side_effect=UserError("emulator running")):
        expect_error(lambda: apply_items(target, backup, game, [{"id": identity, "count": 1}]), "emulator running")
    expect_error(lambda: storage.transaction(target, backup, game, lambda *_: None, expected=b"stale"), "存档已变化")
    assert main.read_bytes() == before_failure

    restored = storage.read_backup(first, game)
    preview = storage.preview_restore(target, first, game)
    storage.restore_save(preview, backup, game)
    assert main.read_bytes() == original.main
    assert storage.inspect_save(target, game, include_activities=True).activities == original.activities
    if game == "violet":
        assert (target / "backup").read_bytes() == b"original backup"
        assert (target / "poke_trade").read_bytes() == b"original trade"
        rollback = {**restored, "backup": b"changed", "new": b"added"}
        replace = storage.replace_bytes

        def fail_main(path, content):
            if path.name == "main":
                raise OSError("simulated write failure")
            replace(path, content)

        with patch.object(storage, "replace_bytes", side_effect=fail_main):
            expect_error(lambda: storage.transaction(target, backup, game, lambda *_: rollback),
                         "simulated write failure")
        assert (target / "backup").read_bytes() == b"original backup"
        assert not (target / "new").exists()
    print(f"{storage.GAMES[game]}: import, clear, backup, restore, items and failure paths passed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("scarlet", type=Path)
    parser.add_argument("violet", type=Path)
    args = parser.parse_args()
    try:
        raid = load_fixture("raid-82")
        old_raid = load_fixture("raid-13")
        outbreak = load_fixture("outbreak-39")
        old_outbreak = load_fixture("outbreak-1")
    except UserError as error:
        parser.exit(1, f"{error}\n")
    with storage.scratch() as folder:
        folder = Path(folder)
        local = folder / "local.zip"
        with zipfile.ZipFile(local, "w") as archive:
            for name, data in raid.items():
                archive.writestr(f"082 Shiny Rayquaza Appears/Files/{name}", data)
        assert activities.local_activity(local) == ("raid", raid)
        with zipfile.ZipFile(local, "w") as archive:
            archive.writestr("../main", b"untrusted")
        expect_error(lambda: storage.read_backup(local, "scarlet"), "无效文件名")
        for game in storage.GAMES:
            test_game(folder, game, getattr(args, game), raid, old_raid, outbreak, old_outbreak)


if __name__ == "__main__":
    main()
