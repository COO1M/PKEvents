# PKEvents

PKEvents 是一款用于查看、应用和清除宝可梦游戏活动配信的 Windows x64 工具，目前支持《宝可梦 朱／紫》4.0，也提供背包编辑和存档 ZIP 管理。工具直接处理标准 `main` 存档文件，已在 Ryujinx 上实测。使用其他模拟器时，请选择该模拟器的 `main` 所在目录。

## 使用发布包

1. 完整解压 ZIP，运行 `PKEvents.exe`。
2. 选择对应的 `Pokemon Scarlet` 或 `Pokemon Violet` 标签。将包含 `main` 的文件夹填为「存档目录」，再填写「备份目录」。
3. 操作存档前关闭模拟器。使用「活动」或「背包」前，点击「读取存档」。

### 主要功能

- **活动**。可查看团体战和大量出现的档期、登场内容，以及当前存档中的活动。选中标为「可导入」的活动，点击「备份并保存」即可应用。清除按钮只处理当前选中的活动类型。用「刷新日历」更新档期，用行内「刷新」重新下载该期配信。发布包自带离线配信缓存。
- **背包**。可按口袋查看物品，也可添加物品、修改数量或撤销待保存的修改。确认后点击「备份并保存」。
- **存档与备份**。填好两个目录后，可用「导出存档 ZIP…」或「从存档 ZIP 恢复…」。选择框默认打开备份目录。`main` 缺失或损坏时，也可以从对应游戏的备份 ZIP 恢复。

应用活动后如果游戏里仍显示旧点位，重新进入游戏并等待点位刷新。

## 开发

### 构建与验证

在项目根目录打开 PowerShell，将第一行的路径换成本机的 64 位 Python 3.13 解释器。创建 `.venv` 并构建辅助程序后，即可启动源码版。

```powershell
& 'C:\path\to\Python313\python.exe' -m venv .venv
./build.ps1 -HelperOnly
.\.venv\Scripts\python.exe -B app.py
```

运行 `./build.ps1` 构建完整发布包。脚本使用项目内的 .NET SDK 和依赖缓存，通过固定版本的 PKHeX.Core 构建 Windows x64 辅助程序，再用 PyInstaller 打包界面。发布前会尝试刷新日历，并核对 `.build/release-data/` 中的配信缓存，补充缺少的文件。SDK、依赖、工作目录和产物都放在 `.build/` 下。 [构建脚本](build.ps1) · [SDK 版本](tools/bootstrap_sdk.py) · [辅助程序依赖](helper/SaveEditor.csproj) · [发布缓存](tools/release_cache.py)

分发包为 `.build/PKEvents-win-x64-YYYY.MMDD.HHMM.SS.zip`。打包时生成的时间戳写入 ZIP 文件名和 `PKEvents.exe` 的文件版本、产品版本。发布版窗口标题直接读取 EXE 的产品版本。 [打包脚本](tools/package_app.py) · [窗口版本读取](pkevents/ui.py)

构建辅助程序后，准备测试数据并从仓库根目录运行自动化测试。

```powershell
.\.venv\Scripts\python.exe -B -m tools.prepare_test_fixtures
.\.venv\Scripts\python.exe -B -m unittest discover
```

准备脚本按固定的 EventsGallery 提交和 SHA-256 核对四套测试配信，把文件保存到 `.build/test-events/`。它复用校验通过的文件，并补齐缺失或损坏的文件。准备完成后，可离线运行自动化测试。 [测试数据清单](tests/fixtures/manifest.json) · [数据准备脚本](tools/prepare_test_fixtures.py) · [自动化测试](tests/)

手动冒烟复用这批测试配信。提供《朱》和《紫》的 `main` 路径，脚本会在临时目录中操作存档副本。

```powershell
.\.venv\Scripts\python.exe -B -m tools.smoke_test '朱存档目录\main' '紫存档目录\main'
```

### 存档与备份

- **路径和设置**。路径输入会去掉一对外层双引号。导出和恢复要求两栏都指向现有文件夹，点击时再次检查。手动读取成功并通过游戏版本校验后，才记住新的存档目录。读取失败会保留上次成功的设置。源码版使用 `.build/dev-data/`，发布版使用 EXE 旁的 `data/` 保存设置和缓存。 [界面逻辑](pkevents/ui.py) · [路径与数据目录](pkevents/storage.py)
- **游戏和进程校验**。辅助程序读取 `main` 时检查完整性，识别《朱》或《紫》，并返回存档格式版本 `SaveRevision`。导出和写入前会按进程名检查 Ryujinx、Ryubing 是否已关闭。使用其他模拟器时，请手动关闭后再操作。 [存档识别](helper/Program.cs) · [进程检测](pkevents/storage.py)
- **目录锁与写入**。同一存档目录一次只执行一项导出或写入。活动和背包在临时副本上修改。实际写回前先生成原文件的 ZIP 备份并验证完整性，再校验生成结果和当前目录快照。文件在操作期间发生变化时中止写入。通过检查后，用临时文件原子替换 `main`。 [目录锁与写入事务](pkevents/storage.py) · [辅助程序写入校验](helper/Program.cs)
- **ZIP 与恢复**。单次备份和恢复最多处理 128 个文件，解压后的总大小上限为 128 MiB。恢复会检查 ZIP 条目、`main` 所属游戏和目标目录。确认后再次比较目标快照，有原文件时先备份，然后只恢复 ZIP 列出的文件。程序生成的备份 ZIP 和临时文件受保护。写入中途失败时，尝试回退已写入的条目，并报告回退失败的文件和可用的备份路径。 [ZIP 校验与恢复](pkevents/storage.py)

### 日历与配信

- **日历**。Bulbapedia 提供活动名称和档期。刷新时读取主页面及其列出的年度页，各页独立更新，失败页沿用已有的本地数据。最近完整刷新时间在全部成功后更新。单页响应上限为 4 MiB。档期用于展示，离线游玩可以保留已经导入的活动。 [日历解析与更新](pkevents/calendar.py)
- **配信来源与格式**。配信是实际写入存档的活动文件。发布包预置 `SaveRevision = 2` 的活动缓存，运行时按档期、游戏和存档格式区分缓存。查找时优先使用本地数据，其次查询 CitrusBolt 的两个游戏来源，最后尝试 EventsGallery。EventsGallery 按已有档案关联读取，缺少关联或手动刷新时也会尝试在线目录。在线来源索引的内存缓存有效期为 300 秒。 [配信查找与版本选择](pkevents/distribution.py) · [发布缓存策略](tools/release_cache.py)
- **配信校验与刷新**。按目标格式选择完整的一组文件，由辅助程序检查结构并解析登场内容。本地 ZIP 会验证记录的 SHA-256；CitrusBolt 候选还需与档期名称或已关联档案匹配。单个配信文件的下载上限为 512,000 字节，单个配信缓存解压后的总大小也以 512,000 字节为限。点击行内「刷新」会重新下载和校验，刷新失败时保留仍可验证的原缓存。 [缓存校验](pkevents/distribution.py) · [刷新处理](pkevents/ui.py)
- **清除与旧配信**。清除只处理当前选择的活动类型。清除数据来自固定提交的 EventsGallery，按文件核对 SHA-256，缺失或损坏时尝试重新下载。应用缺少蓝莓学园区域数据的旧大量出现配信时，用相应的清除数据补齐该区域。 [清除数据与配信准备](pkevents/activities.py) · [活动写入](helper/Program.cs)

### 背包

- 添加与修改先形成待保存项。「撤销此项」恢复选中物品的原数量，「撤销全部」清除本轮修改。「备份并保存」一次提交所有待保存项。重新读取存档或在活动写入、恢复后重载背包时，会清空现有待保存项。 [背包状态与提交](pkevents/ui.py)
- 修改数量填写保存后的总数。普通物品可设为 `0`，表示删除，数量上限由 PKHeX.Core 根据口袋和物品给出。重要物品通常只读，幻之桃桃果可以在尚未拥有时添加 `1` 个。番外篇的 DLC 和剧情条件由游戏判断。辅助程序写入后重新读取结果，检查数量和存档区块。 [物品规则与校验](helper/Program.cs)

### 后台任务

界面通过主线程接收后台任务结果。以下为各层的并发上限。

| 层级 | 上限 | 用途 |
| --- | ---: | --- |
| Python 通用任务池 | 3 | 日历刷新、配信查询和存档操作共用。繁忙时按现有队列等待。 |
| Python 本地缓存校验 | 2 | 后台解析发布包或本地已有的配信。 |
| 配信文件下载 | 4 | 多个配信请求共用文件下载池。 |
| 日历年度页 | 4 | 同一次日历刷新中并行读取年度页。 |
| PKHeX 辅助进程 | 3 | 同时处理的请求数。后台校验最多占 2 个，有前台请求等待时优先让前台进入。 |

- HTTP 请求的网络操作超时为 12 秒。与辅助进程通信时，每次发送后最多等待 30 秒。辅助进程通信失败会尝试重启并重试一次。连续失败时暂停后台校验，下次前台请求可重新触发恢复。
- 退出时标记取消，撤销尚未开始的后台任务，再等待已提交的导出和写入收尾。网络读取在请求前后检查取消，正在读取的响应可能让退出多等一会儿。

[任务调度与关闭](pkevents/ui.py) · [网络读取与下载池](pkevents/activities.py) · [日历并发](pkevents/calendar.py) · [辅助进程通信](pkevents/helper_session.py)

## 致谢

- 存档解析和编辑使用 PKHeX.Core，活动写入与清除规则参考 Tera Finder。 [PKHeX](https://github.com/kwsch/PKHeX) · [Tera Finder 4.3.8](https://github.com/Manu098vm/Tera-Finder/releases/tag/4.3.8)
- 活动档期来自 Bulbapedia，配信档案来自 CitrusBolt 和 EventsGallery。 [Bulbapedia](https://bulbapedia.bulbagarden.net/wiki/Pok%C3%A9_Portal_News) · [CitrusBolt](https://citrusbolt.net/bcat/) · [EventsGallery](https://github.com/projectpokemon/EventsGallery)

发布包随附辅助程序源码、对应的 PKHeX 上游源码及第三方组件许可证。PKHeX.Core 使用 GPL-3.0。
