"""Fill the app's ordinary caches before building a release."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
import shutil

from pkevents import activities, calendar, distribution, storage


CURRENT_REVISION = 2


def prepare():
    try:
        result = calendar.refresh(activities.request)
    except (OSError, ValueError, storage.UserError) as error:
        periods, _ = calendar.read_periods(calendar.CACHE)
        failures = {"日历缓存": str(error)}
    else:
        periods, failures = result.periods, result.failures
    for page, error in failures.items():
        print(f"日历刷新失败（{page}）：{error}", flush=True)
    if not calendar.CACHE.is_file() or {period.kind for period in periods} != set(calendar.KINDS.values()):
        raise storage.UserError("无法初始化发布日历。")

    periods = [period for period in periods if period.start <= date.today().isoformat()]
    for kind in activities.TYPE_LABELS:
        try:
            activities.clear_payload(kind, CURRENT_REVISION)
        except storage.UserError as error:
            print(f"{activities.TYPE_LABELS[kind]}清除数据暂不可用：{error}", flush=True)

    paths = set()
    counts = Counter()
    missing = []

    def prepare_period(period):
        downloads = {}
        results = []
        for game in storage.GAMES:
            path = distribution.cache_path(period, game, CURRENT_REVISION)
            try:
                meta, files = distribution.read_cache(period, game, CURRENT_REVISION)
                distribution.select_files(period.kind, CURRENT_REVISION, files)
                provider = meta["provider"] if meta.get("summary") else ""
            except distribution.CACHE_ERRORS:
                provider = ""
            if not provider:
                result = distribution.resolve(period, game, CURRENT_REVISION, downloads=downloads)
                if result.ready and result.checksum:
                    provider = result.provider
            results.append((game, path, provider))
        return results

    print(f"正在核对 {len(periods)} 个档期的发布缓存…", flush=True)
    with ThreadPoolExecutor(max_workers=4) as workers:
        for index, (period, results) in enumerate(zip(periods, workers.map(prepare_period, periods)), 1):
            for game, path, provider in results:
                if provider and path.is_file():
                    paths.add(path)
                    counts[provider] += 1
                else:
                    missing.append((period, game))
            if index % 25 == 0:
                print(f"已核对 {index}/{len(periods)} 个档期", flush=True)

    print(f"发布缓存 {len(paths)}/{len(periods) * len(storage.GAMES)}：{dict(counts)}", flush=True)
    for period, game in missing:
        print(f"配信暂不可用：{period.start} {period.name} ({storage.GAMES[game]})", flush=True)
    return paths


def copy_to(destination: Path, paths):
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(calendar.CACHE, destination / calendar.CACHE.name)
    packages = destination / distribution.CACHE.name
    packages.mkdir(exist_ok=True)
    for path in paths:
        shutil.copyfile(path, packages / path.name)
    for key, kind, revision in (("raid", "raid", CURRENT_REVISION), ("outbreak2", "outbreak", 1),
                                ("outbreak3", "outbreak", CURRENT_REVISION)):
        try:
            payload = activities.clear_payload(kind, revision, online=False)
        except storage.UserError:
            continue
        target = destination / "clear" / key
        target.mkdir(parents=True, exist_ok=True)
        for name, content in payload.items():
            (target / name).write_bytes(content)
