# GTNH Save Inspector v1.4.0 命令手册

[返回首页](README.md) · [GUI 图解](README.md#gui) · [AI 调用指南](README.md#ai) · [English](README_en.md)

下文使用 `gtnh-inspect`。在项目根目录也可以使用 `python -m gtnh_save_inspector`。路径和条件建议加引号。示例中的 `tests/fixtures/world` 是项目自带的小存档。

## 1. 通用选项

| 参数 | 作用 |
|---|---|
| `-h`、`--help` | 查看当前命令的参数 |
| `--version` | 显示程序版本 |
| `--no-config` | 本次查询忽略已保存的默认值。用于 `gui` 时设置临时生效，手动导出仍会保留 |
| `--json` | 向标准输出写入一个 UTF-8 JSON 文档，适用于 GUI 以外的命令 |
| `--jsonl` | 每行一个 JSON 对象，适用于 `scan`、`diff`、`probe watch` |
| `--compact-json` | 把 JSON 压成一行，保留空值 |
| `--safe-integers` | JSON 输出、报告、采样历史中的超大整数转为十进制字符串。快照保留原始数字 |
| `--plugin PATH` | 加载可信的 Python 提取器。可重复，放在子命令前 |

`--json` 和 `--jsonl` 二选一。`--compact-json`、`--safe-integers` 和 `--no-config` 可放在命令前或后。`--no-config` 不会禁用环境变量 `GTNH_INSPECTOR_PLUGINS` 指定的插件。

程序调用建议直接传参数数组。单值选项重复会退出 2，例如同时传 `--machine` 和 `--mte`。可重复项见 `capabilities` 的 `repeatable`。Windows 下新建输出请用普通长文件名，避开 `LONGFI~1.JSO` 这样的短名。

## 2. 查命令、存档和字段

| 命令 | 选项和结果 |
|---|---|
| `capabilities` | 列出命令、参数、互斥关系、输出结构、机器配置包和退出码。`--command "probe watch"` 只查一项 |
| `worlds` | `--dir PATH` 接受实例、存档目录、单个世界或 ZIP。省略时使用配置里的 `saves`，再回退到 `./saves` |
| `machines` | `--query NAME_OR_ID` 搜索。`--profile` 选版本，`--category` 限定分类 |
| `machines --schema` | 必须给 `--query`。`--field progress,max` 只查指定字段，可重复 |
| `extractors` | 列出提取器、优先级和内置配置包 |

```powershell
gtnh-inspect capabilities --command "probe watch" --json
gtnh-inspect worlds --dir tests/fixtures --json
gtnh-inspect machines --query 15410 --profile 2.8.4 --schema --field progress,max,rocketTier --json
```

`commands["probe watch"].output` 说明单帧、多帧和逐行格式。`variants` 列出各选项的返回字段，`variant_precedence` 给出组合时的优先顺序。生成命令前检查 `requires`、`mutually_exclusive` 和 `conditional_constraints`。`keys` 只列稳定字段。

机器分类有 `multiblock`、`machine`、`hatch`、`pipe`、`storage`、`other`，按类别精确筛选。普通目录按类合并，`ids_by_pack` 列出各版 ID。数字 ID、字段和按版本分组的查询逐版返回。跨版本测试请明确 `--profile`。遇到仅大小写不同的机型名，使用准确拼写或数字 ID。

`compatibility_only: true` 表示有登记名和 ID，但缺少专用字段表。此时 `--schema` 仅列出通用字段。

`kind` 表示类型，`key` 表示存档键，`java_field` 表示运行时字段，`source` 标明来源。单位明确时会给出 `unit`。实际可读的字段取决于机器状态和版本。

`machines --json` 默认返回数组。分页后返回 `machines`、`count`、`page`。支持 `--count`、`--summary`、`--group-by category` 或 `--group-by pack`。字段定义需要逐条显示，不能和摘要一起用。

## 3. 选定对象

| 选项 | 用法 |
|---|---|
| `--world PATH` | 世界目录或 ZIP。若已设默认存档可省略 |
| `--profile VERSION` | 固定 `2.8.4` 或 `2.9.0`。`--profile auto` 本次自动识别 |
| `--dim DIM` | 离线支持维度名或数字 ID。可重复，省略时查全部维度 |
| `--machine NAME_OR_ID` | 选一个机型、类名、类别或十进制 ID。离线 `scan`、`check`、`diff` 兼容 `--mte`。离线不接受 `154,10` 这样的 ID 列表 |
| `--pos "X,Y,Z"` | 选择一个方块坐标。负数可写成 `--pos="-5,67,101"` |
| `--box "X1,Y1,Z1,X2,Y2,Z2"` | `scan`、`check` 可选长方体，包含边界，端点可反向。与 `--pos` 二选一 |
| `--where "FIELD OP VALUE"` | 按值筛选。重复条件需要同时成立 |
| `--all` | 扫描全部 GT 机器，包括仓、总线和管线。默认查多方块，显式指定机型可直接查单方块 |
| `--fast` | 浏览时先用 GT 特征键筛区块。加载插件、执行 `check` 或带 `--strict`、`--report`、`--out` 时关闭预筛选。实际状态见 `scope.fast` |
| `--jobs N` | 并行读取区域文件，默认 1。提前停止的扫描按顺序读取 |

自动选版先查 `level.dat` 中的模组版本，再用机器字段判断。重复、缺失或错位的坐标不参与投票。`profile_source` 为 `pinned`、`detected` 或 `auto`。遇到歧义，请查看 `scope.ambiguous_ids`。

普通浏览可按位置跳过无关区块。`check --world` 和带 `--strict`、`--report` 或 `--out` 的扫描会核对所选维度内的区块，防止漏掉放错位置的记录。`--limit`、`--top` 的早停规则仍生效。

条件支持 `<`、`<=`、`=`、`==`、`!=`、`>=`、`>`。大小比较的右边填有限数字。相等比较可以用布尔值、数字或字符串。数字不要加下划线或千位分隔符，科学计数法要写完整。请写 `29178` 或 `1e+3`。比较类似数字的文本时给值加引号，如 `extra.tag="29,178"`。

支持 `stored.fluid.hydrogen` 这样的路径，实际带点或方括号的键优先。预览截断导致路径有歧义时，字段按不可用处理。

从 v1.3.2 起，`fields.` 明确选择业务字段。`fields.level` 读 `level`，`fields.fields.level` 才读字面键 `fields.level`。同理，用 `fields.extractor` 选择插件的同名字段。迁移旧筛选和白名单时请核对键名。

双精度读数恰好表示有符号 64 位大整数时，按精确整数计算。其他浮点数按显示的十进制值比较，筛选、断言和差值使用同一规则。无法准确表示的差值为 `null`。布尔值用 `true` 或 `false`。`NaN` 和无穷大会标为不可用，包括预览省略的部分。

研究站判断完成用 `computationRemaining=0`，`computationProgress` 是显示比例。纳米芯片组装复合体的 `historySize` 统计全部历史。超级电容的储能在 `stored`，附加存储项在 `storedEntries`。离心中枢的小写库存标签在 `inventoryData`。净化设备的坐标在 `controller`，其他控制器数据见 `controllerDetails`。

`--dim 0` 和 `--dim overworld` 指主世界。若有同名子目录，用 `--dim ./0` 或 `--dim ./overworld`。嵌套目录要显式传入，如 `--dim Mods/DIM1`。目录和 ZIP 使用相同顺序。同一编号或忽略大小写后有多个目录时，用实际目录名和原始大小写。`--where dim=DIM1` 按标签逐字匹配，不会选中 `DIM_1`。

一个 ZIP 只能有一个顶层世界。目录和 ZIP 都按文件名识别 `level.dat`，忽略大小写。子存档的区块归子存档所有。

`scope.selection.missing` 统计候选机器缺少的字段。`unresolved` 单列仍可能影响结果的数量。候选数为零时，用已知字段定义核对拼写。无法验证的字段会提示 `missing_fields`。

```powershell
gtnh-inspect scan --world tests/fixtures/world --dim 0 --box "1,49,1,3,64,3" --where "progress>0" --where "max>=200" --json
```

## 4. 查一个坐标

```powershell
gtnh-inspect show --world tests/fixtures/world --dim 0 --pos "1,49,1" --fields progress,max --strict --json
gtnh-inspect dump --world tests/fixtures/world --dim 0 --pos "1,49,1" --max-items 32 --json
```

`show` 查看提取后的字段。`dump` 查看原始 NBT 预览，`--max-items` 默认 64。两者都支持 `--profile`。省略维度时默认取首个命中。

`--strict` 会检查所选维度的所有区块，确认坐标唯一。遇到重复、错位、区块读取失败，或有记录缺少坐标且无法排除它也在目标位置时，返回 3。大存档建议指定 `--dim`。`show --strict` 还会核对字段和机型版本。遇到 `ambiguous_profile` 时指定 `--profile`。单点未找到返回 2。要断言不存在，用 `check --expect-count 0`。

## 5. 批量扫描与分页

```powershell
gtnh-inspect scan --world tests/fixtures/world --sort progress --offset 0 --limit 2 --fields progress,max --out baseline.json --csv rows.csv --stats --json
```

| 选项 | 行为 |
|---|---|
| `--count` | 只看数量和完整性。纯文本模式可直接获得数字 |
| `--summary`、`--group-by FIELD` | 返回摘要或按字段分组。常用 `dim`、`machine`、`machineCategory`、`shutdown` |
| `--limit N`、`--top N` | 限定结果，0 表示不限。两项同时使用时取较小的正数 |
| `--sort FIELD` | 先扫描再排序。数值从大到小排列 |
| `--offset N` | 从第 N 条开始，首条为 0。显式使用后扫描全部匹配项，再分页 |
| `--fields A,B` | 裁剪显示字段，保留维度、坐标和机器标识 |
| `--out PATH`、`--csv PATH` | 保存结构化快照或表格。两者使用独立路径 |
| `--gzip` | 压缩 `--out` 快照。省略 `.gz` 时自动补上，直接使用 `.gz` 后缀也可压缩 |
| `--compact` | 省略普通空字段。保留可能遮住嵌套路径、数组下标或行元数据的空键 |
| `--meta KEY=VALUE` | 添加快照标签，可重复。与内置元数据重名的标签移到 `snapshot.meta.user` |
| `--detail`、`--quiet` | 展开文本详情或隐藏逐台输出 |
| `--stats` | 显示区域、区块、方块实体和解析错误统计 |
| `--strict`、`--report PATH` | 要求证据完整。后者再写一份 JSON 判定报告 |

**分页从 `--offset 0 --limit 2` 开始。** 标准输出显示前两条，`--out` 和 `--csv` 仍保存全部匹配项。用 `page.next_offset` 读取下一页，值为 `null` 时结束。

只传 `--limit` 或 `--top` 可能提前停止，导出也只有这部分。若有 `page.restart_offset=0`，此时 `total` 和 `next_offset` 均为 `null`。需要完整结果时丢弃已读的部分，加 `--offset 0` 重读，避免重复或漏行。

`scan --json` 的记录在 `entries`，范围在 `snapshot.meta.scope`。`--summary` 把范围放在顶层 `scope`。`--jsonl` 每行一台机器，不能和汇总选项合用。

`--group-by` 会核对长值的省略摘要。两个分组的 `value` 看起来相同时，查看 `preview_hashes` 和 `byte_paths`。若锻炉升级条目的物品或数量可能藏在截断部分，分组会列出 `unverified_members`，严格模式返回 3。

<a id="checks"></a>

## 6. 断言和复验

```powershell
gtnh-inspect check --snapshot baseline.json --dim overworld --machine 15410 --expect-count 1 --require-field progress,max --expect "progress>0" --report verdict.json --json
```

- `check --world PATH` 重新扫描，支持第 3 节的范围选项。`check --snapshot PATH` 直接复验已保存的记录，可继续用 `--dim`、`--pos`、`--box`、`--machine` 和 `--where` 缩小范围。
- `--expect-count N` 要求正好 N 台，省略时至少一台。用 `--expect-count 0` 检查没有违规项时，把违规条件写进 `--where`。
- 对 `extra`、`raw`、`stored` 和 `storedEntries` 下类型不固定的子字段，文本等值条件只选相同的文本。字节和字典不会转成同名文本。
- 过滤和断言只比较单个值。用 `--pos "1,49,1"` 指定坐标，用 `mID=15410` 查编号，用 `inventory.itemCount>0` 查物品总数。不要直接比较 `pos`、`machineIds` 或 `inventory`。
- 找指定机器优先用 `--machine ID`。例如检查 40 号能源仓，用 `--machine 40` 或 `--all --where "mID=40"`。默认范围只查多方块。`--where machine=名称` 需要准确拼写，区分大小写。
- `--require-field A,B` 要求每台都有非空值。完整记录缺少必需字段时判失败，数字 0 和布尔假都是有效值。
- 每个参数只传一条条件。写成 `--where "progress>0" --where "max>0"`。开关用 `true` 或 `false`，计数用数字。文本、布尔值和数值不能靠 `!=` 互相排除。
- `--expect "progress>0"` 检查每一台。多条规则可重复写。值缺失会导致无法判定。数量为 0 的断言不能同时要求字段。
- `--report PATH` 保存报告。`check --json` 在标准输出返回同一份判定，报告中的机器样本最多 10 条。

快照有筛选或边界时，只能证明记录范围内的情况。未采到、坐标冲突、字段缺失、解析失败、旧快照缺少范围等情况，都可能让结论变为 `INCONCLUSIVE`。

v1.3.3 及更早版本可能漏扫 `overworld/region` 子目录。复验时，`scope.recorded_dims_only` 或 `comparison.recorded_dims_only` 提醒你只核对了文件列出的维度。要确认全世界总量，请重新扫描。请保留文件和 `scope` 中的版本号。两处版本不同时按较早版本核验，无法识别的版本返回 3。

只写 `check --snapshot 文件` 会检查已保存的记录。指定新目标时，必须能证明新范围没有扩大。比如原快照筛选了 `progress>100`，复验 `progress>200` 有效。改成 `progress>0` 需要重扫。新增机型、维度或坐标时，请一并保留原筛选条件。

按机型筛过的旧快照可能缺少 `scope.selector_exceptions`。改用新 ID 或别名时，如果无法排除其他同名、同 ID 机器，工具会返回 3。可以按原条件复验，或用 `scan --all --strict --out` 重采。

插件可以自定义 `machineName` 等字段。复验按机型采集的快照时，请保留 `--machine`。新加载的插件不能扩大旧快照的覆盖范围。旧版插件快照如果无法排除 `--compact` 省略了同名空键，嵌套字段也需要重采。

遇到 `unknown_machine`，先用 `machines --query` 核对机型拼写。遇到 `target_not_covered`，请直接扫描目标，或用 `scan --all` 重新采集。`missing_fields` 表示缺少判断所需的字段。

| 其他原因 | 处理 |
|---|---|
| `scope_conflict` | 记录与声明的数量、位置、机型或筛选条件矛盾。核对 ID、类别和版本，再重新采集 |
| `legacy_filter_unverified` | 旧版筛选可能丢失记录。用当前版本按相同目标重采 |
| `legacy_inventory_unverified` | 旧版可能漏读物品，或把小写 `inventory` 当成实际库存。即使数量非零，也请重采 |
| `legacy_dimensions_unverified` | 旧版可能漏扫同名目录。用实际维度名重采，确认全世界为空时请重扫所有维度 |
| `legacy_bytes_unverified` | 无法区分旧字节数组、文本和同形对象。用同一新版工具重采两边 |
| `legacy_number_unverified` | 旧读数丢失类型，或无法确认大整数的零值。请重新采集 |
| `legacy_fields_unverified` | 旧版缺少部分控制器信息或动态开关的完整读数。请重采 |
| `legacy_boolean_unverified` | 旧版把不同的非零值都保存成 `true`。要验证原始开关，请重采 |
| `legacy_identity_unverified` | 旧文件可能漏掉了缺少 ID 的 GT 机器。请按目标机型重新扫描 |
| `unverified_chunk_modified` | 只有一边记录了区块修改状态。请用一致的设置重采 |
| `identity_conflict` | 机器 ID、运行时类或选定版本不一致。核对 `--profile` 和实际整合包 |
| `unverified_world` | 世界头无效或缺失。核对路径和 `level.dat` |
| `unverified_chunks` | 有区块未核实，零命中和非零数量都无法确认。改用 `check --world`，或用 `scan --strict --out` 重新采集 |
| `ambiguous_dims` | 数字 ID 对应多个维度目录。改用明确目录名 |
| `invalid_fields` | 存在无效读数。查看 `invalid_fields` 中的路径 |
| `plugins_mismatch` | 两次采集的插件不同。使用相同插件重新采集 |
| `incomplete_sample` | 在线采样存在中断或漏读。检查游戏状态和 `scope.failed_dims`，再重新采样 |

## 7. 比较快照

沿用第 5 节的 `baseline.json`。再扫一次示例存档，生成 `after.json`。示例存档没有变化，预期为 0 条差异。

```powershell
gtnh-inspect scan --world tests/fixtures/world --summary --out after.json --json
gtnh-inspect diff --a baseline.json --b after.json --strict --summary --json
gtnh-inspect diff --a baseline.json --b after.json --ignore idleSinceStop --allow-field progress,totalRun --max-changes 2 --report diff.json --json
```

`chunk_modified` 表示区块修改状态，`fields.chunk_modified` 表示同名业务字段。`--ignore`、`--allow-field` 也按这两个路径分别生效。

`comparison.preview_equality` 为 `legacy-representation` 时，旧摘要可能把省略部分的 `1` 和 `1.0` 算成一次变化。`comparison.legacy_boolean_fields` 列出的开关只能比较保存后的状态。要核对原始值，用新版对两边重新采集。

要复现 GUI 教程里的两条变化，运行 `gtnh-inspect diff --a examples/before.json --b examples/after.json --strict --json`。

| 选项 | 行为 |
|---|---|
| `--a PATH`、`--b PATH` | 旧快照和新快照，支持 JSON 或 JSON.gz |
| `--machine NAME_OR_ID` | 新旧机型有一侧匹配就保留这条变化 |
| `--ignore A,B` | 忽略指定字段或子字段，可重复。例 `--ignore extra.tank.amount` |
| `--allow-field A,B` | 保留变化，仅允许指定字段或子字段改变。增删和更换机型均不通过 |
| `--max-changes N` | 最多允许 N 条记录变化。填 0 要求无变化 |
| `--strict` | 范围不可比时返回 3。断言和 `--report PATH` 自动要求证据完整 |
| `--allow-partial` | 查看单边记录。`uncertain=true` 表示无法确认增删，不能据此判定通过。与 `--strict` 互斥 |
| `--count`、`--summary`、`--group-by` | 返回数量、摘要，或按 `status`、`machine`、`dim` 分组 |
| `--offset N`、`--limit N` | 仅限制显示。文本默认 30 条，JSON 默认全部 |

比较按维度和方块坐标对齐。`comparison.status` 为 `comparable`、`partial` 或 `unknown`。先检查 `reasons`、`duplicates`、`unobserved` 和 `unobserved_fields`，再看 `changes` 中的 `before`、`after`、`delta`。断言在忽略指定字段后、分页前执行。`--jsonl` 每行一条变化。

`--ignore` 和 `--allow-field` 优先匹配字面键。若存在 `foo.bar`，允许它变化不会放行嵌套对象 `foo` 下的 `bar`。`items[0]` 可指定第一个元素，`items` 覆盖整个列表。按 `--machine` 比较时，`selection_changed=true` 表示同一位置进入或退出筛选。`matched_before` 和 `matched_after` 给出两侧状态，字段白名单不会放行此变化。

长字段只显示预览。`preview_count` 记录摘要数，`preview_hashes` 核对省略内容，`preview_kinds` 区分省略提示和真实的 `...` 键。省略内容变化时，路径以 `.__omitted__` 结尾。`comparison.preview_unverified` 大于 0 时，严格比较返回 3，请用同一新版工具重新采集。检查具体值可用 `dump` 或专用提取器。

锻炉升级预览会分别保留真实物品和数量。提示不参与筛选和断言。`.__omitted__` 和 `.__type__` 是差异说明，直接写入白名单或忽略列表不能放行合成变化。要放行这类变化，请指定对应的真实字段，并注意这也会放行它的其他子项。

字节数组以十六进制显示。`byte_paths` 记录它们在每行 `fields` 中的路径，`byte_count` 记录路径数。`check` 示例的路径从 `values` 算起。`--group-by` 的路径从当前分组算起，以 `value` 开头。普通对象也可以有 `hex` 键，判断类型请读路径标记。字节数组和同形对象互换时，变化路径以 `.__type__` 结尾。

两份快照都记录世界指纹且不匹配时，比较会提示来源不同。摘要和范围检查能发现部分缺失或矛盾，无法证明文件未经改写。

摘要路径里的字面点号写成 `%2E`。例如 `extra.box%2Esub` 是一个含点号的键，`extra.box.sub` 是两层键。忽略父字段时也会忽略它下面的数组变化。

同一坐标换了机器时，`identity_changed` 为 `true`。查看 `machine_id_before` 和 `machine_id_after`，在线类名变化看 `runtime_class_before` 和 `runtime_class_after`。忽略 `mID` 也会保留换机记录。区分空值与缺键请看 `before_present` 和 `after_present`。

## 8. 在线探针

先进入世界。需要可附加到目标进程的 JDK 11+。若找到多个进程，明确传入 PID。下列坐标和 PID 请换成自己的。

```powershell
gtnh-inspect probe find --json
gtnh-inspect probe worlds --pid 12345 --json
gtnh-inspect probe dump --pid 12345 --dim 180 --machine MTEEyeOfHarmony --save sample.json --json
gtnh-inspect probe chunk --pid 12345 --dim 180 --x 104 --z 136 --json
gtnh-inspect probe te --pid 12345 --dim 180 --pos "104,49,136" --json
gtnh-inspect probe watch --pid 12345 --dim 180 --machine MTEEyeOfHarmony --samples 10 --interval 1000 --timeout 30 --until "progress>0" --require-match --jsonl --history history.jsonl --save hit.json --report watch.json
gtnh-inspect probe stop --pid 12345 --json
```

| 子命令 | 功能和专用选项 |
|---|---|
| `probe find` | 列出候选进程。无候选时 `found=false`，返回 1 |
| `probe worlds` | 已加载世界、方块实体数量和常见机型。默认等待 20 秒，支持 `--out` |
| `probe chunk` | 传 `--dim`、`--x`、`--z`。X 和 Z 是方块坐标，默认等待 15 秒 |
| `probe te` | 传 `--dim` 和 `--pos`。查看方块实体、字段和库存，默认等待 15 秒 |
| `probe dump` | 单次采样，默认等待 30 秒 |
| `probe watch` | 连续采样，默认 1 秒一次，60 秒结束 |
| `probe stop` | 请求停止指定 PID 的探针 |

除 `find` 外可传 `--pid N` 或 `--pid auto`。自动选择只接受一个候选。没有候选时返回 `no_game`，多个候选时返回 `ambiguous_pid` 和 `candidate_pids`，两者退出码均为 2。用 `probe find --json` 核对实例，再指定 PID。

附加时可用 `--java PATH` 指定 JDK 的 java 程序。`--timeout` 单位为秒。再次连接或做单点查询可能接管同一 PID 的监控。

`probe dump` 和 `probe watch` 支持按机型、类别或数字 ID 查询。逗号分隔表示任选其一，例如 `--machine "hatch,15410"`。默认查询多方块，`--all`、`--machine all` 或 `--machine "*"` 可查全部。

**`probe dump` 和 `probe watch` 的通用选项**

| 选项 | 行为 |
|---|---|
| `--machine`、`--dim`、`--all`、`--max` | 先限定机器和数字维度，再按采样上限取数据。维度可重复。上限默认 500，填 0 也用 500 |
| `--where`、`--fields`、`--detail` | 在采样后筛选、裁剪显示字段或展开文本详情 |
| `--world PATH`、`--profile VERSION` | 借用离线存档的维度名，或指定解码版本 |
| `--save PATH` | 保存快照，保留完整字段。连续采样会更新该文件，命中时保存命中的机器 |
| `--report PATH` | 写出最终状态、原因、采样范围和证据路径 |
| `--out PATH` | 追加原始 Agent 日志，供排查问题使用。另有同名 `.log` 文件 |

**`probe watch` 的专用选项**

| 选项 | 行为 |
|---|---|
| `--samples N`、`--interval MS` | 样本数和间隔。样本数默认 0，表示不限次数。间隔至少 100 毫秒 |
| `--timeout 0` | 关闭时间限制。无人值守测试建议明确设置超时 |
| `--changes`、`--min-delta N` | 只看变化，过滤小于阈值的数值增量 |
| `--until "progress>0"` | 任一台机器同时满足全部条件即停止。可重复 |
| `--require-match` | 配合 `--until`，要求在观察窗口内命中 |
| `--history PATH` | 追加 JSONL。每帧保留本次采到、尚未按 `--where` 和 `--fields` 裁剪的记录 |
| `--jsonl` | 每帧一行，包含命中帧。`--changes` 下无变化的帧为 `changes: []` |
| `--json` | 一帧返回对象，多帧返回数组。未采到任何帧时标准输出可能为空。持续读取优先用 `--jsonl` |

`--timeout` 限制采样窗口。窗口内写完的帧可稍后处理，超时后产生的帧不能触发命中。慢盘可能让命令稍晚返回。同一维度的冲突坐标不会因机型筛选或数量上限而变为可靠证据。

在线多选如 `hatch,15410` 可以单独复验 `15410`。未登记的 JVM 类名前缀和后缀区分大小写，复验时保留原拼写。精确查找优先用数字 ID。

监控要求命中行本身可用。损坏的行、重复或倒序的采样帧不能触发成功。后续独立、有效的命中仍然成立。一次命中只能证明存在符合条件的机器，无法证明所有机器都已检查。

达到 `--max` 时，符合 `--where` 的机器可能还没被采到。先缩小机型和维度，再酌情提高上限。`--require-match` 下，可靠命中为 0，观察充分但没命中为 1，执行错误为 2，样本不足、没有目标或证据不全为 3。外部停止和被另一会话接管共用 `stopped_or_superseded`。

探针只能读取已加载维度和区块。没有在线记录不能证明存档里没有这台机器。达到上限时，`--changes` 只比较两帧中能可靠对齐的坐标。`--min-delta` 只过滤数值变化，开关状态仍会显示。普通监控在没有样本或未达到指定样本数时被停止，返回 1。

`scope.missing_dims` 是请求了但没有加载的维度，`scope.failed_dims` 是读取失败的维度。只加载一部分时，`probe dump` 保留可见记录并返回 3。请求的维度全部未加载时，`dump` 返回 1，要求命中的监控返回 3。普通监控还应检查每帧的 `scope`。

在线快照保留 `runtime_class` 和 `runtime_full_class`。复验类名片段时使用 JVM 的大小写和前后缀规则。一种运行时类可能对应多个 ID。只采了 `15470` 时，不能确认所有 `MTEPipeData` 的数量。按类名或完整范围重新采集。

v1.4.0 使用 Agent 20 和协议 21。按精确类名采集时，同 ID 的其他类不会占用 `--max` 名额。按类别或 ID 采集后改查运行时类，需要有该类未被漏采的证据。遇到 `target_not_covered`，请直接按所需类名重采。

扩展字段保留 Java 大整数，精确小数用 `{"$decimal":"1.000000000000000001"}` 表示。断言直接写 `extra.q>1`。不要读取内部标记做比较。缺失流体数量、无效数字和库存读取失败会标记 `invalid_fields`。请求范围外的维度不能触发监控。服务中断且未可靠命中时，`--require-match` 返回 3。

## 9. GUI 和配置

```powershell
gtnh-inspect gui --browser
gtnh-inspect config path --json
gtnh-inspect config show --sources --json
gtnh-inspect config set profile 2.8.4
gtnh-inspect config unset profile
```

`gui` 默认使用本机地址 `127.0.0.1` 和随机端口。`--browser` 打开浏览器，配合 `--no-open` 只打印链接。`--host`、`--port` 调整监听地址。启动时给 `--profile` 只影响本次会话。

`config path` 查文件位置。`config show` 看已保存的值，`config list` 是同义写法。`--sources` 同时显示路径来源和可用键。`config set KEY VALUE` 保存，`config unset KEY` 移除。这几条命令都支持 `--json`。

`config unset KEY --json` 的 `removed` 表示本次是否真的删除了值。原本就不存在时返回 `false`，退出码仍为 0。`GTNH_INSPECTOR_CONFIG` 建议使用绝对路径，变量值中的 `~` 按字面目录名处理。

| 设置键 | 可用值 |
|---|---|
| `world`、`saves` | 默认世界和存档目录 |
| `profile` | `2.8.4`、`2.9.0` 或 `auto` |
| `pid`、`java` | 正整数或 `auto`，以及 JDK 的 java 路径 |
| `snapshot_dir`、`csv_dir` | GUI 的快照和 CSV 导出目录 |
| `language`、`theme` | `zh` / `en`，`light` / `dark` |

普通查询先用显式参数，再补配置。扫描摘要和判定报告里的 `option_sources` 用 `cli` 或 `config` 标出参数来源。`GTNH_INSPECTOR_CONFIG` 可指定独立的设置文件。AI 调用建议带 `--no-config` 或明确传入存档、PID 和版本。

新保存的世界和导出目录会转为绝对路径。浏览、切换和扫描不会修改默认世界。配置损坏时会停止写入，可用 `config path` 定位文件，或加 `--no-config` 临时查询。

## 10. AI 读取结果

1. 等进程结束再判断退出码。`0` 代表执行成功，`1` 代表断言未满足或在线查询无结果，`2` 代表参数或执行错误，`3` 代表证据不足。即使已读到 `PASS`，进程非零退出时也不能通过验收。
2. 普通查询可能返回 `PARTIAL` 和退出码 0。做自动验收用 `check`、`diff --max-changes`、`probe watch --require-match` 或离线 `--strict`。
3. `--json` 和 `--jsonl` 的错误、警告写到标准错误，一行一个 JSON 对象。判定失败时仍可能有标准输出，两个流要分别读取。
4. 每次测试使用新路径。参数解析失败时，标准错误给出 `reason: argument_error`、`exit_code: 2`、`report_written: false`。已有报告保留原样。输出路径冲突时也可能没有新报告。
5. 报告的 `report_format` 为 1。读取 `status`、`reason`、`expectations`、`observations`、`scope` 或 `comparison`、`evidence`。执行错误可能只有错误信息。
6. `--safe-integers` 将绝对值大于 `9007199254740991` 的整数转为十进制字符串。`scan`、`diff`、`show`、`dump` 和判定报告用 `integer_paths` 标记转换位置，包括分组结果。路径从当前对象开始，`scan --jsonl` 和 `diff --jsonl` 从每行开始。只还原标记的值，保留原有字符串。保存快照优先用 `--out`。
7. 在线模式下，`probe dump` 的路径从每台机器开始。`probe watch` 和 `--history` 从每帧开始。原始探针日志不受此开关影响。

快照和导入的报告必须是无重复键的 JSON。即使重复键的值相同也会拒绝读取，避免不同解析器得出相反结论。

输出文件放在存档目录外。快照、CSV、报告、历史和日志使用不同路径。不要使用文件符号链接或以点、空格结尾的 Windows 文件名。一次扫描写多份文件时会先暂存，失败时尝试恢复旧文件。快照与报告可能包含坐标、物品和本机路径，分享前请检查内容。
