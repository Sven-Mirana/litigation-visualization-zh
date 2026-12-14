---
name: litigation-visualization
description: 诉讼可视化：①执行案件全流程——律师给案件目录即开工，模型读材料写事实表、代码逐字核对、律师集中核定后冻结，按法官版、客户版、律师作战板出可编辑 PPTX、零脚本 HTML、SVG（可选 PDF/PNG）；②把已出件的同案冻结 07（直租）转成原生可编辑 PPTX 审阅稿，按需离线 HTML；③重放固定三事件 Control/A/B 合成时间轴演示。真实案件、实名材料可直接处理，不要求授权或脱敏；图上每个字只来自冻结事实，页页标“审阅稿”。
license: GPL-3.0-only
metadata:
  version: 2026.12.14-rc.6
  author: 李时瑀律师
---

# 诉讼可视化 litigation-visualization

## 怎么调用（先看这里）

本包是GitHub 完整版：**没有自带运行时（无 rt/），也没有离线安装包**，命令本身不联网、不下载、不安装。

`<技能目录>` 是本 SKILL.md 所在目录，按实际路径写全，含空格加引号。下文 `<入口>` 指：

`<python3.12> -X utf8 "<技能目录>/host/litviz_host.py"`

- `<python3.12>`：一个**已装好依赖**的 CPython 3.12（macOS/Linux 如 `python3.12` 或某 venv 的 `bin/python`；Windows 如 `py -3.12` 或 venv 的 `Scripts\python.exe`；PowerShell 里引号开头的路径前加 `&`）。
- 先跑 `<入口> doctor`：退出 0 即主功能可用；它逐项列出可用能力、缺的包、浏览器位置。`setup` 只是 doctor 的别名。
- **缺包时**：在工作区和技能目录**之外**建私有 venv，`<venv 的 python> -m pip install -r "<技能目录>/requirements.txt"`（10 个主依赖）；需要直租 07 的 `--format html` 时再装 `requirements-html.txt`（3 个，另需本机 Chrome/Edge/Chromium）。不要装进系统 Python，不要把依赖放进技能目录。之后都用这个 venv 的 python 跑入口。
- 缺可选 HTML 依赖或浏览器不影响 PPTX 和执行案件；PDF/PNG 需本机浏览器。

主入口为 `host/litviz_host.py`。领域引擎是 `package/`、`references/contracts/` 下的 r3 生产面（逐字节保留，入口每次核对钉值）。

**任务分流**
- 执行案件（最常用）→ 下文“执行案件”（`execution`），不需要先跑直租。
- 已出件的普通直租案 → “直租冻结 07”。
- 只想看 Control/A/B 或三页 draw.io 合成样例 → “固定合成时间轴演示”。

退出码：0 成功；2 用法；3 HOLD（门或核对不通过，已有文件不变）；4 依赖或插件完整性问题。非 0 时原样转述输出，按提示修改。

## 执行案件（`execution` 子命令）

全部经 `<入口> execution <子命令> …`。三受众的 PPTX、HTML、SVG 只需主依赖。

**用户指定案件目录即开工**：不要求授权、脱敏副本，也不必先跑演示或让律师逐份交材料。工作区建在案件目录旁（例：案件在 `D:\案卷\某执行案`，工作区用 `D:\案卷\某执行案-可视化`），**原件不动**，不改案件目录里任何文件。扫描件、照片、PDF 在本机读出文字，整理成 UTF-8 文字稿（按 `<!-- page: N -->` 分页，错字照录）放工作区旁的整理稿目录，再 `add-source … --text <文字稿>`。全部登记、写完事实表、check 清零后，**一次**生成核定单集中呈律师，不零碎打断。

**先读** `references/execution/00-总览.md`（分工、步骤、工作区布局、硬规矩），再按步骤读对应参考。

**路由（用户怎么说 → 做什么）**

| 用户说法 | 做什么 |
|---|---|
| “演示一下”“看看效果” | `execution demo <新目录>`：内置合成案走完全流程（两版、十二种图、差异、客户交付包） |
| “把这个执行案做成图”“材料在某某目录” | 在案件目录旁另建工作区，拟对外案名 → `execution init` → 逐个 `execution add-source`（kind、题名、案号、法院、日期、是否法院调取由你从材料判断；PDF、图片用 `--text` 登记文字稿）→ 读 `文字稿/` 写事实表 → `execution check` 清零 → `execution review` 出核定单，只集中列出确需律师判断的（详见 00 第三节） |
| “我核过了”“第几类都确认”“其余按建议” | 只对律师明确确认的记录跑 `execution confirm`（“都确认”才用 `--all`；退回几条用 `--all --except <编号>`；`--note` 记律师原话）。只认本草稿最新一张核定单上、出单后没改过的记录；改过、新加、退回或收回退回的，先重跑 `execution review` 再呈律师。都核定后 `execution freeze --label v1 --as-of <事实截至日>` |
| “这条不对”“退回” | `execution confirm <工作区> --reject <编号> --note "<律师原话>"`，按意见原位改写（编号不变），重跑 `review`，律师认可后 `confirm --ids`。律师同意删：`confirm --drop <编号> --note …`；原样保留：`confirm --unreject <编号> --note …` 再照常核定 |
| “出图”“给法官/客户看的图” | 写 `selection.json`、`intents/`、`geometry/` → `execution check` → `execution build [--pdf --png --chrome <路径>]` → `execution verify`。作战板要全量：未核实线索、团队记录、缺口待办、保密记录都要上图（或经律师同意写进 excluded） |
| “把客户版/法官版打包”“发给客户” | `execution package <工作区> --audience client 或 judge --to <空目录>`；作战板只限内部 |
| “有新进展”“补了材料” | `revise` → `add-source` → 改事实表 → `check` → `review` → `confirm` → `freeze` 新版本号 → 改选图 → `build` → `diff --from v1 --to v1.1` |
| “现在到哪一步了” | `execution status <工作区>` |

步骤参考：建工作区、总览见 00；登记 01；写事实表 02、03、11；核对 10；核定、冻结、续版 09；选图排版 04–08；出图交付 07。

**硬规矩（代码强制，违反即 HOLD）**
- 图上每个字只来自冻结事实表或固定用语；意图和几何里只写记录编号和引用，写汉字整份拒收。
- 名称、案号、日期、金额、文书题名须逐字见于引文；引文须逐字出现在文字稿那一页。
- 来源只能经 `add-source` 登记（记原件与文字稿 sha256）；登记后被改、手写来源、从 sources 删掉，check/freeze/build 都 HOLD（不用的把 in_scope 改 false）。kind、是否法院调取登记后不能改。
- 冻结前，带标记、推断、退回过的记录都要经律师核定，只能由 `execution confirm` 记账；手填无效；核定后再改自动失效；退回后无实质改写不能再核定。核定账证明不了律师看过：每张核定单都要呈律师，只按律师答复 confirm。
- 冻结件不可原地改，先 `revise` 再冻结新版本号；打过交付包的版本不能同号重出图。
- 对外版放不进 A4 就拆图或改文字表，不缩字。法院调取材料和第三人隐私在对外版只出固定说明或不出，不作图标题；第三人名称不得出现在保密区外，package 前会再扫一遍。
- 律师作战板要全量：内部记录每条都要上图或在 excluded 写明理由。

**须自律的**：底稿没有的不画，写成缺口 G；只有先后不写因果；推断写 inference 并列前提；律师陈述、推断、内部策略不进法官版；`--as-of` 是事实截至日；不得代律师核定或决定外发；工作区和作战板不得外发。

**隐私**：真实案件、实名材料直接处理，插件不设授权、脱敏前置要求；用户要求脱敏才照办。材料会经你所用宿主的模型服务处理；命令本身不联网、不上传。

## 直租冻结 07（已出件的普通直租案）

- **输入**：同一案件、已由普通直租插件跑完 `produce` 的工作区和出件目录；唯一语义输入是与出件绑定的那份 07。
- **输出**：默认原生可编辑 PPTX（形状、文字、表格可改，不是整页图）；`--format html` 显式请求才另出单文件离线 HTML。两者同时请求时同一事务提交，一个失败都不提交。
- **不做**：不出 DOCX/PDF/PNG 交付件；不新增事实、金额或法律结论；不推断年份；不把待核、推算、单方陈述写成确定事实。
- **状态**：恒为 `REVIEW_DRAFT`，每页“审阅稿”；上游 PASS/REVIEW_ONLY 与 L1 HOLD-NOT-FOR-FILING 照原样显示。不是终审、鉴真、客户放行或法院提交。
- **原文与脱敏**：默认 `--data-class identified`；用户明确要求才用 `deidentified`，且只处理派生件。

流程（每条命令报自己的退出码）：
1. `<入口> doctor`（要 HTML 时确认 doctor 显示 `run --format html` 可用）。
2. `<入口> vis-kit <上游直租工作区> <上游出件目录> <新可视化工作区> --case-id <案件编号> [--client-label …] [--matter-label …] [--materials-as-of …]`。桥核对 07 与出件、lease-check、来源登记字节一致，上游门为 PASS/REVIEW_ONLY 且 produce COMPLETE，07 九节与固定表头合 R8，且上游文件出件后未改；不符退 3 并逐项诊断。
3. `<入口> run <可视化工作区> <新输出目录> [--format pptx --format html]`。
4. `<入口> vis-check <可视化工作区> <输出目录> --receipt <新 JSON>`。

当前局限：无关系边模型；一行只取第一个完整日期；无年份或只到月的进“未定日期”，不推断。

可视化就绪的 07（在直租插件里起草时遵守）：九个二级标题原样保留，第九节后不再有二级标题；每节第一张表固定表头——第一节 `| 主体 | 角色 | 要点 | 来源 |`，第四节 `| 项目 | 金额（元） | 口径 |`，第六节 `| 要件 | 事实 | 证据 | 缺口 | 状态 |`，第八节 `| 阶段 | 动作 | 出口 |`，第九节 `| 编号 | 类别 | 内容 | 解除条件 |`；其余各节一行一事；写完整日期，年份不详照原文；登记字面在 01 和 07 中各自出现；引注写 `` `文件.txt#Lnnn` ``；A01 每位主体四栏约 40 字内，超版面 run 列出溢出页并退 3。

## 固定合成时间轴演示（旧 r3 方式）

只比较 Control/A/B 或看三页 draw.io 样例时用；只允许包内固定三事件 IR（`package/fixtures/timeline-demo/delivery-ir.json`），不接受真实案件，真实案件走上面两条。读 `package/references/timeline-demo.md`。

用**单独的**私有 venv（不要与主依赖混装）：`<venv 的 python> -m pip install -r "<技能目录>/package/requirements-timeline-demo.txt"`，再
`<该 venv 的 python> -B "<技能目录>/package/tools/run_timeline_demo.py" --out <新目录>`。

演示只证明固定样例的批准字节重放，不证明通用 A/B 或复杂案件；不得虚构生产 `--format drawio`，不得用演示引擎替换生产 `client_delivery/`。

## 兼容以前的 07 工作区

已有冻结 07、TEXT PASS、A01 至 A09 锚集与交付配置时，可按 [客户交付契约](references/client-delivery-contract-v1.md) 直接用原入口 `package/tools/run_client_delivery.py`。真实案件原样材料可用 `identified`，无需事先授权或预脱敏。普通执行案件直接按上文执行路线处理。只有明确要求旧版冻结四图时，才按 [渲染契约](references/renderer-donor-contract.md) 使用原 Mac 入口 `package/tools/run_vis.py`。

## 许可

GPL-3.0-only，见 [LICENSE](LICENSE)、`LICENSES/` 与 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)。案件事实、个人信息、客户材料等第三方内容不因此获得再许可；上述边界不是对 GPL 权利的额外限制。所有产物保持 `REVIEW_DRAFT`，交付客户或提交法院前由使用者自行核对。
