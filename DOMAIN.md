# 瓷器窑烧缺陷词表

北窑工坊的质量值班员收到托盘上的俗称及烧成记录，要找到相应的缺陷分类和复核动作。同一个俗称跨升温、保温或冷却时可能指不同现象，早晚班也会把两条温区口径拼接。词表编辑需要定位冲突落在哪段温区和气氛下，现场人员可查询修订前后发生的变化。

`stage-kiln-fault-sheet` 接收限定气氛、阶段、半开温区及出处的改写规则。`resolve-kiln-fault` 可按词、温标、阶段和气氛读取候选。`check-firing-clause-overlaps` 从已发布索引切分温区并检测同段内不同分类或复核动作。`preview-firing-contexts` 展示给定温度在不同气氛和阶段的候选，不改变线上状态。

## 掉签样片与调阅单

未填气氛的查询不会被一种气氛的命中掩盖另一种气氛的“查无动作”：每个具体气氛都算一张等可能窑票，`interpretations` 逐项给出判读、票数和份额，`ticket_count` 是总票数。阶段同样缺省时按阶段×气氛枚举。华氏与摄氏按精确比例换算，因此同温读数给出相同判读与份额。

`open-identification-sheet`（`record-kiln-rewrite` 带 `tickets` 时等价）开一张调阅单：提交 1–8 张候选窑票（温度、阶段、具体气氛）、最多 6 项检查、等待与磨片两项限额，可选一份留样。返回 `initial_interpretations` 与 `interpretations`（按剩余票），每项含 `outcome`、`kind`（`action`/`no_action`/`multiple`）、`count`、`share`、`tickets`。所有剩余票判读一致时 `status=decided` 并给出 `verdict`。

仍不一致时，`plan` 是一棵自适应检查树：节点给出下一项检查、该检查的分支标记与子节点，`promised` 是这张单承诺的最坏等待分钟与最坏磨片数。`achievable` 列出尚未被支配的其它查法代价。默认少等待优先，可用 `prefer: pieces` 改为少磨片优先。没有查法能在两项限额内区分所有读数时 `status=insufficient`：`reason.code` 为 `indistinguishable`（检查本身无法分开）或 `limits_exceeded`（存在查法但超出限额）。`record-sample-check` 按树逐项记录标记；必须按单上指定的下一项检查进行，重复提交同一检查不会重复计时或磨片。

留样由 `stage-retained-sample` 登记片数，`read-retained-sample` 回读各单占用。开单时按查法最坏磨片数预留，已经开查的单在任何分支都有片可领；读数排除窑票后，不再需要的预留当次放回。`issue-sample-pieces` 按 `draw` 令牌幂等领片；`read-identification-sheet` 与 `read-reading-trace` 的 `sheet.sample` 区分 `ground_pieces`（已磨）、`reserved_for_sheet`（留给本单）与 `available_for_others`（别单可领）。换班后按单号继续，全部状态存于 SQLite。


新库运行 `python3 -m service demo`。词表把保温段的 `white pepper` 同时报为两种缺陷，位置为 1020 至 1100 ℃。修订限缩后，预览与正式报告均不再有重叠，原调阅单可重新核对。`fixtures/north-kiln-reference.json` 可按原编号重导。

## 边界与退化

- 摄氏与华氏输入按精确比例换算。
- 生效温区包含下界，排除上界。
- 倒置与空温区在导入阶段隔离。
- 无阶段时可返回不同阶段候选，等值温度不自动合并解释。
- 未填气氛时按具体气氛逐张计票，包括查无动作的票。
- 多加一种检查不会减少已有查法的最坏等待或磨片。
- 通用气氛规则会与对应的指定气氛规则比较。
- 相同缺陷配了相互竞争的复核动作时仍报告冲突。
- 规范化保留多词边界，防止使用子字符串命中。
- 预览只依据可接纳的来源修订，过期修订不清除已有问题。
