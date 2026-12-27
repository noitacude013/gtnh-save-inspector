# GTNH Save Inspector v1.4.0

只读检查 **GT New Horizons** 存档和运行中的机器。支持 Minecraft 1.7.10，内置 GTNH 2.8.4、2.9.0 机器配置包。

[GUI 图解](#gui) · [AI 调用指南](#ai) · [全部命令](#commands) · [完整参数](README_zh.md) · [v1.4.0 变化和验收](docs/v1.4.0.md) · [English](README_en.md)

## 先跑一次

在项目根目录打开终端，使用 Python 3.9 或更高版本。离线检查和浏览器界面只需 Python 标准库。

```powershell
python -m gtnh_save_inspector --version
python -m gtnh_save_inspector --no-config check --world tests/fixtures/world --machine 15410 --expect-count 1 --require-field max --expect "progress>0" --json
```

示例存档随项目提供。预期得到 `PASS`。在 `evidence.machines` 里能看到主世界 `1,49,1` 的鸿蒙之眼，进度为 `29178/39850`。

需要短命令时，在项目根目录运行 `python -m pip install -e .`。下文的 `gtnh-inspect` 也可以直接换成 `python -m gtnh_save_inspector`。

<a id="gui"></a>

## GUI 图解

Windows 可双击 `launch-gui.cmd`。其他环境运行 `gtnh-inspect gui`。安装 `python -m pip install -e ".[gui]"` 后可以使用独立窗口。加 `--browser` 可直接打开浏览器。

### 1. 选择存档

在「世界/存档」里填入 `saves` 目录、实例目录、单个存档或备份 ZIP，点「扫描」，再点目标卡片。想先练习，填 `tests/fixtures`，选 `world`。

浏览和扫描只影响当前窗口。要让下次启动或 CLI 使用这个世界，请在「设置」里保存默认路径。

![选择项目自带的 world 示例存档](docs/images/gui-world.png)

### 2. 找到机器

打开「机器浏览」，维度填 `overworld`，过滤填 `progress>0`，点「扫描」。示例会列出 3 台机器。

- 多个维度用逗号分隔。目录名本身含逗号时用双引号包住，例如 `"alpha,beta", DIM1`。只填分隔符会提示输入无效。
- 点一行看详情。「原始 NBT」只预览当前区块。要确认坐标唯一，用 `show --strict`。
- 搜索框支持坐标、机器名、数字 ID 和字段路径。试试 `15410` 或 `stored.fluid.hydrogen`。点 `PROGRESS` 或 `TOTALRUN` 排序。
- 默认查多方块控制器。找单方块、仓、总线或管线时勾选「包含单方块/仓室/总线」。
- 点「保存快照」留作对比。点「复制扫描命令」可在 Windows PowerShell 5.1 或 PowerShell 7 中重放查询。
- 如果提示有区块未核实，先关闭「快速扫描」并重新扫描，再保存快照。即使已找到机器，漏读的区块也可能影响总数。

![浏览三台机器，右侧显示鸿蒙之眼的进度和停机原因](docs/images/gui-scan.png)

### 3. 比较前后状态

打开「快照与 Diff」。先试试项目自带的两份快照，依次粘贴 [`examples/before.json`](examples/before.json) 和 [`examples/after.json`](examples/after.json) 的路径，每次点「导入」。如果从其他目录启动，请粘贴完整路径。

1. A 选旧快照，B 选另一份新快照，点「对比」。文件被替换时，请刷新列表后重新选择。
2. 先看范围提示，再看变化。点一行可并排查看 A、B 的历史记录。表中的「不存在」表示缺少这个键，`null` 表示键存在但值为空。`["n.k"]` 是一个键，`n.k` 是两层。
3. 要把结果交给 AI，点「复制摘要」或「复制对比命令」。导入 `--report` 报告可查看结论和样本，关联的快照需单独导入。「读取当前 NBT」会重新读取当前存档。

示例应显示 2 条变化。鸿蒙之眼的 `progress` 从 29178 变为 29378，储氢量从 0 变为 1000。比较自己的存档时，用相同范围和筛选条件保存两次快照。

![快照对比列出两台机器的字段路径、前后值和增量](docs/images/gui-diff.png)

### 4. 观察运行中的机器

需要 JDK 11+，并先进入游戏世界。在「在线探针」点「查找游戏」。如果有多个候选，点选目标 PID。填机器类、维度和采样间隔，点「连接」。结束时点「停止」。

探针只看到已加载的区块。机器栏可以填类别或 ID，例如 `hatch,15410` 会查所有仓和 15410 号机器。「查 chunk」输入方块 X、Z。「查 TE」输入方块 X、Y、Z。新连接或单点检查可能接管已有监控。

告警会保留最近一次命中的坐标和实测值。连接期间更改整合包版本，停止并重连后生效。

![在线探针观测到维度 180 的鸿蒙之眼，进度为 25/60](docs/images/gui-live.png)

图中运行的是实际探针，目标为隔离 JVM 中的模拟机器。请使用自己游戏的 PID 和坐标。

「设置」可选整合包版本、默认路径、语言和明暗主题。清理前可预览临时日志，手动保存的快照和 CSV 会保留。

<a id="ai"></a>

## AI 调用指南

可以直接把这段任务交给 AI。换成实际存档时，请同时改路径、维度、坐标和期望值。

> 用本项目的 CLI 检查 `tests/fixtures/world` 主世界的 `1,49,1`。这里应有一台 ID 为 `15410` 的机器，`progress` 大于 0，`max` 有值。保存快照和判定报告。告诉我结果、实测值和文件路径。证据不足时说明缺什么。

**先查字段，再选目标，最后做断言。** 下面的命令可以在项目根目录依次运行。

```powershell
gtnh-inspect capabilities --command check --json
gtnh-inspect machines --profile 2.8.4 --query 15410 --schema --field progress,max --json
gtnh-inspect --no-config scan --world tests/fixtures/world --profile 2.8.4 --group-by machine --out before.json --strict --json
gtnh-inspect check --snapshot before.json --dim 0 --pos "1,49,1" --machine 15410 --expect-count 1 --require-field max --expect "progress>0" --report check.json --json
```

- `--where` 选出要检查的机器。`--expect` 要求选中的每台都满足条件。把待验证的条件放进 `--where` 会隐藏不合格的机器。
- 用 `capabilities` 查参数依赖和冲突。自动验收建议指定 `--no-config`、存档绝对路径、版本和数字 ID。需要自动选版时用 `--profile auto`。
- 一个参数只放一个条件。多项都要满足时，重复写 `--where` 或 `--expect`。开关写 `true`、`false`，计数写数字。文本 `"0"`、数字 `0` 和布尔 `false` 含义不同。
- 用参数数组调用 CLI。单值选项只传一次，`--machine` 与 `--mte` 算同一项。`--where`、`--dim`、`--expect` 可以重复。
- 离线 `--machine` 每次填一个 ID。逗号多选只用于在线采样。数字不要加千位分隔符。查主世界用 `--dim 0`，查同名子目录用 `--dim ./0`。
- 只看数量用 `--count`，只看摘要用 `--summary`。分页从 `--offset 0 --limit 20` 开始，按 `page.next_offset` 续读。若看到 `page.restart_offset`，丢弃早停结果，从第 0 条重读。
- 核对数量时，优先用 `check --world` 加 `--machine ID`。跨类别查找需加 `--all`。遇到 `target_not_covered` 或 `unverified_chunks`，按目标范围用 `scan --strict --out` 重新采集。
- 每次测试使用独立的文件名。`before.json` 是快照，`check.json` 是判定报告。参数解析失败时，标准错误中的 `report_written: false` 表示旧报告仍在，不能用于本次验收。
- 等进程结束再下结论。断言要求退出码为 0 且判定为 `PASS`。如果管道中断，即使先读到了 `PASS`，也要按最终退出码处理。
- 按 UTF-8 分开读取标准输出和标准错误。`--json` 输出一个 JSON 文档，`--jsonl` 每行一条。加 `--safe-integers` 后，只把 `integer_paths` 标记的字符串还原为大整数。路径从当前文档或当前行开始。

**复用旧快照时**，查看 `scope.reasons` 或 `comparison.reasons`。遇到 `legacy_*_unverified` 或 `preview_unverified`，请用当前版本重新采集。`recorded_dims_only` 表示结论只覆盖文件列出的维度。[原因与处理](README_zh.md#checks)

**核对机型时**，保留原来的 `--machine`。在线按 ID、运行时类或类别采集的范围可能不同。换条件后遇到 `target_not_covered`，请按新目标重采。严格比较也会检查同一位置的运行时类变化。

### 判断测试结果

| 退出码 | 判定 | AI 应如何处理 |
|---|---|---|
| `0` | `PASS` | 记录通过的条件和证据 |
| `1` | `FAIL` | 对照期望值和实测值，报告失败样本 |
| `2` | `ERROR` | 读取标准错误，检查参数、文件和环境 |
| `3` | `INCONCLUSIVE` | 查看 `reason` 和范围信息，补齐证据后再判断 |

这张表适用于 `check`、带断言的 `diff` 和 `probe watch --require-match`。普通查询允许零命中。`scan` 和 `diff` 在范围不完整时可返回 `PARTIAL` 和退出码 0，自动验收请加 `--strict` 或 `--report`。`probe find` 找不到游戏时返回 1。

**比较重启前后。** 用相同参数生成 `after.json`，然后比较。下面允许 `progress` 和 `totalRun` 变化，最多允许 2 条记录发生变化。

```powershell
gtnh-inspect --no-config scan --world tests/fixtures/world --profile 2.8.4 --summary --out after.json --strict --json
gtnh-inspect diff --a before.json --b after.json --allow-field progress,totalRun --max-changes 2 --summary --report diff.json --json
```

先看 `comparison.status` 和 `reasons`。单边未确认的记录计入 `unobserved`。若有 `preview_unverified`，即使变化数为 0 也无法确认相同。请用同一新版工具重采两份快照。判断回档时还要核对运行时间、配方和停机原因。

要验证“完全没有变化”，用 `--max-changes 0`。`--strict` 只要求范围可比。按 `--machine` 比较时，原位置的机器进入或退出筛选也算一条变化，标记为 `selection_changed`。

**等待在线条件。** 先用 `probe find --json` 确认目标。`auto` 只接受唯一候选。收到 `ambiguous_pid` 时，核对 `candidate_pids` 和实例名，再传入明确的 PID。

```powershell
gtnh-inspect probe watch --pid auto --dim 180 --machine MTEEyeOfHarmony --until "progress>0" --require-match --samples 10 --timeout 30 --jsonl --history samples.jsonl --save last.json --report watch.json
```

条件命中后，CLI 保留命中帧并退出。未命中也可能写出最后一帧，判断时读取报告。GUI 的告警会继续监控。

<a id="commands"></a>

## 全部命令

每行省略了 `gtnh-inspect`。用 `命令 --help` 查看参数，或打开[完整参数与输出说明](README_zh.md)。

| 命令 | 用途 |
|---|---|
| `capabilities` | 查询命令、参数、格式和退出码 |
| `worlds` | 列出存档、备份和维度 |
| `machines` | 按名称或 ID 查机器与字段 |
| `show` | 查看一处坐标的标准字段 |
| `dump` | 查看该处的原始 NBT 预览 |
| `scan` | 批量查询、分组、导出 CSV 或快照 |
| `check` | 检查存档或快照，给出判定 |
| `diff` | 比较两份快照，检查变化数量和允许字段 |
| `probe find` | 查找运行中的游戏进程 |
| `probe worlds` | 查看加载中的维度和机器数 |
| `probe dump` | 采样一次 |
| `probe watch` | 持续采样，记录历史或等待条件 |
| `probe chunk` | 检查区块是否加载、修改标记和实体数 |
| `probe te` | 检查单个方块实体的类、字段和库存 |
| `probe stop` | 请求停止指定 PID 的探针 |
| `gui` | 启动图形界面 |
| `config path` | 查看配置文件位置 |
| `config show`、`config list` | 查看设置，`list` 是兼容别名 |
| `config set` | 保存默认值 |
| `config unset` | 移除一个默认值 |
| `extractors` | 查看提取器和已安装的机器配置包 |

## 继续阅读

[机器识别](docs/extractors.md) · [在线探针](docs/live-probe.md) · [GUI 接口](docs/gui.md) · [插件](docs/plugins.md) · [分享前检查隐私](docs/privacy.md) · [MIT 许可](LICENSE)

运行 `python scripts/verify_cli_verdicts.py` 可用合成存档检验真实 CLI 的判定。完整步骤见[本地验收](docs/v1.4.0.md#acceptance)。装有 JDK 11+ 时，运行 `python scripts/check_live_fixture.py` 可用模拟机器测试在线探针，无需启动游戏。
