# PKEvents

PKEvents 是一款用于查看、应用和清除宝可梦游戏活动配信的 Windows x64 工具，目前支持《宝可梦 朱／紫》4.0，也提供背包编辑和存档 ZIP 管理。工具直接处理标准 `main` 存档文件，已在 Ryujinx 上实测。使用其他模拟器时，请选择该模拟器的 `main` 所在目录。

## 使用发布包

1. 完整解压 ZIP，运行 `PKEvents.exe`。
2. 选择对应的 `Pokemon Scarlet` 或 `Pokemon Violet` 标签。将包含 `main` 的文件夹填为「存档目录」，再填写「备份目录」。
3. 操作存档前关闭模拟器。使用「活动」或「背包」前，点击「读取存档」。

### 主要功能

- **活动**。查看团体战和大量出现的档期、登场内容及存档中的活动。选择「可导入」的活动后点击「备份并保存」，或按类型清除配信。「刷新日历」更新档期，行内「刷新」重新下载配信。发布包自带离线配信缓存。
- **背包**。按口袋查看物品，可添加、改数量或撤销修改。点击「备份并保存」提交。
- **存档与备份**。填好两个目录即可导出或恢复 ZIP，选择框默认打开备份目录。`main` 缺失或损坏时，也可从对应游戏的 ZIP 恢复。

应用活动后如果游戏里仍显示旧点位，重新进入游戏并等待点位刷新。

## 开发

### 构建与验证

在仓库根目录用 Windows x64 Python 3.13 打包。

```powershell
python build/build.py
```

如果 Windows 用 Python 打开 `.py` 文件，也可双击 `build/build.py`。ZIP 存放在 `build/output/releases/`，完整运行版为 `build/output/PKEvents/PKEvents.exe`。构建依赖和数据保存在 `build/cache/` 和 `build/data/`。构建失败可查 `.build/build.log`，构建结束后可清理 `.build/`。 [打包入口](build/build.py)

**源码运行**。先构建辅助程序，再启动界面。

```powershell
python build/build.py --helper-only
python -B app.py
```

**验证**。构建辅助程序后，准备配信数据并运行测试。

```powershell
python -B -m tools.prepare_test_fixtures
python -B -m unittest discover
```

测试配信按固定的 EventsGallery 提交和 SHA-256 准备，保存在 `build/data/test-events/`。数据齐备后可离线测试。 [数据清单](tests/fixtures/manifest.json)

手动冒烟使用《朱》和《紫》的存档副本，并复用测试配信。

```powershell
python -B -m tools.smoke_test '朱存档目录\main' '紫存档目录\main'
```

构建使用固定版本的 .NET SDK、PKHeX.Core 和 PyInstaller。打包成功后才发布 ZIP、更新运行版。构建时间写入 ZIP 文件名和 EXE 版本，发布版窗口标题读取 EXE 的产品版本。 [构建脚本](build/build.py) · [SDK 版本](build/bootstrap_sdk.py) · [辅助程序依赖](helper/SaveEditor.csproj) · [版本写入](build/package_app.py)

### 存档与备份

- **路径与设置**。路径去掉成对外引号。导出和恢复前检查两个目录。用户读取成功且游戏匹配后才记住存档目录。源码版的设置和缓存位于 `build/data/dev/`，发布版位于 EXE 旁的 `data/`。 [界面逻辑](pkevents/ui.py) · [数据目录](pkevents/storage.py)
- **存档校验**。读取 `main` 时检查完整性、游戏和 `SaveRevision`。导出和写入前检查 Ryujinx、Ryubing 进程。 [存档识别](helper/Program.cs) · [进程检测](pkevents/storage.py)
- **写入事务**。导出和写入按存档目录加锁。活动和背包在临时副本上修改，先备份原文件并校验，再检查生成结果及目录快照。文件变化时中止，否则原子替换 `main`。 [写入事务](pkevents/storage.py) · [辅助程序校验](helper/Program.cs)
- **ZIP 与恢复**。备份和恢复限 128 个文件、解压后 128 MiB。恢复校验条目和游戏，复查目标快照并先备份已有文件，再写入 ZIP 列出的条目。保护工具生成的备份和临时文件。写入失败时回滚并报告未能恢复的文件及备份路径。 [恢复逻辑](pkevents/storage.py)

### 日历与配信

- **日历**。Bulbapedia 提供名称和档期。主页与年度页独立刷新，失败页使用本地数据。全部成功后更新最近完整刷新时间。单页上限为 4 MiB。已导入的活动可保留供离线游玩。 [日历解析与更新](pkevents/calendar.py)
- **配信来源**。按档期、游戏和存档格式区分缓存，优先使用本地数据，再查 CitrusBolt 两个游戏的档案及 EventsGallery。EventsGallery 优先使用已有档案关联，缺少关联或手动刷新时也查在线目录。来源索引缓存 300 秒。打包前尝试刷新日历，并补充 `build/data/release/` 中缺少的 `SaveRevision = 2` 配信。 [配信查找](pkevents/distribution.py) · [发布缓存](build/release_cache.py)
- **配信校验与刷新**。辅助程序检查完整配信组的结构并解析登场内容。本地 ZIP 核对 SHA-256，CitrusBolt 候选还须匹配档期名称或已关联档案。单个文件下载和单份缓存解压均限 512,000 字节。行内刷新失败时保留校验通过的原缓存。 [缓存校验](pkevents/distribution.py) · [刷新处理](pkevents/ui.py)
- **清除与旧配信**。清除数据来自 EventsGallery 固定提交，按 SHA-256 校验，缺失或损坏时重新下载。旧大量出现配信缺少蓝莓学园数据时以清除数据补齐。 [清除数据](pkevents/activities.py) · [活动写入](helper/Program.cs)

### 背包

- 修改先暂存，支持逐项或全部撤销，保存时一次提交。重新读取存档、写入活动或恢复后，重载背包并清空待保存项。 [背包状态与提交](pkevents/ui.py)
- 数量是保存后的总数，填 `0` 删除普通物品，上限由 PKHeX.Core 按口袋和物品决定。重要物品通常只读，尚未拥有幻之桃桃果时可添加 `1` 个。DLC 和剧情条件由游戏判断。写入后复查数量和存档区块。 [物品规则与校验](helper/Program.cs)

### 后台任务

界面在主线程接收结果。各层并发上限独立计算。

| 层级 | 上限 | 用途 |
| --- | ---: | --- |
| Python 通用任务池 | 3 | 日历刷新、配信查询和存档操作共用。繁忙时按现有队列等待。 |
| Python 本地缓存校验 | 2 | 后台解析发布包或本地已有的配信。 |
| 配信文件下载 | 4 | 多个配信请求共用文件下载池。 |
| 日历年度页 | 4 | 同一次日历刷新中并行读取年度页。 |
| PKHeX 辅助进程 | 3 | 同时处理的请求数。后台校验最多占 2 个，有前台请求等待时优先让前台进入。 |

- HTTP 网络操作超时为 12 秒，辅助进程请求超时为 30 秒。通信失败时重启并重试一次。连续失败会暂停后台校验，下次前台请求可触发恢复。
- 退出时取消未启动的后台任务，等待已提交的导出和写入完成。在途网络读取可能延后退出。

[任务调度与关闭](pkevents/ui.py) · [网络读取与下载池](pkevents/activities.py) · [日历并发](pkevents/calendar.py) · [辅助进程通信](pkevents/helper_session.py)

## 致谢

- 存档解析和编辑使用 PKHeX.Core，活动写入与清除规则参考 Tera Finder。 [PKHeX](https://github.com/kwsch/PKHeX) · [Tera Finder 4.3.8](https://github.com/Manu098vm/Tera-Finder/releases/tag/4.3.8)
- 活动档期来自 Bulbapedia，配信档案来自 CitrusBolt 和 EventsGallery。 [Bulbapedia](https://bulbapedia.bulbagarden.net/wiki/Pok%C3%A9_Portal_News) · [CitrusBolt](https://citrusbolt.net/bcat/) · [EventsGallery](https://github.com/projectpokemon/EventsGallery)

发布包随附辅助程序源码、对应的 PKHeX 上游源码及第三方组件许可证。PKHeX.Core 使用 GPL-3.0。
