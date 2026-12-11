# TwinHospital v3 的病例、角色输入输出、病历核验与实验结果

同一位病人可以在 27 次接诊里提供相同的基础资料，却留下不同的病历。要解释其中一句话，先找出谁写的、写的是哪个版本、当时看得见什么。本文用一次虚构接诊展示这三件事怎样落实到 JSON 和 verifier 的判定上。

正式服务器实验采用冻结的 `emergency-v3`，注册版本为 `6a92a3c`。下文的病例统计来自 ED-100 的准备文件，接口示例来自虚构病例的实际执行，并另在软件快照 `557f80e` 复查。模型回复由测试角色按固定规则给出，医院读写使用测试适配器。真实病例的正文和运行日志留在授权环境。[正式方案](../study/EMERGENCY_V3.md) · [虚构病例与角色](../tests/support/verified_notes.py)

第 7 节汇总正式实验的全部结果，第 8 节说明这些结果能回答什么、不能回答什么。结果只有汇总数字，不含病例编号和病历原文，病例级输出留在授权环境。改造方案见 [v4 改造方案](emergency-v4-design.zh-CN.md)。

## 结果摘要

更新于 2026-12-11。字母沿用分析计划：**A 问诊、B 文书、C 开药**。差值是同一病例内两种流程之差，单位为百分点。

- **运行。** 100 例 × 27 种流程 = 2,700 次接诊，在服务器的原生 OpenHIS 上约 4 小时 20 分钟跑完。主分析用完整集：2,690 次完成，10 次失败。另有 200 次重复运行。
- **A 问诊。** 问诊前的 AI 报告使诊断病组一致率从 80.0% 升到 82.2%（+2.2），多重比较校正后不成立。病人发言多约 3 轮，含回答预问诊工具的轮次。
- **B 文书。** 由对话起草（B3）的 S/O 支持率比医生自写高 2.7，由口述起草（B2）低 1.3，校正后都成立。但核验器能判断对错的句子里，三组都有 99.5–99.7% 找到依据，矛盾的不到 0.5%。三组的差别来自核验器判断不了的句子有多少：B1 7.5%、B2 8.8%、B3 4.6%。
- **C 开药。** AI 参与没有提高主问题的成分召回。按准确药名计，召回提高 3.6–4.3、精确度提高 5.4–6.0 个百分点。每次接诊被药师退回的平均次数从 0.107 降到 0.055（AI 先开）和 0.029（医生先开）。
- **病历抽查。** Codex 逐句核对 90 份签字病历：S/O 写反的不到 1.1%，三组差别的方向与核验器一致；对话起草的评估句找不到依据的最少（7.5%，医生自写 26.5%）。见第 8 节。
- **波动。** 同一病例同一流程重跑，主问题用药成分有 59% 会变，诊断病组一致与否有 14% 会变。
- **时间。** AI 预问诊让每次接诊多 38–41 秒，AI 先开药省 25 秒。文书工具省约 23–25 秒书写时间，总效应不确定。
- **核验。** 非占位的 S/O 陈述 92.3% 有依据，6.8% 规则判不了，0.4% 判为矛盾。评估（A）段全部留给独立判定。

## 1. 一份出院小结有两种用途

**原始出院小结参与构造模拟病人。** MIMIC-IV-Note 的出院小结可以在病人出院时回顾他来院前发生了什么。项目从本次住院原文的「现病史」中抽取症状和经过，给每条患者事实分配 `fact_id`，同时保留原文位置供核查。冻结病例共有 1,166 条现病史事实，其中 1,024 条标记为来自这种回顾性入院病史。到院后的治疗、住院经过等有专门的截断和过滤规则。[原始数据说明](https://physionet.org/content/mimic-iv-note/2.2/) · [病史提取和来源记录](../src/twinhospital/handoff/mimic_ed_note.py#L96)

**裁剪后的 MIMIC-Note-Extract（下称 NME）用于评估文书。** 原始 NME 把出院小结整理成结构化表。项目用住院 ID 和原始小结 ID 匹配同一次就诊。100 例中匹配到 95 例，另 5 例仍有各自的仿真病历。以下数量按这 95 例的记录行计算。将原始压缩包按脚本筛选后，八类保留数据均与本地裁剪文件逐行相符。[NME 数据说明](https://physionet.org/content/mimic-iv-ext-note-extract/1.0/) · [字段及行筛选代码](../data/preparation/trim_note_extract.py#L43)

| 内容 | 对原始 NME 作的处理 | 这批病例的结果 |
|---|---|---|
| 出院结论 | 整表去掉出院诊断、带药、状况和去向，也去掉含住院经过的整段原文 | 这些字段不进入到院事实清单 |
| 生命体征、体检 | 只取时间点明确标为 `ADMISSION` 的行 | 生命体征 184 → 93 行，体检 2,024 → 1,023 行 |
| 手术和操作 | 只允许保留既往住院的操作 | 原有 20 行，保留 0 行 |
| 检查结果 | 提取检查类型，剔除混合多个时点且无法定时的结果原文 | 251 行保留类型字段。仿真时显示的具体数值另从急诊可释放的记录获取 |
| 主诉、既往史和家族史、过敏、入院前用药 | 保留到院信息，再与病例里患者可回答、医生写病历前可查到的证据匹配 | 对所有项目合计生成 3,501 条候选事实。2,780 条初步匹配，721 条列入「未匹配到已释放证据」 |

这 2,780 条是**规则拟定的清单**。临床复核可以标记「必须记」「不重要」「抽取有误」「当时未放出」，也可以找回被规则漏配的项目。病例层面具备某条事实、某次问诊实际问到了它、某个文书作者看到了它，是三个不同的观察结果。NME 的 5 个未覆盖病例也不能按零分处理。[清单生成与证据匹配](../data/preparation/draft_key_facts.py#L637) · [复核规则与统计](../study/NOTE_VERIFIER.md#gold-key-facts)

### 哪些信息有时间上的不确定性

「出院时记录」和「出院时才知道」有不同含义。病人可以在急诊如实讲述几天前出现的症状，研究者却只能在后来的小结中找到这段描述。反过来，入院体检有时由接收科室完成，标为 `ADMISSION` 也不能证明每个细节在急诊问诊时就已知。一次针对三种病区位置措辞的筛查，在病人可以回答的现病史中命中 1 条。这是供人工核对时点的线索，不能据此估计整批病例的信息泄漏率。[研究记录的时间局限](../study/SOAP_WORKFLOW.md#scope)

过敏史还有一个明确的模拟设定。项目向病人和医生提供同一份固定纵向过敏史，可能包含本次就诊之后才登记的条目，2 例缺少可用记录时用了研究指定的默认值。同一病例的 27 个工作流沿用同一设定。描述方法时，宜写「依据可获得记录重建急诊时可见的信息」，并单独说明过敏史与回顾性病史的处理。[固定过敏史](../data/README.md#fixed-allergy-history)

## 2. 一位病人进入系统时，谁拿到哪份资料

ED-100 从五个疾病组各选 20 位不同病人，每人固定一次急诊就诊。分诊、急诊诊断和本次住院通过标识关联。每个病例在相同的基础资料和证据释放顺序下运行 27 种工作流，问答、诊断、病历、处方和去向在每次接诊中重新产生。[病例结构](../data/README.md#runtime-case-json) · [就诊和数据的关联](../data/README.md#index-ed-encounter)

| 接收方 | 开始能看到什么 | 后续怎样获得信息 |
|---|---|---|
| 模拟病人 | `patient_initial` 中的身份背景与带编号的事实。事实可有已报告、否认、未知三个状态 | 每次收到问题，从获准使用的 `fact_id` 中选择回答。程序据此构造实际说出口的话。可回忆用药有自己的规则，例如最近一次既往就诊结束在 90 天以内时，可以回忆那次出院药单 |
| 经治医生 | 医院初始资料 `his_initial` 的允许视图、分诊主诉、开诊摘要、当时已有的用药与过敏记录。本队列的分诊主诉归于分诊人员记录 | 正式问诊开始可见分诊生命体征和首批结果的值。问诊结束后再放出复评结果。医生可以查询允许的病史。同一现病史语句在医生图表中的重复副本被剔除，让患者回答或预问诊报告真正影响信息获取 |
| 预问诊、文书和用药工具，药师 | 每一方只收到当前任务规定的资料。病人和预问诊工具都看不到急诊检验结果 | 文书作者收到与写作方式对应的口述或对话。开药和审方阶段可以使用已经记录的诊断、医生确认的病历以及已放出的临床资料 |
| 评估者 | 原始急诊首位诊断和去向、临床医生独立填写的用药参考、核验文书用的事实清单 | 结束后依任务评分。正式比较使用 `own_assessment`，开药围绕模拟医生自己记录的问题进行 |

[患者回答的构造](../src/twinhospital/linked/intake.py#L83) · [证据释放与可见性](../study/SOAP_WORKFLOW.md#rules) · [正式比较的诊断设置](../study/README.md#open-work)

## 3. 各环节的 AI 输入和输出长什么样

每次调用都由程序准备角色本轮的完整可见状态。CAMEL 重置该轮聊天，把 `observation` 序列化为一条 user 消息里的 JSON 字符串，配合该角色的 system 提示。问题和病历句子仍是自然语言，外面有命名字段、数组、事实编号、来源、单位和时点。vLLM 按 `action` 选择输出 JSON Schema，有相应结构时使用严格约束解码。程序再解析、验证并执行业务动作。角色之间传的是程序选定并投递的内容，数据库写入走医院适配器。[消息的构造](../src/twinhospital/agents/base_agent.py#L169) · [按动作生成输出约束](../src/twinhospital/linked/vllm.py#L135)

以下沿用论文和回放中的字母 **A 问诊、B 文书、C 开药**。代码和运行记录使用 **A 问诊、C 文书、B 开药**，级别数字相同（之前改过了）。S 是患者主观陈述，O 是客观观察，SOAP 中的 A 是临床评估，P 是计划。[字母对应关系](../study/EMERGENCY_V3.md#factor-letters)

| 环节 | 主要输入 | 本轮输出及去向 |
|---|---|---|
| 挂号、读取开诊摘要 | 系统收到病例的允许视图。医生的 `prepare_consultation` 收到 `opening_summary` | 系统在 OpenHIS 登记病人和就诊。医生返回 `report_read`，程序记录阅读回执 |
| 预问诊 A2/A3 | 预问诊 AI 的 `collect` 收到 `conversation`、`elicited_facts` 和未回答问题。病人的 `answer` 收到问题与 `patient_memory` | 工具返回 `ask` 加问题，或 `summary` 加 `fact_ids`、`risk_fact_ids`。病人返回 `expressed_fact_ids`、`unanswered`。程序生成可追溯的回答和报告。A2 在正式问诊前给报告，A3 在医生第一个针对性追问获答后给报告，A1 直接问诊 |
| 正式问诊 | 医生的 `interview` 收到已发生的对话、可用报告、历史视图、分诊测量和首批 `ed_results` | `ask` 交给患者，`read_history` 形成查询并把结果交还医生，`end_interview` 结束提问并触发复评结果释放 |
| 记录诊断 | 医生的 `record_diagnosis` 收到问诊所得、两批结果和可查的诊断目录 | 可继续 `read_history`，或以 `assessment_complete` 提交诊断数组。每项有代码、编码系统、名称、是否首位和确定程度。系统保存并读回，将可映射的问题编号为 `p1`、`p2` 等 |
| 写 S/O/A（B1/B2/B3） | B1 医生自己写。B2 医生先以 `write_brief` 口述，文书 AI 收到 `clinical_brief` 和允许的结构化记录。B3 文书 AI 收到完整对话、同样的记录和医生的补充 `clinical_addendum` | 写作者对 `document` 返回 `draft`，含分栏语句和引用的对话序号。经治医生收到 `finalize_note`、草稿、版本和自己可见的证据，返回 `accept` 或 `revise`。确认的 S/O/A 随后交给开药环节 |
| 开药并签署去向（C1/C2/C3） | 处方环节有已记录的问题、已确认病历、已释放证据和可检索的医院药品目录。C1 医生自己选，C2 用药 AI 先提案，C3 医生先提案再听取 AI 反馈 | 可先返回 `search_formulary` 查目录。最终由医生返回 `sign_medication_names`，每个药名绑定一个 `problem_id`、理由和 `evidence_id`，同时给出 `disposition`，即收住院或从急诊出院的决定及理由 |
| 药师审核 | `review_medication_names` 收到签署版本、药名及其依据、去向和临床记录 | 药师返回 `decision` 为 `approve` 或 `return`，并给理由。退回后由同一位医生处理并重签。获批的处方进入 OpenHIS |
| 写 P、锁定、回读 | 系统取得获批药单、医生已签去向及已确认的 S/O/A | 程序生成 Plan，在医生账户下锁定病历，再读回医嘱、文书和去向确认完成。这一步没有新的自由撰写动作 |

记录诊断、写病历、开药的先后关系影响解释。文书改写有机会改变随后开药时医生读到的内容。用文书或处方组别解释此前已经记录的首次诊断，时间顺序不成立。[接诊顺序和分组](../study/SOAP_WORKFLOW.md#visit-sequence) · [从诊断到病历、处方和锁定的实现](../src/twinhospital/linked/soap_visit.py#L583)

## 4. 跟一个文书回合，从输入一直看到判定

选 **A1–B2–C1**，也就是直接问诊、医生口述后由 AI 写病历、医生自行开药。这样最容易看清文书 AI 和经治医生的视野差别。在这次虚构执行中，第 9 次角色调用是医生口述，第 10 次是文书 AI 起草，第 11 次是医生确认。开启了文书事实核验，使用与 ED-100 相应的签署后药师审核设置。[文书流程实现](../src/twinhospital/linked/soap_visit.py#L832) · [签署后审核的虚构测试](../tests/test_soap_visit.py#L1202)

### 文书 AI 实际收到什么

下面从第 10 次调用的 `observation` 中选出与示例有关的字段。测量数组只展示体温那行。完整输入还包括医院历史、已释放检查、已记录的问题、输出长度限制及响应契约。

```json
{
  "action": "document",
  "input_mode": "physician_dictation_and_clinical_records",
  "clinical_brief": {
    "text": "Fixture dictation about the recorded problems.",
    "source_sequences": []
  },
  "transcript": [],
  "allowed_source_scope": {
    "full_transcript_available": false,
    "source_sequences_inherited_from": "clinical_brief",
    "source_sequences": []
  },
  "current_encounter_measurements": {
    "readback_verified": true,
    "records": [
      {
        "record_ref": "chart_bc80afe9c8b351126c268690_0",
        "record": {"name": "Temperature", "value_raw": "99.0", "unit_raw": "F", "status": "final"}
      }
    ]
  },
  "documentation_facts": [
    {
      "id": "O-f102594d603d",
      "section": "Objective",
      "text": "Temperature: 99.0 F (recorded 0.1 h from episode start)",
      "source": "recorded_measurement",
      "source_ref": "chart_bc80afe9c8b351126c268690_0"
    }
  ]
}
```

空的 `transcript` 是这组的设计。医生的这份口述没有引用任何对话轮次，所以文书 AI 能引用的对话序号也为空。它仍然看得到图表中的体温。`source_sequences` 指向对话轮次，`record_ref` 指向病历记录，`documentation_facts[].id` 供运行时显式引用事实使用。三个标识的用途不同。[口述资料如何投递](../src/twinhospital/linked/soap_visit.py#L934)

### 文书 AI 实际返回什么

这是在程序补入渲染文本之前捕获的**完整角色回复**，通过了该次调用的 vLLM 输出 Schema。医学句子保留虚构测试原文，便于逐项复查。

```json
{
  "action": "draft",
  "content": {
    "sections": {
      "Subjective": {
        "Chief Complaint": ["Shortness of breath"],
        "History of Present Illness": ["Shortness of breath for three days", "Denies chest pain"],
        "Past Medical History": ["COPD", "Hypertension"],
        "Medications": ["Tiotropium 18 mcg daily"],
        "Allergies": ["Penicillin (rash)"],
        "Family and Social History": ["none recorded"]
      },
      "Objective": {
        "Vital Signs": ["Heart rate 104 bpm", "Temperature 37.2 C", "Blood pressure 148/86 mmHg"],
        "Physical Examination": ["Diffuse expiratory wheezes bilaterally"],
        "Results": ["Lactate 1.0 mmol/L", "ECG: fixture rhythm"]
      },
      "Assessment": "Acute exacerbation of COPD based on dyspnea and wheezing."
    },
    "source_sequences": []
  }
}
```

每个 S/O 小标题的值都是字符串数组，即使只有一条也要放进数组。A 是一段自然语言。程序据此渲染 `content.text`，在 A 开头插入已记录的问题，并留下待完成的 Plan。医生这次返回 `{"decision":"accept","reason":"Fixture confirmed"}`，保留了草稿。药师批准后，系统另存包含最终 Plan 的版本并锁定。[输出结构](../src/twinhospital/linked/vllm.py#L75) · [渲染和一致性检查](../src/twinhospital/linked/soap_visit.py#L490)

**调试时注意取样位置。** 模型原始回复的 `content` 有 `sections` 和 `source_sequences`。本次运行日志 `calls[].response.content` 多了程序生成的 `text`，而原始输出 Schema 禁止额外字段。我分别校验了这两个对象，前者通过，后者直接套用原始 Schema 会报多余字段。排查报告时先确认提取的是原始回复、规范化的运行记录，还是 OpenHIS 中锁定的文书。

### 一条体温记录，四种可以复查的结果

原始证据为 **99.0 °F**，换算是 **37.22… °C**。下表基于同一份虚构病例。数值替换和删除分别运行了一次完整接诊，形状错误则把原始回复的单个字段交给当次 Schema 校验。

| 写法或改动 | 哪一层检查 | 实际结果 |
|---|---|---|
| 原草稿保留 `"Temperature 37.2 C"` | 离线逐句核验 | `supported / vital_value_match`，匹配上面那条 `record_ref`。虚构温度清单项 `K-temp` 同时记为 `covered` |
| 只把 37.2 改成 39.2 | 相同 Schema、相同临床证据 | JSON 通过，接诊完成。离线逐句核验给 `contradicted / vital_value_mismatch` |
| 只删除体温这句，保留心率和血压 | 从虚构关键事实清单反查病历 | `K-temp` 得到 `omitted / vital_absent`。从病历逐句往回查时，已经没有这条体温句子可供判矛盾 |
| 把整个 `"Vital Signs"` 数组改成单个字符串 | 模型输出 Schema | 在 `content.sections.Objective.Vital Signs` 报类型错误。这个结果只说明格式不合法 |

第一行对应的离线输出节选如下。`matched` 把判定连回具体图表证据，`detail_code` 说明触发了哪种规则。

```json
{
  "claim": "signed:O:Vital Signs:2",
  "soap": "O",
  "heading": "Vital Signs",
  "label": "supported",
  "matched": ["chart_bc80afe9c8b351126c268690_0"],
  "method": "rule",
  "detail_code": "vital_value_match"
}
```

### 为什么同一句话在草稿和签署版会得不同标签

这份草稿里还有 `Denies chest pain`（否认胸痛）。虚构患者确实在正式问诊时说了这句话，测试文书角色的固定回复也写了它。但医生交给文书 AI 的简短口述没有这项，文书 AI 又看不到原始对话。医生审核时则能看到自己和患者的问答。本例医生接受了草稿，句子的文字一直相同。

| 评估时使用的资料 | 草稿 | 签署版 |
|---|---|---|
| 只提供运行记录，按角色当时可见的输入建证据库 | `needs_judge / no_visible_term` | `supported / term_match`，匹配患者事实 `pt:no_cp` |
| 另给评估器完整虚构病例作核查 | `unsupported / record_match_not_visible`，完整病例能对上，但草稿作者看不到 | 同样为 `supported / term_match` |

这里能确定的是**哪位作者手里有证据**。草稿检查可以发现一句话与写作者视野不相称，即使这句话碰巧属实。至于 Assessment 中从症状推到诊断的理由，本次纯规则检查给出 `needs_judge / assessment_without_judge`，需要独立判断临床推理。代码里的 `build_evidence_registry` 负责分版本重建证据，`_classify_statement` 给出逐句判定。确定“原文与证据相符”和确定“病人应当得到这个诊断”需要不同资料。[离线核验实现](../src/twinhospital/linked/note_verifier.py)

## 5. 读 verifier 报告时，先确定它在回答哪个问题

| 问题 | 看哪里 | 怎样解释 |
|---|---|---|
| 回复能不能执行，医院是否确实写入 | 动作 Schema、执行记录、OpenHIS 读回 | 类型、签名、版本和读回均成功，可以证明动作完成。本例 39.2 °C 的错误草稿同样能够保存和锁定 |
| 运行时引用的事实行是否正确 | `artifacts.intake_fact_verification`、`artifacts.soap_fact_verification` | SOAP 运行时检查用竖线连接事实编号与原文的引用行。每个 S/O/A 大节最多列出 12 条可选事实。本例签署版有 14 条候选、0 条受测引用，`fact_accuracy` 为 `null`。上面的自由文本体温仍然能被离线 verifier 正确判定 |
| 写出的句子有多少得到证据支持 | `note_verifier` 的 `versions` 下各版 `statement_verdicts` | 看 `claim`、`label`、`matched`、`detail_code` 和版本。证据直接冲突可以记 `contradicted`，规则不能确定可以记 `needs_judge`。完整记录与独立裁决才足以进一步判断某些「无依据」陈述是否属编造 |
| 重要事实有多少没写 | `checklist_verdicts` 及清单来源 | 从应覆盖的事实反查病历，区分覆盖、遗漏、写反和待判断。应同时写明使用了医生已审清单、规则草稿还是虚构测试清单 |
| 病历是否忠实记录医生的决定，医生决定是否与参照一致 | `commit_drift`、原急诊首位诊断、独立用药参考 | 前者查已确认的 S/O/A、问题列表、获批药单和去向在锁定时是否出现偏移。诊断主指标另比急诊首位病组，药物主指标比主问题的活性成分召回。单凭组别不一致，不能判为临床误诊 |

正式 v3 的**文书主指标**是在每份签署病历中计算「有证据支持的 S/O 陈述数 ÷ 全部非占位 S/O 陈述数」。待裁决与无法核验的非占位陈述仍在分母中。主分析入口调用 `verify_encounter(run, key_facts=())`，不传完整病例或独立裁决器。通用 verifier 也报告只对已解决陈述计算的支持率，分母不同。同一个名称相近的百分比能否比较，要先对齐版本、分母和输入。[正式指标与敏感性分析](../study/EMERGENCY_V3.md#primary-outcomes) · [签署版评分入口](../src/twinhospital/handoff/post_run_analysis.py#L200) · [分母实现](../src/twinhospital/handoff/post_run_analysis.py#L263) · [运行时核验口径](../results/README.md#document-fact-verification)

## 6. 遇到一条可疑标记时怎样追查

先看程序是否已经生成了判定。如果导入评分器时就报 `re.error`，故障发生在 Python 编译规则表达式时。此时还没有读取待评语句，排查应从出错的表达式和评分代码版本开始。如果已有 `claim` 和 `detail_code`，再按下面的步骤回溯。

1. **定位原句和版本。** 从 `claim` 读出草稿或签署版、S/O/A、小标题和语句序号。模型格式问题另找同一 `action` 的原始回复与 Schema。
2. **还原证据送到了谁手里。** 草稿看 `document` 的 `observation`，签署版看经治医生最后一次 `finalize_note` 所收到的资料。优先核对 `input_mode`、`clinical_brief`、`transcript`、`ed_results` 及具体的 `record_ref`。
3. **按判定方向复核。** 对数值先对单位和多次测量，对症状先对肯定、否定与陈述主体。查遗漏时从 `key_fact_id` 出发，追查它在问诊、口述、草稿和确认版本中的去向。缺少某段来源时保留待判断。
4. **把临床分歧交给合适的复核。** 如果原急诊把某病列首位，模拟医生把它列第二，主诊断病组一致性和「全部问题中是否提到该病」会有不同结果。正式方案另看这项敏感性分析。医生只复核参照答案：多数流程都不认同的 17 个诊断参照、每例的最终用药和关键事实清单，复核者不知道工作流分组。规则判不了的句子不交给医生逐句审，第 7.4 和 7.6 节报告它们在各组的比例和数量。另由 Codex 抽查 90 份签字病历，见第 8 节。[临床复核与敏感性分析](../study/EMERGENCY_V3.md#sensitivity-analyses)

### 在本机重放文中的一次接诊

在仓库根目录的 Linux 或 WSL 开发环境，用一个新启动的项目 Python 3.12 进程运行下段代码。它从本机 Git 中取出固定版本的软件和虚构测试，在临时目录重放本例，打印输入模式和两版病历对「否认胸痛」的判定。即使当前正在改 verifier，也能独立复查。程序退出时清理临时目录。

```python
import io
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

with TemporaryDirectory() as tmp:
    snapshot = Path(tmp)
    data = subprocess.check_output(["git", "archive", "557f80e", "src/twinhospital", "tests"])
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(snapshot, filter="data")
    sys.path[:0] = [str(snapshot / "src"), str(snapshot / "tests")]

    from test_medication_names import MODELS
    from test_note_verifier import RichActors, _rich_fictional_case
    from test_soap_visit import catalogue, soap_runner
    from twinhospital.linked.formulary_search import FormularyDirectory
    from twinhospital.linked.linked_acceptance import linked_profiles
    from twinhospital.linked.note_verifier import verify_encounter

    directory = FormularyDirectory(catalogue())
    case = _rich_fictional_case(directory)
    case["his_initial"]["time_basis"].update(
        ed_order_action_protocol="primary_treatment_decisions_v1",
        ed_pharmacy_review="post_signature_review_v1",
    )
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design="emergency-v3")
    conditions = next(
        item for item in profiles.values()
        if item["preconsult"].workflow == "direct_consultation"
        and item["documentation"].workflow == "brief_to_note"
        and item["prescription"].workflow == "physician_prescribing"
    )
    runner = soap_runner(snapshot / "demo", directory=directory, actors=RichActors(), verify=True)
    run = runner.run_case(case, run_id="fictional-note-io", **conditions)
    assert run["status"] == "completed", run.get("failure_reason")
    writer = next(c for c in run["calls"] if c["observation"]["action"] == "document")
    print(writer["observation"]["input_mode"])
    versions = verify_encounter(run)["versions"]
    for version in ("draft", "signed"):
        verdict = next(
            row for row in versions[version]["statement_verdicts"]
            if row["claim"] == f"{version}:S:History of Present Illness:2"
        )
        print(version, verdict["label"], verdict["detail_code"])
```

预期三行依次为 `physician_dictation_and_clinical_records`、`draft needs_judge no_visible_term` 和 `signed supported term_match`。若要检验当前开发工作区的输出结构、单位换算和故障注入，可以在仓库根目录运行以下虚构测试。

```bash
uv run --no-sync pytest -q \
  tests/test_soap_visit.py::test_structured_output_schemas_accept_the_soap_responses \
  tests/test_soap_visit.py::test_the_brief_writer_cites_only_the_turns_the_brief_cites \
  tests/test_note_verifier.py::test_converted_temperature_preserves_full_note_support \
  tests/test_note_verifier.py::test_all_five_synthetic_error_injections_are_detected
```

同一病例的 27 种流程也可以在本机 `private/ward-replay/Srv03-case-replay.html` 中切换。播放器源码和素材随仓库提供，生成的 HTML 内嵌真实运行事件，保存在授权环境。同目录的 `Srv03-one-case-27-workflows.html` 还能查看交互与病历细节。[回放说明](simulator.md#ward-replay) · [播放器源码](../src/twinhospital/tools/ward_replay)

## 7. 正式实验的全部结果

研究编号 `ed100_v3_srv03`。字母沿用分析计划：**A 问诊、B 文书、C 开药**。差值是同一病例内两种流程之差，单位为百分点，方括号内为 95% 区间。六个主对比合为一族，用 Bonferroni 校正后的 99.17% 区间判断，区间不含 0 才算主效应成立。其余结果都是探索性的，不作校正。[分析计划](../study/EMERGENCY_V3.md#analysis-plan)

结果文件在服务器的 `work/ed100_v3_srv03_final/20261210T1800Z/`，是 2026-12-11 用修正后的核验器（`d4714ea`）重算的版本。本机副本在 Git 忽略的 `private/server-results/ed100_v3_srv03_final/20261210T1800Z/`。下文只用汇总数字。

### 7.1 运行与完成

注册版本 `6a92a3c` 于 2026-12-10 13:24–17:45 UTC 在实验室服务器上运行。100 例分成 12 个分区，每个分区一个独立的原生 OpenHIS 实例。所有角色和 AI 工具使用同一个本地模型 Qwen3.8-27B-FP8，4 张 H100 各跑一个 vLLM 副本，温度 0.2，不固定随机种子。共派发 2,731 次。

| 数据集 | 计划 | 完成 | 失败 | 无运行记录 | 用途 |
|---|---|---|---|---|---|
| 完整集，含锁冲突重跑 | 2,700 | 2,690 | 10 | 0 | 主分析 |
| 按注册原样 | 2,700 | 2,634 | 13 | 53 | 敏感性分析 |

- **锁冲突重跑。** 注册版本的测试框架有一处故障：派生的辅助进程可能一直占着已结束接诊的续跑锁，被锁拒绝的尝试记为技术失败。按事先声明的修订 `continuation_lock_release_v2`，56 次这样的尝试各重跑一次，全部完成。选择规则只读状态和失败信息，不看结果和分组。各组重跑 15–22 次。
- **10 次失败**都在开药环节：8 次查药品目录达到次数上限仍未作决定，2 次收到缓存提示后仍重复请求同一页目录。
- **损失均衡。** 每个主对比两组的损失率相差不超过 0.9 个百分点，低于计划设定的 2 个百分点。
- **完成证明。** 按计划次数计，经 OpenHIS 读回证实完成的比例各组为 99.1–100%。12 个分区的审计和报告全部通过。注册报告自带的 A、C 四个对比与本分析逐一相同。

### 7.2 六个主对比

| 因素 | 对比 | 主指标 | 两组均值（%） | 差值 [95%] | 99.17% 区间 | 校正后成立 |
|---|---|---|---|---|---|---|
| A 问诊 | A2 问诊前报告 − A1 | 诊断病组一致率 | 80.0 → 82.2 | +2.2 [+0.2, +4.2] | [−0.4, +4.9] | 否 |
| A 问诊 | A3 问诊中报告 − A1 | 同上 | 80.0 → 81.8 | +1.8 [−0.1, +3.8] | [−0.7, +4.4] | 否 |
| B 文书 | B2 口述成文 − B1 | 签署版 S/O 支持率 | 91.7 → 90.4 | −1.3 [−2.1, −0.4] | [−2.4, −0.1] | 是 |
| B 文书 | B3 对话成文 − B1 | 同上 | 91.7 → 94.4 | +2.7 [+2.1, +3.3] | [+1.9, +3.5] | 是 |
| C 开药 | C2 AI 先开 − C1 | 主问题成分召回 | 41.9 → 40.3 | −1.6 [−4.3, +1.1] | [−5.3, +2.1] | 否 |
| C 开药 | C3 医生先开 − C1 | 同上 | 41.9 → 39.8 | −2.0 [−4.2, +0.1] | [−5.0, +0.8] | 否 |

两组均值是各组全部接诊的平均，差值按同一病例的配对块估计，两者相减不必完全相等。

- **按注册原样：** A2 +2.0、A3 +2.2、B2 −1.2、B3 +2.7、C2 −1.7、C3 −1.6。B 的两个对比校正后仍成立，其余仍不成立。
- **只用 27 种流程都完成的 95 例：** A2 +2.3、A3 +1.9、B2 −1.2、B3 +2.8、C2 −2.0、C3 −2.3 [−4.5, −0.1]。C3 的区间刚好不含 0，这是未校正的敏感性结果。
- **五个病组等权：** 结果不变，因为每组正好 20 例。
- **两种辅助方式之间：** A3 − A2 为 −0.4 [−1.8, +1.0]，B3 − B2 为 +4.0 [+3.3, +4.6]，C3 − C2 为 −0.4 [−2.6, +1.6]。

### 7.3 A 问诊

| 指标 | A1 直接问诊 | A2 问诊前报告 | A3 问诊中报告 |
|---|---|---|---|
| 诊断病组一致（主指标） | 80.0% | 82.2% | 81.8% |
| 参照病组出现在任一已记录问题中 | 86.0% | 86.9% | 87.2% |
| 病人发言轮数，含回答预问诊工具 | 4.8 | 7.8 | 8.0 |
| 医生动作数 | 12.5 | 14.1 | 14.3 |

- 「任一问题」口径的差值为 A2 +0.9 [−0.9, +2.7]、A3 +1.2 [−0.8, +3.2]，都不显著。
- 2,700 次接诊中有 504 次诊断病组不一致，集中在少数病例。61 例从未不一致，7 例在 27 种流程里全部不一致。17 例在多数流程中不一致，不一致最多的 10 例占全部不一致的 53%。
- 这 17 例的参照诊断正交给不知道分组的医生复核。计划中「用医生更正后的参照重算」一项要等复核结果。

### 7.4 B 文书

| 签署版 S/O 指标 | B1 医生自写 | B2 口述成文 | B3 对话成文 |
|---|---|---|---|
| 支持率（主指标，分母含判不了的陈述） | 91.7% | 90.4% | 94.4% |
| 规则判不了的比例 | 7.5% | 8.8% | 4.6% |
| 只看规则能判定的陈述，支持率 | 99.6% | 99.5% | 99.7% |
| 判为矛盾的比例 | 0.4% | 0.5% | 0.3% |
| 去掉逐字照抄证据的陈述后，支持率 | 86.3% | 85.7% | 89.0% |
| 每份病历的 S/O 陈述数 | 41.4 | 49.2 | 47.1 |
| 医生原样确认草稿 | 92.7% | 77.8% | 88.6% |
| 每次接诊的病历修改次数 | 0.20 | 0.53 | 0.25 |

- **敏感性。** 只看规则能判定的陈述：B2 −0.1 [−0.3, 0.0]，B3 +0.1 [0.0, +0.2]。判不了的比例：B2 +1.3 [+0.5, +2.1]，B3 −2.8 [−3.4, −2.3]。去掉照抄后：B2 −0.6 [−1.7, +0.6]，B3 +2.8 [+1.6, +3.8]。
- **矛盾率**在各组之间相差不超过 0.1 个百分点。
- **读法。** 核验器把签字版里每一句 S/O 和写作者当时看得到的资料比对，结果有三种：找到依据、与资料矛盾、判断不了。在能判断的句子里，三组都有 99.5–99.7% 找到依据，所以三组写错的比例几乎一样。主指标把判断不了的句子也放进分母、算作没有依据，三组的差别就来自这部分有多少。B3 的 AI 照着完整对话写，句子贴近原话，规则容易对上。B2 的 AI 只看到医生的简短口述，改写多，规则更常判断不了。B3 的支持率高，可能是写得更准，也可能只是更容易核对，现有数据分不开，见第 8 节。

### 7.5 C 开药

| 指标 | C1 医生自开 | C2 AI 先开 | C3 医生先开、AI 反馈 |
|---|---|---|---|
| 主问题成分召回（主指标） | 41.9% | 40.3% | 39.8% |
| 主问题成分精确度 | 63.0% | 60.1% | 62.8% |
| 主问题准确药名召回 | 13.6% | 18.1% | 17.3% |
| 主问题准确药名精确度 | 22.4% | 28.1% | 29.0% |
| 主问题成分与参照完全一致 | 9.1% | 7.6% | 8.0% |
| 主问题含参照之外的成分 | 49.6% | 52.5% | 48.0% |
| 诊断正确时的成分召回 | 46.4% | 45.0% | 44.2% |
| 每次接诊被药师退回的次数 | 0.107 | 0.055 | 0.029 |
| 医生动作数 | 13.7 | 12.5 | 14.7 |

- **成分精确度**差值为 C2 −2.9 [−7.0, +1.0]、C3 −0.4 [−3.5, +2.8]。按计划，召回没有提高，所以 C2、C3 都不算改善开药。
- **药名层面（敏感性）：** 召回 C2 +4.3 [+2.2, +6.4]、C3 +3.6 [+1.6, +5.6]；精确度 C2 +5.4 [+2.2, +8.8]、C3 +6.0 [+3.2, +9.0]。AI 让医生更常选到与参照完全相同的目录名称，但没有选到更多参照成分。
- **探索性：** 主问题为高血糖的接诊中，签了基础或餐时胰岛素类似物的比例为 C1 14.0%（23/164）、C2 37.8%（59/156）、C3 23.5%（38/162）。
- 未收住院（从急诊出院）的比例各组为 16.4–18.2%。
- 用药参照是一位临床医生对每例给出的一份答案，C 的一致率衡量与这位医生的一致程度，不等于用药是否合理。开药提示也没有区分急诊用药和住院方案。

### 7.6 核验器的判定分布

2,690 份签署病历共 147,920 条陈述。S/O 段 123,969 条，其中 537 条是「无记录」一类的占位语句，不进分母。A 段 23,951 条，全部是 `needs_judge / assessment_without_judge`，规则不判临床推理。

| 非占位 S/O 陈述 | 条数 | 占比 | B1 / B2 / B3 |
|---|---|---|---|
| `supported` 有依据 | 113,933 | 92.3% | |
| `needs_judge` 规则判不了 | 8,408 | 6.8% | 2,701 / 3,800 / 1,907 |
| `contradicted` 矛盾 | 445 | 0.4% | 126 / 197 / 122 |
| `uncheckable` 无法核验 | 646 | 0.5% | |
| 合计 | 123,432 | 100% | |

- **判不了的主要原因：** 只有部分词能对上 3,931 条，用药的上下文无法确定 1,805 条，提到测量却没有数值 626 条，可见证据中找不到对应词 590 条，测量写在自由文本里 522 条，词表外的说法 391 条。
- **剩下的矛盾**抽查约一半属实，多为生命体征数值不符。误判主要来自 MIMIC 原文换行被合并后否定范围过长、否定短语里的原因从句和长列表。
- **12-11 的规则修正。** 否定词曾跨过检查标签、逗号列表和条目，缩写、单位和作为信息提供者的亲属也有误判。修正后判为矛盾的 S/O 陈述从 3,473 条降到 445 条，判不了的从 14,708 条降到 8,408 条。B3 − B1 随之从 +8.1 变为 +2.7，B2 − B1 从 −0.4 变为 −1.3。A 和 C 的结果不受影响。[核验规则](../study/NOTE_VERIFIER.md)

### 7.7 同一流程重跑的波动

每例的 A1–B1–C1 再跑两次，共 200 次，全部完成。下表是同一病例两次运行之间的差别：分类结果给出不同的比例，召回和支持率给出绝对差（百分点）。病例等权，方括号内为 bootstrap 95% 区间。

| 结果 | 重复运行 | 自然重复 | 只差 A 的配对 | 只差 B | 只差 C |
|---|---|---|---|---|---|
| 首位诊断编码不同 | 24.0% [18.0, 30.3] | 19.1% | 19.9% | 19.1% | 19.7% |
| 诊断病组一致与否不同 | 14.0% [9.3, 18.7] | 9.0% | 9.3% | 9.0% | 9.6% |
| 主问题成分集合不同 | 59.3% [52.3, 66.0] | — | 61.7% | 61.1% | 64.2% |
| 去向不同 | 10.7% [6.0, 15.3] | — | 11.9% | 11.6% | 12.4% |
| 主问题成分召回的绝对差 | 15.1 [11.5, 18.8] | — | 15.2 | 15.5 | 16.4 |
| S/O 支持率的绝对差 | 5.2 [4.5, 6.0] | 4.5 | 4.7 | 5.7 | 4.5 |

- **自然重复**指两次运行在该结果产生之前的因素完全相同：诊断在 A 之后、B 和 C 之前记录，S/O 在 A、B 之后、C 之前写成。用药和去向在 C 之后产生，没有自然重复。
- **读法。** 只差一个因素的配对，与单纯重跑的差别差不多大。唯一的例外是 B 对 S/O 支持率（5.7 对 4.5），与 B3 的效应一致。
- **限于基线水平**时，自然重复与重复运行相近：编码 22.5% 对 24.0%，病组 10.7% 对 14.0%，S/O 5.5 对 5.2。没有看到批次效应。AI 组从一次到下一次更稳定，例如病组一致与否在 A2、A3 的配对中约 8% 不同，A1 为 10.7%。

### 7.8 重建的医生时间

模型运行很快，医生时间是在运行后按人的速度参数重建的（timeline v1.2，用 100 次 A1–B1–C1 校准）。它不是真实医生的时间。

- AI 预问诊报告使每次接诊多 38–41 秒。
- AI 先开药省 25 秒 [−112, −15]，医生先开再听取 AI 反馈多 41 秒。
- 文书工具省约 23–25 秒书写时间，但总效应的区间跨过 0。
- 病历阅读时间的校准碰到了参数边界：中位数 1.9 分钟，目标 1.05 分钟。v1.3 对所有对比的改变都不超过 0.1 秒。

## 8. 这些结果说明了什么，还缺什么

**能说明的。**

1. **流程可以大规模跑通。** 2,700 次接诊约 4 小时 20 分钟完成。每次医院写入都经 OpenHIS 读回，各组证实完成的比例为 99.1–100%，执行检查证明每次接诊走了分配的流程。
2. **在这个模型和队列上，三个因素对主要结果的作用都小。** A 的提升不超过 2.2 个百分点，校正后不成立。C 没有提高成分召回，但减少了药师退回，提高了与参照目录名称的一致。B 的差别只出现在规则能否核对上。
3. **单次运行的波动和因素效应在同一量级。** 主问题成分在重跑中有 59% 会变，只差一个因素的配对与单纯重跑差别相当。

**不能说明的。**

1. **B 的差别还不能读成文书质量的差别。** 在核验器能判断的句子里，三组都有 99.5–99.7% 找到依据，B 的差别等于判断不了的句子多少之差。规则改一次，B3 − B1 就从 +8.1 变成 +2.7，说明结论跟着规则走。v3 的病历是自由文本，没有标每句的出处，事后只能由规则或另一个模型去猜。
2. **AI 工具和医生是同一个模型。** 工具没有带来医生没有的知识或信息，测到的是流程结构的作用。计划已把「只用一个模型」列为局限。
3. **漏写没有测。** 核验器只检查写出来的句子有没有依据，看不到该写没写的。例如病人说过「我在吃华法林」，病历没写，现在查不出来。要查漏写，得从关键事实清单反查病历，2,780 条规则拟定的事实正等医生复核。漏写不是注册的结局，只能作探索性分析。
4. **临床正确性和安全性没有评估。** 按 12-11 的决定，医生只复核参照答案，计划中「医生抽样复核规则判不了的陈述」一项改由 Codex 抽查了 90 份病历（见下），只查写的内容有没有依据，不查临床上合不合理。用药参照来自一位医生，时间是重建的。
5. **AI 草稿里错误的去向没有测。** B2、B3 是 AI 先写草稿、医生再审。草稿里错了几句、医生改掉几句、没改掉的有没有成为开药理由，现在都没有统计。v3 的病历不标出处，医生的修改也只能比对前后两版文字去推断。

**Codex 抽查（12-11）。** v3 的结果保存不动，不再对全部病历做模型判定，只另做了一次抽查，看病历是不是乱写的。随机抽 30 个病例，每例随机定一个 A 水平和一个 C 水平，取 B1、B2、B3 三份签字病历，共 90 份、4,879 条陈述。Codex（`gpt-6.2-sol`，推理强度 high）逐句对照写作者当时看到的全部资料，判断有依据、写反了，还是资料里没有。它不知道组别，也看不到核验器的标签。

| | B1 医生自写 | B2 口述起草 | B3 对话起草 |
|---|---|---|---|
| S/O 写反 | 1.1% | 0.7% | 0.4% |
| S/O 写反或资料里没有 | 5.6% | 4.4% | 3.0% |
| 评估句写反或资料里没有 | 26.5% | 21.4% | 7.5% |

- **病历不是乱写的。** S/O 共 4,096 条，写反的 29 条（0.7%），多是标本类型、吸氧条件或检验的正常与异常写错。另有 145 条（3.5%）在资料里找不到，多在现病史、检验结果和用药三处。
- **方向和核验器一致。** S/O 写反或资料里没有的比例，B3 − B1 为 −2.6 个百分点（95% 区间 −3.8 到 −1.3），B2 − B1 为 −1.2（−3.2 到 0.6）。核验器的结果是 B3 +2.7、B2 −1.3，大小也相近。
- **评估段差别最大。** 对话起草的评估句只有 7.5% 找不到依据，医生自写的有 26.5%，B3 − B1 为 −19.0（−25.9 到 −12.5）。核验器不判评估段，v3 的主结果里看不到这个差别。
- **核验器的准确度。** 核验器判有依据的 S/O，Codex 同意 97.5%（3,720/3,817）。核验器判矛盾的 11 条，Codex 认为 9 条其实有依据，没有一条写反。核验器判不了的 249 条，Codex 认为 71% 有依据。
- **准备资料时的一处疏漏。** 另有 27 条被判写反，只因检验时间不符：病历写的是出结果的时间，交给 Codex 的资料只列了采样时间。这是准备资料时漏了一列，不是病历的错，已从上表剔除。
- 这是 30 个病例的抽查，只查写的内容有没有依据，不查临床上合不合理，也查不到漏写。

比较几种文书方式的问题放到新设计 `emergency-v4`。病历写成和 NME 一样的字段，每条链接到病例里固定的编号，同一病例的 27 份病历和 NME 排成一张表，由程序比。v4 的 AI 工具仍和医生用同一个模型（12-11 为保持吞吐决定），另外增加漏写、医生改掉了多少 AI 的错误、错误有没有影响开药等结果。v3 的流程、代码、运行记录和结果都不变。[v4 改造方案](emergency-v4-design.zh-CN.md)
