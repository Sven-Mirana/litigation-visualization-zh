# 合成样例（examples/）

这是一套完整、能出图的样例，用来照着学写法。

- 全部虚构：甲机械公司、乙某、丙商贸公司、示例区人民法院、（2099）示例0101执0001号、示例牌SL-200型履带挖掘机（出厂编号SL200-0000001）。日期都在 2099—2100 年。
- 不对应任何真实案件。学写法，不要照抄数值、名称、号码。
- 已用 lv4 0.3.0 实测：build（三受众、双跑）退出 0，verify 完整复核退出 0。12 张图，12 种图型全覆盖，5 份几何全部被采用（没有走兜底）。

标注说明：
- **代码强制（lv4）**：引擎载入或出图时拦住。
- **代码强制（插件 check）**：插件的 check、freeze 另加的补充核对（阶段键；15 位以上长数字，管显示文字、asserted_by、gap_reason 和来源的 title、case_no、court；推断带待确认；只到月或年的日期带 date_approx；只引分析表的依据写“团队分析表”；只引法院调取来源的依据写“法院调取、律师留档”；第三人名称不出保密区：privacy_restricted 主体的名称、隐私记录写明的原名，都不得出现在保密区以外的记录、来源题名、案号、法院和对外案名里；打 privacy_minimized 的都写原名，名称只写名字本身），材料登记（来源只能 add-source 登记，原件、文字稿、kind、法院调取标记登记后不得在 facts.json 里改），以及核定账（只认最新核定单上的内容；退回的记录要删须律师同意）。
- **须自律**：代码不拦，靠模型守。

---

## 1. 文件一览

| 文件 | 是什么 | 真实工作区里谁写 |
|---|---|---|
| `facts.json` | 图用事实表 `lv4.fact-table/v0.2`，已冻结为 v1。19 份来源、94 条记录 | 模型写草稿；冻结由代码 |
| `sources/D001.txt`…`D019.txt` | 来源文字稿，带 `<!-- page: N -->` 页码标记 | add-source 生成 |
| `selection.json` | 选图清单，法官版、客户版各 4 张，作战板 6 张 | 模型 |
| `intents/<view_id>.json` | 7 张规则型图的排版意图 | 模型 |
| `geometry/<view_id>.json` | 5 张自由型图的几何 | 模型 |

排版约定：`facts.json` 一条记录占一行，几何一个节点或一条连线占一行。按编号查最快：

```
grep '"id": "E025"' facts.json
```

## 2. 和真实工作区的五点区别

1. 本目录不是工作区（没有 `WORKSPACE.json`），不能直接跑 execution 子命令。
2. 来源路径：本例 `path` 和 `text_path` 都写 `sources/D0xx.txt`，原件就是文字稿本身，sha256 照算。真实工作区写 `材料/D001-<原文件名>` 和 `文字稿/D001.txt`，由 add-source 登记。
3. `confirmed_by_root`：本例带标记的记录都是 true，演示“律师核定以后”的样子。真实工作区只能由 `execution confirm` 写，并记进 `核定记录.json`。模型手写 true，check 报“confirmed_by_root 不能手填，须律师确认后由 execution confirm 写入”。**代码强制（插件 check）**
4. 冻结：本例先写成草稿（`version.label=draft-1`、`frozen=false`），再用引擎冻成 v1。`freeze_sha256` 和 `based_on`（“draft-1（未登记摘要）”）都是代码写的，模型不手填。**代码强制（lv4）** 真实工作区用 `execution freeze`。本目录没放 `版本登记.json` 和 `facts.v1.json`。
5. 排版：本例冻结后把 facts.json 重排成一条记录一行（`freeze_sha256` 按内容算，不受排版影响）。真实工作区里冻结后的 `facts.json` 必须与 `facts.v<N>.json` 逐字节相同，一个空格都不能动。**代码强制（lv4）**

## 3. 案情（一段话）

甲机械公司起诉丙商贸公司，判决付货款 123,456.00 元。执行中冻结存款、扣划 50,000.00 元，又查封了丙商贸公司的一台挖掘机，之后终本。甲机械公司申请追加股东乙某为被执行人，获准。恢复执行后，法院现场查看，发现挖掘机已不在停车场。法院以拒执线索移送公安，乙某被判拒不执行判决、裁定罪，缓刑。

## 4. 写法索引：v0.2 新写法

| 写法 | 看哪条 | 要点 | 谁管 |
|---|---|---|---|
| 标的物 A | A001 | `name`、`asset_type`（工程机械）、`model`（SL-200）、`identifiers`（["SL200-0000001"]）。型号和识别码必须逐字在 quote 里 | 代码强制（lv4） |
| “涉及标的物”关系 | R009（C002→A001）、R010（C004→A001）、R011（C005→A001） | `verb` 必须在 `vocab.relation_verbs` 里；v0.2 词表已含“涉及标的物” | 代码强制（lv4） |
| 日期区间 | E025 | `{"value": null, "precision": "unknown", "not_before": "2099-12-01", "not_after": "2100-01-15"}`。两个界限日期都在 quote 里（D018 的“2099年12月1日仍停放在场内”和“时间：2100年1月15日”）。图上写“2099年12月1日至2100年1月15日”，画括号段，不画先后箭头 | 代码强制（lv4） |
| 法院调取的来源 | D019（`court_obtained: true`） | 来源打了标，引用它的记录都算保密。文字稿第一行印着法院的调取说明和执行案号，所以 case_no、court 找得到 | 代码强制（lv4） |
| 案号带“之一”“之二”的来源 | D003、D004 | 题名、case_no 都照文首写“（2099）示例0101执0001号之一”“之二”；核对按本案号对上 C002，不另建案件 | 代码强制（lv4） |
| 法院调取的记录 | P011、F004、V005 | `verification_basis` 写“法院调取、律师留档”，flags 含 `court_obtained`。对外版只显示“法院依法调取的相关材料”；桑基、瀑布直接拒画；作战板折叠，加保密角标 | 代码强制（lv4） |
| 第三人隐私 | P011（自然人第三人）、R006（私密关系） | flags 含 `privacy_restricted`。不得进法官版、客户版；作战板折叠，标“保密：仅限本案”。P011 的 label 只写姓名“己某”，关系另建 R；R006 的 detail.from 指向隐私主体 P007，代码据此认出它保护的是谁 | 代码强制（lv4；姓名写法、认得出保护谁：插件 check） |
| 隐私代称 | P007 | `label` 写“第三人”，原文是姓名。flags 含 `privacy_minimized`，`confirmed_by_root=true`，`confirm_note` 里写真名 `原名“丁某”`（要在本条引文里）和机读确认键 `label@sha256=…` | 原名：代码强制（插件 check）；确认键：代码强制（lv4） |
| 引文离不开第三人姓名的记录 | M007、F002 | 引文是流水原文“2099-11-05 转出 48,000.00 对方户名：丁某”，截不掉名字，所以这两条也打 `privacy_minimized`，confirm_note 写 `原名“丁某”`（打这个标记的不论哪类记录都要写），经核定。作战板把它们的出处原文和 confirm_note 收进“保密：仅限本案”折叠框 | 代码强制（插件 check；折叠是 lv4） |
| 截掉第三人姓名的引文 | M006、Q003 | D009 讯问笔录原句后半截写着转给丁某多少钱；这两条只要“转出八万元”，引文截到“我在2099年11月把丙商贸公司转给我的80,000.00元” | 名字留在引文里就报错：代码强制（插件 check） |
| 简称 | P003 | `label` 写逐字全称“丙商贸公司”（全称照样逐字核）；`short_label` 写“丙公司”，带 `short_form`。简称要按顺序取自全称的字，`confirm_note` 里用中文双引号写出简称：`“丙公司”为图上简称`；本例另附确认键 `short_label@sha256=…` | 代码强制（lv4） |
| 阶段键 | E001—E026（E025 不挂）、S001—S007 | 见第 7 节 | 代码强制（插件 check） |

确认键怎么来：用 `lv4.model.name_confirmation_key(记录, 来源表, "label")` 计算（简称用 `"short_label"`）。它把记录编号、字段、名称、引文、页码和来源 sha256 绑在一起。名称、引文或文字稿改了一个字，键就对不上，要重新核定。真实工作区由 `execution confirm` 补键。

## 5. 写法索引：其余常用写法

| 写法 | 看哪条 | 要点 | 谁管 |
|---|---|---|---|
| 律师陈述 | E020、R006 | `record_type=source_statement`，`verification_basis=律师本人陈述`，flags 含 `lawyer_statement`，`fact_status=unknown`，写 `gap_reason`，`sources=[]`，`asserted_by` 写“庚律师（本人陈述）”，写 `confirm_note` | 代码强制（lv4） |
| 律师陈述不进法官版 | judge-01 排除 E020，理由“受众不宜” | 代码不拦 | 须自律 |
| 推断 | R008、Q005、M010 | `record_type=inference`，`context_refs` 列前提 | 代码强制（lv4） |
| 推断要待确认 | 同上 | flags 含 `needs_confirmation`，并写 `confirm_note` | 代码强制（插件 check） |
| 推断不进法官版 | judge-02 排除 Q005，理由“受众不宜” | 代码不拦 | 须自律 |
| 只有先后，不写因果 | Q005 | “转出在送达之后”只能写成推断，等送达回证 | 须自律 |
| 日期约略 | T001、T004（截止日按期限推算）、T002（只到月） | flags 含 `date_approx`，`confirm_note` 写怎么推的 | 只到月或年必须带：代码强制（插件 check） |
| 团队算的金额 | M002、M005 | `derived_value` + `context_refs`；依据是团队分析表，图上画“推断” | 代码强制（lv4） |
| 可复算的金额 | M011 | `verification_basis=推算`，`fact_status=confirmed`，输入 M001、M003 都是文书原文金额，`components` 精确对账。图上按“文书支持”画，另加“计算所得（可复算）” | 代码强制（lv4） |
| 被取代的记录 | M010 | `lifecycle=superseded`，不删；不得进 `record_ids`，只能列进 `excluded`（client-02） | 代码强制（lv4） |
| 有争议 | E021 对 E022 | E021：`fact_status=disputed`，`conflict_refs=["E022"]`；E022 也挂回 E021 | disputed 必须有 conflict_refs：代码强制（lv4） |
| 当事人主张 | E022 | 甲机械公司自己的对账函：`source_statement` + `confirmed` + 有来源，图上标“当事人主张（有文书）” | 代码强制（lv4） |
| 未知 | T003 | 截止日不详：`fact_status=unknown`，写 `gap_reason` | 代码强制（lv4） |
| 缺口 | G001 | `detail.missing`、`detail.next_step`、`gap_reason`，`context_refs=["K002"]` 挂到要件 | 代码强制（lv4） |
| OCR 更正 | E012；来源 D007 | 文字稿是“栽定”，图上写“裁定”。`confirm_note` 逐处写机读对 `“栽定”→“裁定”`，quote 照抄错字；D007 `ocr: true`，`note` 里也写同一对，用来核来源元数据 | 代码强制（lv4） |
| 跨案引用 | Q004 | 用刑事判决（C005）的认定作要件证据，flags 含 `cross_case` | 冻结须核定：代码强制（lv4） |
| 文书节点 | D101 | 文书要作为图上节点时才建，编号从 D101 起，避开来源 D001… | 须自律 |
| 法条 | L001 | `kind=legal_rule` 与 `record_type=legal_rule` 同时出现，依据“法条原文” | 代码强制（lv4） |

注意：
- D017“法条摘录（合成样例）”只演示格式。真实案件的 L 记录只引用随包已核法条原文。**须自律**
- 编号不必连续（本例没有 E011、M009）。同一案件编号只增不改。

## 6. 七种状态各看哪条

| 图上状态 | 看哪条 | 线型 |
|---|---|---|
| 文书支持 | E003、R009 | 实线 |
| 当事人主张（有文书） | E022 | 一划两点 |
| 律师陈述，未见文书 | E020、R006 | 虚线 |
| 未知 | T003 | 密点 |
| 有争议 | E021 | 点划 |
| 推断 | R008、M002、M005、Q005 | 长划 |
| 缺口 | G001 | 疏点，空心 |
| 文书支持＋计算所得（可复算） | M011 | 实线，另加标注 |

状态由代码按记录字段推出。几何和意图里不许写状态、颜色、线型。**代码强制（lv4）**

## 7. 阶段键（stage_key）

1. 事件的 `stage_key` 写 stages.json 的正式键。本例用到：filing、service-declaration、seizure、distribution、closing、add-party-1、add-party-3、post-termination、interview、refusal-referral、refusal-public-1、-3、-4、-5、-7、-8。**代码强制（插件 check）**
2. 正式主线没有的阶段，用 `x-` 开头的补充键。本例 E001、E002（起诉、判决，执行依据形成）用 `x-litigation`，confirm_note 写了理由；核定单“供参考：用了补充阶段键”一节会把理由印给律师看。
3. 主体、案件、标的物、关系不挂阶段。E025（挖掘机被开走）不是任何机关的动作，也不挂。
4. S 记录（S001—S007）只为画流程图、状态图建。`detail.stage_key`、`name` 照抄 stages.json；`order` 见下一条。
5. 流程图的连线只能从 order 小的指向大的。**代码强制（lv4）** stages.json 的 `order` 各线各自从 1 起（主线和三条横切线共用 1—15，追加支线、拒执各线另从 1 起）。本例 S001—S007 都在主线和横切线上，照抄不撞号（board-03：1→2→5→7→13→14）；跨线（如主线加追加支线）混画时，不照抄，按本案先后重新编号，同一张图里不重号（见 11 第七节）。**须自律**
6. 状态图不看 order。状态迁移的事件，其 `stage_key` 必须等于目标 S 的 `detail.stage_key`（E012 的 refusal-referral 对 S007）。**代码强制（lv4）**

本例 S 的名称照抄编写时 stages.json 的阶段名。随包 stages.json 若改了阶段名，照新名改 label；键名不变就不影响核对。

## 8. 选图清单（selection.json）

选图按蒋勇选图法：先定受众和任务，再找理解障碍和核心要素，最后选最小够用的图；能用一句话或一张表说清的，放进 `text_only`。方法来源：蒋勇主编《诉讼可视化》（2017）。

| view_id | 图型 | 规则/自由 | 演示什么 |
|---|---|---|---|
| judge-01 | timeline | 规则 | 按案号分四轨；E025 区间括号段；E021 有争议、E022 当事人主张；排除 E020 律师陈述、E001 起诉 |
| judge-02 | trace_matrix | 规则 | 法条→要件→命题→证据；V005 显示“法院依法调取的相关材料”；G001 缺口；排除 Q005 推断 |
| judge-03 | sequence | 规则 | 法院、公安、检察院、乙某之间的往来 |
| judge-04 | swimlane | 自由 | 对外版几何，1:1 放进 A4 竖向 |
| client-01 | gantt | 规则 | 冻结、查封期限（推算）、E025 区间、取保（截止未知）、缓刑（只到月） |
| client-02 | waterfall | 规则 | M011 作小计（可复算）；M010 被取代，列进 excluded |
| client-03 | sankey | 规则 | 八万元流向；P007 用代称“第三人”；排除 F004、P011 |
| client-04 | orgchart | 规则 | `mode=asset`，挖掘机居中，牵出三个案号 |
| board-01 | relation | 自由 | 律师陈述 R006、推断 R008、法院调取 F004、隐私 P011 都在作战板 |
| board-02 | venn | 自由 | 当事人横跨三个案件 |
| board-03 | flowchart | 自由 | 主线六个阶段，另有一条跳线 S003→S005 |
| board-04 | state | 自由 | 四次迁移按日期首尾相接 |
| board-05 | timeline | 规则（缺省意图） | 作战板要全量：律师陈述、未核实的约谈 E020 和文书节点画在一起（法官版排除了它） |
| board-06 | trace_matrix | 规则（缺省意图） | 作战板要全量：未核实的推断 Q005 与要件、证据对照（法官版排除了它） |

几条规矩：
1. 三个受众都必须有，`view_id` 不重复，`record_ids` 里的记录必须存在、现行、每条都画得出来。**代码强制（lv4）**
2. 同一记录不得既选又排除；排除理由只能取六个值之一。**代码强制（lv4）**
3. 对外版标题一律用 `TITLE:` 固定标题（本例 14 张全用）。拿记录作标题时，只收本图里“文书支持”的记录，律师陈述、推断、计算所得都不行；法院调取材料、第三人隐私记录也不行，任何受众（含作战板）都拦，因为图标题不折叠。**代码强制（lv4）**
4. 法院调取材料和第三人隐私即使漏排除，对外版也会被拒画；照样要在 `excluded` 里写明（client-03）。**代码强制（lv4）**，写明理由：**须自律**
5. `who`、`task`、`one_sentence_task`、`barrier`、`why_not_text` 不上图，只给律师看；写具体，不写空话。**须自律**
6. 缺口放不放进法官版，由律师定。本例放进 judge-02，是借矩阵说明要申请调取的材料。法官版不印 `gap_reason`，但缺口的 label 和 `next_step` 照印，这两项不要写内部策略。**须自律**

## 9. 排版意图（intents/）

意图和几何里只许写：记录编号、字段引用（如 `E012.label`、`M005.detail.value|money`、`src:D012.doc_date`）、`chrome:键`、`TITLE:键`、数字、英文标识符。出现一个汉字，整份拒收。**代码强制（lv4）**

| 文件 | 关键写法 | 为什么 |
|---|---|---|
| judge-01 | `tracks: by_case`，`track_order`，`phases: none`，`card_width: 120`，`width: 712` | 712 宽才能 1:1 放进 A4 竖向 |
| judge-02 | `propositions` 定行序，`width: 1040` | 矩阵宽度只收 720—2400，放不进竖向 716，只能横向；≥960 走紧凑排法，横向高度不超 697 |
| judge-03 | `participants` 定列序，`width: 712` | 同上，竖向 |
| client-01 | `rows` 定行序（含 E025），`as_of: "src:D012.doc_date"`，`label_width: 240` | “2099年12月1日至2100年1月15日”在 12px 下约 220px；左栏缺省 220（可用 204px）放不下，改 240（可用 224px） |
| client-02 | `end: "M005"` | M011 的分项 [M001+, M003+] 正是 M005 分项的前缀，所以画成小计柱 |
| client-03 | `columns: [["P003"], ["P002"], ["P007", "P008"]]` | 每条流向只跨一列 |
| client-04 | `mode: asset`，`edge_text: minimal`，`tiers` | 文书支持的“涉及标的物”连线不写字，由图例说明 |

两条经验（本例实测）：
- 瀑布图每根柱的间距按最宽的金额定，六位数带两位小数时约 144px，本例六根柱 912px，照常排就放得进 A4 横向。宽过 A4 横向的对外版瀑布图，代码会自动收窄柱距（柱间至少 12px，类目名最多折 5 行，不缩字）；六位数金额大约放得下 8 根，类目名很长时更少（见 05 第 3.4 节）。
- 规则型意图不合格，整批不出，不兜底。**代码强制（lv4）**

## 10. 几何（geometry/）

| 文件 | 图型 | 画布 | 要点 |
|---|---|---|---|
| judge-04 | swimlane | 708×781 | 三道竖泳道各 220px；节点整个落在执行主体的泳道里；只画日期先后 |
| board-01 | relation | 880×500 | 连线 ref 写 R 或 F，两端正是记录的 from、to；“配偶”是对称关系，不画箭头 |
| board-02 | venn | 940×760 | 三个案件作集合；成员只落在所属集合里，不压圆周，不画连线 |
| board-03 | flowchart | 340×656 | 起止伪节点 start、end 没有 ref 和文字；阶段连线 order 递增 |
| board-04 | state | 1230×364 | 迁移连线 ref 写事件，文字写“日期 动作”（两个引用＋`joiner: sep.space`） |

几何规矩：
1. 坐标单位 px，原点左上。几何里不许写状态、颜色、线型、箭头、字号、文字。**代码强制（lv4）**
2. id 写“前缀＋记录编号”：`n-P002`、`e-F004`、`t-E003-E007`、`o-S001-S002`、`p-start`、`lane-P004`、`set-C002`。不许夹带英文说法。**代码强制（lv4）**
3. 连线首点在起点框边上、末点在终点框边上（容差 4px）；不穿过别的节点；两条线不叠在一起。**代码强制（lv4）**
4. 连线文字框离自己的线不超过 20px（建议留 6—8px），比离别的线都近，不放进节点框。**代码强制（lv4）**
5. 文字框要量够：本例 13px 字，“2099年9月30日 终结本次执行”约 198px 宽，一行放不下，所以 board-04 给了两行高的框。放不下就整份几何被拒、改走兜底。**代码强制（lv4）**
6. 对外版的自由型图必须自己给几何，并放进 A4。兜底排版不管 A4。代码会在画布外加标题带和图例带（judge-04：708×781 → 708×925）。A4 可印区：竖向约 716×1026，横向约 1045×697。放不下就拆图，不缩字。**代码强制（lv4）**，自己给几何：**须自律**

## 11. 实测命令与结果

把本目录复制到临时目录 `<样例>` 后运行（`<样例>` 同时是 `--case-root`）：

```
PYTHONPATH=<03-引擎> python -m lv4 build --facts <样例>/facts.json --selection <样例>/selection.json \
  --intents-dir <样例>/intents --geometry-dir <样例>/geometry --case-root <样例> \
  --style-map judge=court,client=business,board=editorial --gap-mode auto --double-run --out <产物目录>
PYTHONPATH=<03-引擎> python -m lv4 verify --out <产物目录> --facts <样例>/facts.json \
  --selection <样例>/selection.json --intents-dir <样例>/intents --geometry-dir <样例>/geometry --case-root <样例>
```

结果：build 退出 0，12 张图、18 个产物，错误 0、提醒 0，对外版 8 张都是 A4 1:1，双跑 19 个文件逐字节一致；verify 退出 0。法官版、客户版的 HTML、SVG、PPTX 里查不到“己某”“丁某”和 150,000。manifest 里版本登记记为 `missing`：本目录没有 `版本登记.json`，这是预期的；真实工作区的 `execution build` 要求登记一致。

真实工作区不直接调引擎，用 `execution check`、`execution build`、`execution verify`（子命令和参数见 00-总览）。

## 12. 改这套样例时

1. 改了 `sources/*.txt`：重算 sha256。P007 的确认键随之失效，要重新核定；P003 的键也要重算。
2. 改了任何记录：`freeze_sha256` 对不上，冻结表不能原地改。先回草稿（`frozen=false`、去掉 `freeze_sha256`、换未登记的版本号），再冻结新版本号。**代码强制（lv4）**
3. 新增记录也要过插件的补充核对：阶段键、15 位以上长数字、推断待确认、只到月或年带 `date_approx`、分析表依据、法院调取依据、第三人名称不出保密区；新增来源要过材料登记。**代码强制（插件 check）**
4. 这套样例随插件钉了摘要（`host/execution/EXEC-PINS.json`）。宿主里的模型不改它：改了，插件启动核对时以退出码 4 停止。插件维护者改完要重新生成摘要，再跑一次 `execution demo <新目录>`，应退出 0。
5. 不要把真实案件的名称、号码、金额、日期写进来。**须自律**
