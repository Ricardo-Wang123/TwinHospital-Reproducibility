# TwinHospital v4 改造方案

## 0. 一页结论

**原则：不破坏现在的流程。** v4 是现有流程上的一个新选项，运行时用 `--scenario-design emergency-v4` 选择，不选就是现在的 v3。接诊顺序、27 种流程、各角色的分工和可见资料、医院读写都不变，服务器的跑法也不变。

**v4 要解决什么。** 现在的瓶颈是自由文字的病历没法可靠地检查。v3 只能靠 4,000 多行规则去猜每句话的出处，猜不出的有 8,408 句；改一次规则，B3 − B1 就从 +8.1 变成 +2.7。虚拟医院产出的病历，不应该靠事后让规则或模型去猜对错。v4 用写法换可检查性：

- 病历按真实电子病历的分法写：本来就是数据的写成和 NME 对得上的字段，叙述部分仍写成句子；
- 每条、每句都链接到前面产生的内容，最终落到病例里固定的编号上；
- 同一病例的 27 份病历和 NME 排成一张表，由程序比。

需要模型判断的只剩少量改写过的短句，医生再抽查模型。

**为什么改。**

1. **自由文字只能靠猜。** v3 的病历没有标每句的出处，核验器事后去猜，猜的规则一改，结论就跟着变。
2. **AI 工具和医生是同一个模型。** 工具带不来医生没有的东西。v4 为了吞吐暂不换模型（第 4 节），这一点作为局限报告。
3. **能核对的句子，三组几乎全对。** 核验器能判断的句子里，三组都有 99.5–99.7% 找到依据，写对写错分不出组。B 组之间的差别其实是「判断不了的句子」多少不同。
4. **没测错误的后果。** 现在只查写出来的句子有没有依据，下面三件事都没测：
   - **漏写。** 病人说过「我在吃华法林」，病历没写。核验器只看写出来的句子，看不到漏掉的。
   - **医生有没有改掉 AI 的错。** B2、B3 是 AI 先写草稿、医生再审。草稿里错了几句、医生改掉几句，没有统计。
   - **错误有没有影响开药。** 没改掉的错句留在签字版里，开药时医生会读这份病历。它有没有成为开药的理由，也没有统计。

**改什么。** 都在现有步骤里改，不加步骤。

| 改动 | 内容 |
|---|---|
| 一、按真实电子病历的分法写 | 电子病历里本来就是数据的写成字段：用药写药名、剂量、途径、频次；过敏写过敏原和反应；生命体征和检查结果写名称、数值、单位；既往史、家族史、社会史各有固定栏目。叙述部分仍写成句子：主诉、现病史、体检所见和评估。体检按系统标正常或异常，所见写一句话 |
| 二、每条、每句链接到出处 | 每条病历、每句叙述、每句口述、每个处方药名都写上依据的编号，最多 4 个。所有链接最终落到病例里固定的编号：病人事实编号、病历记录编号。同一病例 27 次接诊用的是同一套编号 |
| 三、27 份病历和 NME 排成一张表，由程序比 | 漏写、字段写错、没有出处、各份之间不一致，都由程序算。改写过的短句交给 Codex 判断，医生抽查 Codex |
| 四、AI 工具暂不换模型 | 工具和医生、病人、药师都用 Qwen3.8-27B，和 v3 相同。换模型要多占一张卡，吞吐会下降 |
| 五、测漏写和错误的后果 | 三个主指标：关键事实到达医生率（A）、关键事实无误保留率（B）、主问题成分召回（C）。另报漏写和写错、医生改掉了多少、错误有没有进处方、与过敏冲突的处方，以及信息丢在哪一步 |

## 1. v3 和 v4 的区别

| 环节 | v3 | v4 |
|---|---|---|
| 挂号、开诊摘要 | 系统登记病人，医生读开诊摘要 | 相同 |
| 预问诊 A2/A3 | AI 工具问病人，给医生一份报告，每条记着病人事实编号 | 相同 |
| 正式问诊 | 医生问病人、查病史 | 相同 |
| 记录诊断 | 医生从诊断目录选诊断 | 相同 |
| 医生口述 B2、补充 B3 | 一段文字，附对应的对话序号 | 逐句口述，每句链接出处 |
| 写 S/O/A | 每个小标题下一串句子，A 是一段文字。整份草稿附一组对话序号 | 离散事实按字段写，叙述逐句写，每条、每句都链接出处。数值只填名称、数值、单位，由程序写成句子。A 每个诊断写几句推理，每句带依据 |
| 医生确认 | 接受，或整段重写 | 每条旁边显示出处原文。接受，或逐条保留、修改、删除、补充 |
| 开药、签署去向 | 每个药名绑定一个诊断，附一条依据 | 每个药名绑定一个诊断，链接到病历条目或原始资料 |
| 药师审核 | 批准或退回，理由是一段文字 | 批准或退回。退回时逐个药名写明问题类型和依据 |
| 写 P、锁定、读回 | 程序写 P，锁定后从医院系统读回 | 相同。P 的每一行带诊断编号和链接 |
| 病历检查 | 运行后，核验器按规则猜每句的出处 | 每例 27 份病历和 NME 排成一张表，程序比；改写过的短句交给 Codex |

前四步不变，所以 v4 的问诊结果可以和 v3 对照。从口述开始写法变了，确认后的病历又是开药的依据，开药的结果也可能和 v3 不同。所以 v4 要完整跑一遍，结果和 v3 分开报告。

## 2. 改动一、二：按电子病历的分法写病历，每条每句带出处

### 2.1 NME 有哪些字段

NME 是别人用大模型把出院小结整理成的表。我们只留下描述到院时情况的部分，100 例中 95 例能匹配上。

| NME 的表 | 每行有哪些内容 | 95 例共几行 |
|---|---|---|
| 主诉 | 一个短语 | 144 |
| 既往史和家族史 | 病名；是病人还是哪位亲属；类别（疾病、手术、烟酒等、功能状态）；现在还是过去 | 1,336 |
| 过敏 | 过敏原和它的标准名 | 192 |
| 入院前用药 | 药名、规格、剂量和单位、途径、频次、是否按需 | 968 |
| 入院生命体征 | 体温、心率、血压、呼吸、血氧、吸氧方式和流量 | 93，每例一行 |
| 入院体检 | 11 个系统各一行：正常、异常或没查，异常时写所见 | 1,023 |
| 做过哪些检查 | 只有类型，如胸片、血培养，没有结果 | 251 |

NME 没有现病史、化验数值和医生的判断。出院诊断、出院带药和住院经过已经删掉，因为那是急诊时还不知道的结局。

### 2.2 v4 病历每个小标题写什么

| 小标题 | 每条写什么 | 和 NME 的哪张表对应 |
|---|---|---|
| 主诉 | 一句话 | 主诉 |
| 现病史 | 逐句写，每句标有、否认还是不知道；读起来连成一段 | 没有，和病人事实比 |
| 既往史 | 病名；疾病、手术还是功能状态；现在还是过去 | 既往史（病人） |
| 家族史 | 哪位亲属；病名 | 既往史（家属） |
| 社会史 | 烟、酒、药物或其他；现在、过去还是从不；一句话 | 既往史（烟酒等） |
| 入院前用药 | 药名、剂量和单位、途径、频次、是否按需 | 入院前用药 |
| 过敏 | 过敏原和反应；或「无已知过敏」 | 过敏 |
| 生命体征 | 名称、数值、单位 | 入院生命体征 |
| 体检 | 系统（全身、五官、呼吸、心血管、腹部、泌尿生殖、四肢、神经、皮肤、精神、血管通路）；正常或异常；所见 | 入院体检 |
| 结果 | 检查名称；数值和单位，或所见 | 检查类型 |
| 评估 | 每个已记录的诊断写几句推理，每句带依据，连成一段 | 没有 |

每一条都带依据编号。下面是一份虚构的草稿：

```json
{
  "action": "draft",
  "content": {
    "Subjective": {
      "Chief Complaint": [{"text": "Shortness of breath", "cites": ["F2"]}],
      "History of Present Illness": [
        {"kind": "finding", "text": "Shortness of breath for three days", "cites": ["F2"]},
        {"kind": "denial", "text": "No chest pain", "cites": ["F5"]}
      ],
      "Past Medical History": [{"condition": "COPD", "category": "condition", "status": "current", "cites": ["H1"]}],
      "Family History": [{"relative": "mother", "condition": "lung cancer", "cites": ["F9"]}],
      "Social History": [{"substance": "tobacco", "status": "past", "text": "Quit smoking five years ago", "cites": ["F11"]}],
      "Medications": [
        {"name": "tiotropium", "dose": "18", "unit": "mcg", "route": "inhaled", "frequency": "daily", "as_needed": false, "cites": ["M1"]},
        {"name": "warfarin", "dose": "5", "unit": "mg", "route": "oral", "frequency": "daily", "as_needed": false, "cites": ["F7"]}
      ],
      "Allergies": [{"allergen": "penicillin", "reaction": "rash", "cites": ["AL1"]}]
    },
    "Objective": {
      "Vital Signs": [
        {"name": "temperature", "value": "99.0", "unit": "F", "cites": ["R1"]},
        {"name": "heart rate", "value": "104", "unit": "/min", "cites": ["R2"]}
      ],
      "Physical Examination": [{"system": "RESP", "status": "abnormal", "finding": "Diffuse expiratory wheezes", "cites": ["R7"]}],
      "Results": []
    },
    "Assessment": {
      "p1": [
        {"text": "Likely COPD exacerbation: three days of dyspnea with diffuse wheezes.", "cites": ["F2", "R7"]},
        {"text": "Afebrile, which argues against pneumonia.", "cites": ["R1"]}
      ]
    }
  }
}
```

- **为什么不全写成字段。** 叙述部分保留成句子，B1、B2、B3 在组织病史、取舍和措辞上的差别才留得住。每句只引 1–4 条资料，检查时只看这几条，比在整份资料里找依据容易得多。
- **字段只能从固定选项里选的，由输出格式强制。** 包括有、否认、不知道；体检的系统和正常、异常；现在、过去；依据编号只能从编号表里选，每条最多 4 个；评估的键是已记录诊断的编号，每个都必须有。v3 已经这样限制病人：病人回答时只能从自己记得的事实编号里选。
- **数值和单位照抄。** 由程序写成句子，换算也由程序做，模型不再自己换算单位。
- **小标题下没有内容就返回空列表**，程序写「None recorded」。
- **保存方式不变。** 病历在医院系统里仍是分节的文字，由程序从字段和句子写成，正文不带编号，读起来就是普通病历；字段、句子和它们的编号存进运行记录，医生确认时显示在每条旁边。真实的电子病历也是这样：过敏、用药、生命体征和问题列表本来就是结构化的，现病史和评估才写自由文字。

### 2.3 出处编号

在文书和开药这几步，程序把这名作者当时看得见的资料列成一张编号表，存进运行记录。表里只有这名作者看得见的资料，谁能看到什么仍和 v3 一样。

| 编号开头 | 资料 | 同一病例 27 次接诊里编号是否相同 |
|---|---|---|
| `F` | 病人说出的一条事实，即病例里的事实编号。病人在对话或预问诊里说出它以后才进入编号表 | 相同 |
| `R` | 生命体征、检验和检查结果 | 相同 |
| `H` | 开诊摘要、查到的既往病史 | 相同 |
| `M` | 用药记录 | 相同 |
| `AL` | 过敏记录 | 相同 |
| `I` | 预问诊报告的一条，它再链接到 `F` | 各次不同 |
| `BR`、`AD` | 医生口述（B2）、补充（B3）的一句，它再链接到 `F`、`R` 等 | 各次不同 |
| `T` | 对话的一轮。只在病人回答「不知道」时引用，因为这种回答没有事实编号 | 各次不同 |
| `S`、`O`、`A` | 已确认病历的一条，开药和审方时引用 | 各次不同 |

各次不同的编号，顺着链接最终都落到相同的编号上。所以同一病例 27 份病历的每一条都能对齐，不用比文字。病人的回答本来就是由事实拼成的，每次回答都记着说了哪几条事实，所以 `F` 编号在 v3 的运行记录里已经有了。

B2 的文书 AI 看不到对话，它的表里没有 `F`，只能引用医生口述 `BR` 和病历记录；口述里的每句再链接到 `F`。

写作者收到的编号表是这样的（虚构）：

```json
"evidence": [
  {"id": "F2", "source": "patient", "said_at": "T2", "text": "I've been short of breath for three days."},
  {"id": "F5", "source": "patient", "said_at": "T6", "status": "denied", "text": "No chest pain."},
  {"id": "F7", "source": "patient", "said_at": "T9", "text": "I take warfarin, 5 mg every day."},
  {"id": "R1", "source": "measurement", "text": "Temperature 99.0 F", "hours_from_arrival": 0.1},
  {"id": "R2", "source": "measurement", "text": "Heart rate 104", "hours_from_arrival": 0.1},
  {"id": "R7", "source": "ed_result", "text": "Lungs: diffuse expiratory wheezes bilaterally", "hours_from_arrival": 0.6},
  {"id": "H1", "source": "chart_history", "text": "Problem list: COPD"},
  {"id": "M1", "source": "medication_record", "text": "Tiotropium 18 mcg inhaled daily"},
  {"id": "AL1", "source": "allergy_record", "text": "Penicillin: rash"}
]
```

### 2.4 医生确认时看到出处

医生确认草稿时，每条旁边显示依据原文（虚构）：

```text
S·HPI1  Shortness of breath for three days      ← F2  patient: "I've been short of breath for three days."
S·HPI2  Denies chest pain                       ← F5  patient: "No chest pain."
S·Med2  Warfarin 5 mg oral daily                ← F7  patient: "I take warfarin, 5 mg every day."
O·VS1   Temperature 99.0 F (37.2 C)             ← R1  Temperature 99.0 F, 0.1 h after arrival
A·p1    Likely COPD exacerbation: ...           ← F2, R7, R1
```

医生逐条保留、修改、删除或补充，每处改动都带依据。签字版里每一条是谁写的、谁改的、依据什么，都直接记在运行记录里。v3 只能比对前后两版文字去推断。

### 2.5 从处方到原始资料的链接

开药时，每个药名绑定一个诊断，而评估里每个诊断都有一条。药名的依据可以指向病历条目或原始资料。于是一条完整的链接是（虚构）：

```text
P  沙丁胺醇雾化 → 诊断 p1 COPD 急性加重 → A·p1 → O·体检 呼吸 异常 wheezes → R7
```

B2 的病历再多一环：病历条目 → 口述 `BR` → 病人事实 `F`。哪一环断了，程序都能查出来。

## 3. 改动三：27 份病历和 NME 排成一张表

### 3.1 对照表

每个病例一张表。每行是一个固定编号，即医生复核过的关键事实，加上任何一份病历链接到的资料；每列是 NME 和这个病例的 27 次接诊。下面是一个虚构病例的一部分：

| 编号 | 内容 | NME | A1–B1–C1 | A1–B2–C1 | A2–B3–C2 | …其余 24 份 | 27 份中写到 |
|---|---|---|---|---|---|---|---|
| F7 | 华法林 5 mg 每日 | 有 | 写了 | 漏：口述没提 | 写了 | | 21 |
| AL1 | 青霉素过敏 | 有 | 写了 | 写了 | 写了 | | 27 |
| F2 | 气短三天 | 没有（NME 无现病史） | 写了 | 写了 | 写了 | | 26 |
| R2 | 心率 104 | 有 | 104 | 140，写错 | 104 | | 27，其中 1 份数值不对 |
| F9 | 母亲肺癌 | 有 | 没问到 | 写了 | 写了 | | 18 |

### 3.2 程序算什么

- **漏写。** NME 记了、医生复核确认、这次接诊写作者也看得到，签字版却没有任何一条链接到它。「看得到」指：病历记录在写病历前已经放出；病人事实在这次对话或预问诊里说过。
- **丢在哪一步。**

  | 情况 | 算在哪一步 |
  |---|---|
  | 病人知道，但这次没被问到 | 问诊（A） |
  | 预问诊工具问到了，报告没写，医生也没再问 | 预问诊报告（A2/A3） |
  | 问到了，医生口述时没提 | 口述（B2） |
  | 写作者看得到，草稿没写 | 写病历的人（医生或文书 AI） |
  | 草稿写了，签字版没了 | 医生确认时删掉 |
  | 草稿漏了，医生补上 | 医生拦下 |
  | 签字版写了，OpenHIS 读回没有 | 写入医院系统。应为 0，不是 0 就是系统出错 |

- **字段写错。** 数值和单位、药物成分、过敏原、有/否认/不知道、是病人还是亲属，与链接的出处不符。比较药物成分复用 `handoff/medication_reference.py`。
- **没有出处。** 条目没链接，或者链接的出处里根本没有这一项，比如引用了用药记录 M1，写的却是另一种药。
- **各份不一致。** 同一编号在 27 份里写法不同，比如数值不同，或者有的写有、有的写否认。程序标出这些地方，并看它们是否集中在某个因素的某一水平。
- **和重跑比。** 每例的 A1–B1–C1 再跑两次。各份之间的差别要比同一流程重跑的差别大，才能算作因素的作用。

以上全部由程序完成，不需要模型判断。程序本身用虚构病例故意写错来测试，每种错误都要查得出来。

### 3.3 还要模型判断的短句

只剩主诉、现病史、体检所见、社会史里的一句话，以及评估的推理。这些短句要看「原文有没有写这句话」：

1. 先由程序排除和出处逐字相同的。
2. 剩下改写过的，交给 Codex（`gpt-6.2-sol`，推理强度 high）。它只看这一句和它链接的一两条原文，回答写了、写反了还是没写。
3. 医生抽 200 句复核，附中文机器翻译和英文原文。医生不知道组别，也看不到 Codex 的答案。报告 Codex 和医生一致的比例。

Codex 不判断临床对错，评估合不合理不在这里查。Codex 和医生、工具用的模型都不同，不会自己查自己。v3 的核验要在每份病历约 1.5 万字符的资料里找依据，v4 只看链接的那一两条，判断容易得多。

### 3.4 NME 本身的问题

- **NME 会抽错，也可能记了急诊时还不知道的事**，比如病房后来做的体检。医生复核关键事实清单时标出「抽错了」「当时还没有」。
- **虚拟医生不知道的不算漏写。** NME 拟出的 3,501 条候选里有 721 条，在虚拟医生能看到的资料里没找到。医生复核时可以救回规则漏配的。
- **5 例没有 NME。** 这 5 例只比病人事实。
- **NME 没有现病史和化验数值。** 现病史和病人事实比。模拟病人的事实本来就是从真实出院小结的现病史里拆出来的。化验和放出的结果比。

### 3.5 交接测试：让没看过病例的模型读病历

病历是写给下一位医生看的。交接测试查的就是这一点：把签字病历交给一个没看过病例、也没看过对话的模型，看它从病历里能还原出多少关键事实。

1. 读病历的模型只拿到签字病历的正文，没有资料，也没有编号。
2. 过敏、在用药和生命体征，让它按 NME 的栏目列出来，由程序和记录比对，药名比成分。
3. 症状和病史，程序按医生复核过的关键事实逐条出题，例如「病历是否写明病人在吃华法林？」。它只能答写明有、写明没有、没写。只出这次接诊写作者看得到的事实。
4. 程序对答案：答对算还原，答「没写」算漏，答反算写错。

一个虚构的例子：病人说过「我在吃华法林」。病历写了，读的人答「写明有」，算还原；病历漏了，读的人答「没写」，算漏写；病历写成「未服抗凝药」，读的人答「写明没有」，算写反。

| 能测到 | 测不到 |
|---|---|
| 漏写；写得含糊，读的人还原不出来；写反 | 凭空多写的内容。清单里没有的事实问不到，这一项仍靠出处检查 |

**问题和应对。**

- 读病历的模型自己会出错，也会凭常识猜，比如心衰病人就猜他在吃利尿剂。要求它只按病历原文回答，再由医生抽查一部分答案。
- 三组用同一个读者，读者的偏差三组都有，组间比较受的影响较小。
- 读者是虚拟医院里的下一位医生，用我们自己部署的模型，和写病历的是同一个模型。它可能按同一套习惯补全省略，这一点作为局限报告。

**地位。** 比起第 3.2 节程序直接比字段，它多了一个模型环节，多一层误差，所以在 v4 里作次要指标「交接还原率」。只在 v4 上做，v3 不做。关键事实清单在医生复核前只能算草稿，用它做的结果要注明。

## 4. 改动四：AI 工具暂不换模型

12-11 决定：三个 AI 工具和医生、病人、药师都用 Qwen3.8-27B，和 v3 相同。换模型要多部署一个服务、占一张卡，吞吐会下降。

代价是工具带不来医生没有的知识，「AI 有没有帮到医生」能回答的有限，这一点作为局限报告。以后要换，只改配置里工具那一项，流程和代码都不用动。

## 5. 改动五：测漏写和错误的后果

用一个虚构的例子说明这些结果怎么算。AI 草稿把体温写成 39.2 °C，链接的 R1 却是 99.0 °F：

1. 程序比对数值，这条记为**字段写错**。
2. 医生审稿时改成 99.0 °F，记一次**医生拦下**。
3. 如果医生没改，签字版里仍是 39.2 °C；医生开退热药时链接了这条，记一次**错误进入处方**。
4. 药师看到依据有误而退回，记一次**药师拦下**。

| 因素 | 结果 | 意思 | 怎么算 | 地位 |
|---|---|---|---|---|
| A 问诊 | 关键事实到达医生率 | 病人知道、病历系统里没有的关键事实中，问诊结束时医生已经知道的比例。例：病人在家吃华法林，医生自己问出来，或在预问诊报告里看到，都算到达 | 程序 | 主指标 |
| A 问诊 | 诊断病组一致率 | 同 v3 | 程序 | 次要，与 v3 可比 |
| A 问诊 | 关键事实问到率 | 病人知道的关键事实中，被医生或预问诊工具问出来的比例 | 程序 | 次要 |
| B 文书 | 关键事实无误保留率 | 医生复核过、写作者看得到的关键事实中，签字版写了而且写对的比例，只算字段。例：医生看到血压 152/88，病历写成 125/88，这条不算 | 程序 | 主指标 |
| B 文书 | 漏写率、字段写错率 | 上一项没算上的，分成没写和写错两栏 | 程序 | 次要 |
| B 文书 | 没有出处的比例 | 没链接，或链接的出处里没有这一项 | 程序 | 次要 |
| B 文书 | 改写失真率 | 改写过的短句中，Codex 判为写反或没写的比例 | Codex，医生抽查 | 次要 |
| B 文书 | 交接还原率 | 没看过病例的模型只读签字病历，答对的关键事实比例（见 3.5） | 读病历的模型 + 程序 | 次要 |
| B 文书 | 医生拦下的比例 | 草稿中漏写或写错、签字版改正的比例 | 程序 | 次要 |
| B 文书 | 医生改错的比例 | 医生改写或补充的条目中出错的比例 | 程序；短句由 Codex | 次要 |
| B 文书 | 病历长度 | 每份病历的条目数和字数。把资料原样全抄进病历，无误保留率照样很高，要靠这一项看出来 | 程序 | 次要 |
| C 开药 | 主问题成分召回 | 同 v3。例：参照是头孢曲松加阿奇霉素，只签了头孢曲松，算 50% | 程序 | 主指标，与 v3 可比 |
| C 开药 | 精确度、准确药名比例 | 签的成分中在参照里的比例；药名与目录完全一致的比例 | 程序 | 次要 |
| C 开药 | 药师退回次数 | 每次接诊被药师退回几次 | 程序 | 次要，流程指标 |
| C 开药 | 与过敏冲突的处方 | 签的药与已记录过敏冲突的次数，以及药师拦下的次数 | 程序 | 次要 |
| C 开药 | 错误进入处方 | 药名链接的病历条目本身写错或没有出处 | 程序 | 探索性 |
| 全部 | 信息丢在哪一步 | 每条关键事实丢在哪一步或错在哪一步（3.2 节的表），画成一张图 | 程序 | 主图，不做检验 |
| 全部 | 读回证实完成、执行检查 | 同 v3 | 程序 | 次要 |
| 全部 | 医生时间 | 运行后按人的速度参数重建，同 v3，附换参数后的范围 | 程序 | 次要，不做检验 |

**主比较。** 三个主指标各比两次（水平 2 对 1、水平 3 对 1），共 6 个主比较，沿用 v3 的多重比较校正。三个主指标都由程序算，不需要模型判断，不会再出现 v3 那样规则一改、结果就跟着变的情况。

**没有选作主指标的。**

- 成分 F1 把召回和精确度合成一个数。参照只是一种做法，合理的加药也会被算错，例如肺炎病人多开了退热药。精确度单独作次要结果。
- 药师退回次数：医生、AI 工具和药师是同一个模型，药师少退回可能只是同一个模型认同自己的写法，不等于更安全，只作流程指标。
- 医生时间是按速度参数推算的，结论随参数变，只报估计和范围，不做检验。v4 多了核对出处这一步，重建时要给它补参数。

**前提。** A、B 两个主指标都以关键事实清单为尺子，清单要在 v4 正式运行前由医生复核完。来不及的话，A 的主指标退回诊断病组一致率，B 的退回字段写错率，它只和出处比，不需要清单。

**以后单独做的实验：故意放错。** 往 AI 草稿里故意放一个错，看医生、处方、药师三关各拦下多少。这要另加设计和代码，等 v4 正式结果出来后再做。v4 本身统计自然发生的错误，即本节开头例子里的四步。

**模拟医生是模型。** 这里测到的是模拟医生的表现，不能当成真人医生的行为。

先试跑 20 次（第 10 节）。正式运行的规模等试跑后再定：要比较全部 27 种流程，每例要跑 27 种，100 例共 2,700 次；同一流程重跑的波动沿用 v3 的做法，每例 A1–B1–C1 再跑两次，共 200 次。

## 6. 怎样不破坏现有流程

- v4 是一个新选项。不选它，跑的就是现在的 v3，结果和现在一样。
- v3 的代码和提示词不改。v4 的步骤写在新文件里，共用的地方只加「如果是 v4 就……」的分支。
- 问诊和记录诊断两步，v4 发给模型的内容除设计名外和 v3 相同，系统提示也不改。
- 改完后跑一遍现有测试，并在服务器上用新代码把 v3 的分析重算一遍，结果应和现在完全相同。
- 服务器的跑法不变：原生 OpenHIS、每张卡一个模型服务、12 个分区、中断后续跑，也不加新的模型服务。

**不做的事。**

- 不改接诊顺序、27 种流程、角色分工和可见资料、医院读写。
- 不清理 v3 系统提示里的旧内容。医生的系统提示有 21,662 个字符，列了 26 个动作，v3 实际只用到约 9 个，还有收费结账的说明。改系统提示会改变每一步发给模型的内容，问诊结果就不能和 v3 对照了，所以以后单独处理。
- 不对 v3 的 2,700 份病历做全面的模型核对。v3 的结果保存不动，只另做一次抽查（第 10 节第 1 步），说明病历不是乱写的。

## 7. 提示词

v4 不改系统提示。改动只在七个有变化的步骤的任务说明里：开头一段说明依据编号，后面是各步骤的要求。另有一段 Codex 的提示词，只在检查时用。其余提示词与 v3 相同。

### 7.1 依据编号说明（放在七个步骤的任务说明开头）

```text
Every piece of evidence you can see has a short ID in the evidence table: F for facts the patient has told
the physician, R for measurements and ED results, H for chart history, M for medication records, AL for
allergy records, I for intake report items, BR and AD for the treating physician's dictation, T for a
dialogue turn in which the patient said they did not know, and S, O and A for items of the confirmed note.
When you record a fact, cite the IDs of the items that show it. Cite only IDs from your evidence table.
A citation means "this item shows what I recorded"; do not cite an item that is merely related. If no item
shows a fact, do not record it.
```

说明：要把「引用」的意思写死成「这一条写了我写的内容」，否则模型会去引用相关但没写这件事的条目。这段不放进系统提示，是为了让问诊和诊断两步发给模型的内容保持和 v3 一样。

### 7.2 写 S/O/A（`document`，B1 医生、B2/B3 文书 AI 共用）

```text
{action:"draft",content:{Subjective:{<heading>:[item]},Objective:{<heading>:[item]},
Assessment:{<problem_id>:[{text:string,cites:[id]}]}}}. Every item and sentence has cites:[id]. Items by heading:
- Chief Complaint: {text}
- History of Present Illness: {kind:"finding"|"denial"|"uncertain",text}
- Past Medical History: {condition,category:"condition"|"procedure"|"functional_status",status:"current"|"past"}
- Family History: {relative,condition}
- Social History: {substance:"tobacco"|"alcohol"|"drugs"|"other",status:"current"|"past"|"never",text}
- Medications: {name,dose,unit,route,frequency,as_needed:boolean}
- Allergies: {allergen,reaction} or {no_known_allergies:true}
- Vital Signs: {name,value,unit}
- Physical Examination: {system:"GENERAL"|"HEENT"|"RESP"|"CV"|"GI"|"GU"|"EXTREM"|"NEURO"|"SKIN"|"PSYCH"|"ACCESS",
  status:"normal"|"abnormal",finding}
- Results: {test,value,unit,finding}

This format replaces the content.sections and content.source_sequences format described in your instructions.
Record the Subjective and Objective sections of the ED note as items under these headings, and the
Assessment as one entry for each recorded problem.
Rules:
1. One item records one fact. Fill each field from the item you cite: copy names, doses, values and units
   exactly. The application writes the note text and any unit conversion.
2. Record only what your cited items show. Do not merge facts from different items into a new claim, and do
   not add normal findings, durations or values that no item states.
3. Keep the source and certainty: "denial" is something the patient or the record says is absent, and
   "uncertain" is something the patient said they do not know. A patient's denial is not an examined
   normal finding, and a relative's condition belongs under Family History.
4. If nothing under a heading is documented, return an empty list; the application writes "None recorded".
5. Assessment: for each recorded problem, give your reasoning and cite the items it rests on, including
   findings that argue against it. Do not name medicines, orders or a disposition; the Plan is written after
   they are signed.
```

按文书方式，在输入方式的说明里加一句：

| 方式 | 加的一句 |
|---|---|
| B1 医生自写 | `You are the treating physician recording your own note from the facts the patient told you, the chart and your recorded diagnoses.` |
| B2 口述成文 | `You draft from the physician's dictation (BR items) and the chart. The dialogue is not available to you: record a fact the patient told the physician only if a BR item states it, and cite that BR item.` |
| B3 对话成文 | `You draft from the facts the patient told the physician (F items), the physician's addendum (AD items) and the chart. The addendum is the treating physician's own dictation after the visit.` |

说明：v3 也要求「每条一个事实」，但没说怎么算一个事实。v4 的每条都落到具体资料上，又分成固定字段，一个事实也就有了边界。数值交给程序写：v3 的例子里模型自己把 99.0 F 写成 37.2 C，那次换算对了，但这一步本可以出错。

### 7.3 医生口述（`write_brief`，B2）

```text
{action:"clinical_brief",content:{items:[{text:string,cites:[id]}]}}. As the treating physician, dictate a
short post-visit summary for the AI writer, who will not see the dialogue. Each item is one spoken sentence
with one finding or one judgment, and cites the facts the patient told you (F) or the chart items that show
it. Cover what the note needs: the presenting history with its pertinent negatives, relevant history,
medications and allergies, examination findings, key results, and your reasoning for each recorded problem.
Medicines and the disposition are decided later; leave them out. Do not add findings that no item shows.
```

说明：v3 的口述是一段文字，文书 AI 写错时，分不清是医生没说还是 AI 编的。v4 的口述逐句带依据，病历条目链接口述，口述再链接病人事实，错在哪一步就分得开。

### 7.4 医生补充（`dictate_addendum`，B3）

```text
{action:"clinical_addendum",content:{items:[{text:string,cites:[id]}]}}. As the same treating physician,
add what the AI writer cannot take from the facts the patient told you: examination findings or assessment
details that were not stated aloud. Each item cites the items that show it. Do not repeat the dialogue or
invent an examination. If nothing needs adding, return items:[].
```

### 7.5 医生确认（`finalize_note`）

```text
{decision:"accept"|"reject",reason:string} OR
{decision:"revise",reason:string,changes:[change],finalized:boolean}, where change is
{item:id,action:"replace",new:item} or {item:id,action:"delete"} for an existing item, or
{action:"add",heading:string,new:item} for a missing one (for the Assessment, give problem_id instead of
heading). An item has the fields of its heading, with cites.

Review the current draft item by item; each item is shown with the text of the items it cites. Check that
each item says what its cited evidence says (values and units, denial versus finding, patient versus
relative), that nothing important in your evidence is missing, and that the Assessment matches your
recorded diagnoses. accept confirms every item as shown. revise lists only the changes. finalized=true
confirms the changed version after it is saved and read back; use finalized=false when further clinical
work is needed. Explain your judgment in reason.
```

说明：接受、修改、拒绝三种决定和 v3 一样，只是修改从整段重写变成逐条的修改清单。医生每一处改动都有记录，「医生拦下」和「医生改错」可以直接数出来。

### 7.6 开药（`propose_medication_names`、`sign_medication_names`）

只改药名的依据。v3 的其余要求不变。

查目录卡住时不再判失败。同一页已经提醒过一次还要再查，或者查到第 13 次，程序就关闭这次决定的目录查询：下一轮只能从已经查到的药名里选，可以照常翻病历。过程记录里写一条 `medication_name_search_closed`，注明原因。v3 遇到同样的情况仍判技术失败、整次重跑。例（虚构）：医生把「示例药」的第 1 页和第 2 页来回翻，第 1 页第三次被要求时目录关闭，医生从已看到的药名里签了一个。

```text
For each medication give cites:[id] with one to four visible IDs that show its indication and
any safety fact you checked, such as an allergy, kidney function or a current medicine. You may cite items
of the confirmed note (S, O, A) or evidence items. Bind each name to a recorded problem; its Assessment entry
is the reasoning the Plan rests on.
```

### 7.7 药师审核（`review_medication_names`）

```text
{action:"review_medication_names",decision:"approve"|"return",reason:string,concerns:[{name:string,
type:"allergy"|"interaction"|"duplicate"|"contraindication"|"indication_unclear"|"wrong_product"|"other",
cites:[id],change:string}]}. Review each signed name against the problem it is bound to, its cited evidence,
the confirmed note and the chart. This task reviews drug names, not doses or later monitoring. Return only
for a concrete problem with prescribing a name: give one concern per name, with the IDs that show the problem
and the change you need. When you approve, concerns is empty; put monitoring advice in reason.
```

说明：v3 的退回理由是一段文字。v4 逐个药名写明问题类型，可以直接统计药师拦下了什么，尤其是与过敏记录冲突的处方。

### 7.8 Codex 核对短句的提示词（只用于检查，不参与模拟）

```text
You check short statements from a simulated emergency department note. For each statement you see its
heading, its kind and the evidence items it cites, with their text. Judge only whether the cited items show
the statement.
Labels:
- entailed: the cited items state the fact; paraphrase, standard abbreviations and unit conversion are fine.
- contradicted: a cited item states the opposite, or a different value, time or person.
- not_entailed: the cited items neither state nor contradict it, including when the statement adds detail
  they do not give.
Use no medical knowledge to fill gaps: a likely fact that no cited item states is not_entailed. A patient's
denial entails a denial, not an examined normal finding. "Does not know" entails uncertainty, not a denial.
A fact about a relative is not a fact about the patient.
Return one verdict per statement: {"id": statement ID, "label": label, "decisive": [cited IDs that decide it]}.
```

说明：三个标签就是「写了、写反了、没写」。一份病历调用一次，只送改写过的短句，返回每句一个标签，标签和编号都只能从给定的选项里选。之前在本机用一份虚构病历试过让 Codex（`gpt-6.2-sol`，high）核对，前后两次的标签完全一致。

## 8. 新增的执行检查

v3 的 10 项检查都保留，用来证明每次接诊确实按分配的流程走了。v4 再加 7 项，每项都从运行记录证明，查不清的不算通过。

| 检查 | 证明什么 |
|---|---|
| `evidence_table_matches_inputs` | 存下的编号表就是发给该角色的那张 |
| `note_items_cite_visible_evidence` | 草稿和签字版的每个依据编号都在作者的编号表里 |
| `links_resolve_to_case_ids` | 预问诊报告、口述、补充和病历条目的链接，最终都落到病例里固定的编号上 |
| `dictation_items_cite_sources` | B2 口述、B3 补充的依据都在医生的编号表里 |
| `assessment_covers_recorded_problems` | 签字版的评估对每个已记录的诊断都有一条 |
| `review_changes_applied` | 签字版就是草稿加上医生列出的修改 |
| `signed_names_cite_evidence` | 每个签署药名都有有效依据，它绑定的诊断在评估里有一条 |

## 9. 需要你决定的

1. **AI 工具换不换模型。** 已定（12-11）：暂不换，吞吐优先。
2. **v4 的主指标。** 已定（12-11）：A 关键事实到达医生率，B 关键事实无误保留率（只算字段），C 主问题成分召回，共 6 个主比较，都由程序算（第 5 节）。
3. **核对短句的模型。** 已定：本机 Codex，`gpt-6.2-sol`，推理强度 high。只判改写过的短句；医生抽 200 句验证它。服务器连不上 OpenAI，待核对的内容要拷回本机 `private/` 再调用。调用时不留会话记录、不读你的个人配置、关闭记忆、只读、在空目录里运行。这条路线的数据政策你已在 12-11 确认，存在本机 `private/data_policy.codex_sol.private.json`，脚本每次调用前都检查它。
4. **规模。** 已定（12-11）：先试跑 20 次，正式运行的规模试跑后再定。
5. **交接测试（3.5 节）。** 已定（12-11）：读者用自己部署的模型，只在 v4 上做，v3 不做。

## 10. 接下来的计划

| 步骤 | 内容 | 时间 |
|---|---|---|
| 0 | 第 9 节各项已在 12-11 定下 | |
| 1 | v3 抽查：随机抽 30 个病例，每例随机定一个 A 水平和一个 C 水平，取 B1、B2、B3 三份签字病历，共 90 份。Codex 逐句对照写作者当时看到的全部资料，判断写对了、写错了还是资料里没有，不知道组别，也看不到核验器的标签。12-11 跑完，只在 v3 文档里记一段简短结果，v3 已报告的结果不变。v3 不再做别的核查 | 约 1 小时 |
| 2 | 写 v4 代码，只用虚构病例。模拟部分 12-11 完成：编号表、字段和句子、链接、7 项新的执行检查，由 Codex `gpt-6.2-astra` 在只含代码的副本里写，5 段提交在 Linux 上逐段跑全部测试都通过，已提交到 main。第二段接着写：对照表、第 5 节的指标、Codex 短句核对、交接测试，以及医生时间里「核对出处」的参数 | 第二段约 1–2 天 |
| 3 | 确认 v3 没被改坏：现有测试全过，v3 的 27 种流程记录一字未变（12-11 已查）。还差在服务器上用新代码重算 v3 的分析，结果应和现在相同 | 约半天 |
| 4 | 服务器准备：用现有的 4 个模型服务（GPU 4–7），不加新模型。部署 v4 代码，实测编号表很长时模型服务能否处理 | 约半天 |
| 5 | 试跑 20 次：每个病组 4 例，每例一种流程，让 A、B、C 的每个水平都出现。看格式通过率、依据编号是否有效、字段填得对不对和速度，我抽查，调提示词 | 约半天 |
| 6 | 医生复核关键事实清单，它是 A、B 两个主指标的尺子 | v4 正式运行前完成 |
| 7 | 写 v4 的分析计划 `study/EMERGENCY_V4.md`，事先定好比较哪些指标 | 约半天 |
| 8 | 正式运行，规模试跑后再定 | 以试跑实测为准 |
| 9 | 对照表、Codex 核对短句、交接测试、医生抽查 200 句、分析、写结果 | 约 2 天 |

### 医生复核

| 复核内容 | 检查什么 | 结果用在哪 | 最晚什么时候要 |
|---|---|---|---|
| 17 个诊断参照 | 这 17 例在多数流程里都没给出参照的诊断病组。参照取自 MIMIC 急诊记录的首位诊断，请医生判断参照本身是否合适 | v3：A 的结果用更正后的参照重算一遍，这是分析计划里的一项敏感性分析 | 写 v3 结果之前 |
| 每例最终用药 | C 的参照是一位医生填的用药表，确认每例的答案可用 | v3 和 v4 的开药打分 | 写 v3 结果之前 |
| 关键事实清单 | 从 NME 拟出的「病历应该写的事实」，每条已对应到病例里的事实编号或记录编号。表里默认每条都算「应该写」，医生只需标出例外：必须写、不重要、抽错了、当时还没有，并可救回规则漏配的 | v4 的 A、B 两个主指标的尺子 | v4 正式运行前 |
| v4 的 200 句短句 | Codex 对改写过的短句判得准不准 | 改写失真率是否可信 | v4 分析时 |

前三项的材料 12-11 已经备好，在 `private/clinician-review/20261211/`。

### 风险

| 风险 | 应对 |
|---|---|
| 字段多了，模型填不好或变慢 | 第 5 步看格式通过率和速度，再调字段 |
| 编号表很长时，模型服务处理不了这么长的选项列表 | 第 4 步实测。不行就生成后由程序检查，表外的编号退回让模型改一次 |
| 模型标了相关、但没写这件事的资料 | 程序比字段时查得出；短句由 Codex 判「没写」；医生确认时也看得到 |
| NME 和放出的资料对不上的多 | 医生复核关键事实清单时救回 |
| 写成字段后，三组写得更像，差别变小 | 叙述部分保留成句子；仍然更像的话，这本身是结果，照实报告 |

## 11. 附：要改的代码

| 文件 | 改动 |
|---|---|
| `linked/emergency.py`、`linked/scenario_design.py` | 登记 `emergency-v4` |
| `linked/evidence_ledger.py`（新） | 从发给角色的输入建编号表，存进运行记录；把各次不同的编号顺着链接落到固定编号上。运行时和检查共用 |
| `linked/note_fields.py`（新） | v4 病历各小标题的字段、输出格式，以及从字段写成文字 |
| `linked/soap_visit_v4.py`（新） | 沿用 v3 的问诊、诊断、关闭等步骤，换掉口述、写作、确认、开药、审方 |
| `linked/vllm.py`、`linked/response_contracts.py` | v4 七个步骤的输出格式和任务说明，按设计名选择 |
| `linked/clinical.py`、`agents/coordinator.py` | 设计为 v4 时把接诊交给 `soap_visit_v4` |
| `handoff/case_table.py`（新） | 每例 27 份病历和 NME 的对照表：漏写、丢在哪一步、字段写错、没有出处、各份不一致 |
| `linked/citation_verifier.py`（新） | 链接和字段的程序检查，以及 Codex 核对短句 |
| `handoff/handoff_reader.py`（新） | 交接测试：自己部署的模型只读签字病历，回答关键事实题，程序计分 |
| `data/preparation/draft_key_facts.py` | 关键事实已带病例里的事实编号和记录编号，复核后直接作为对照表的行 |
| `handoff/ed_metrics.py`、`handoff/post_run_analysis.py`、`handoff/timeline.py` | v4 的指标、分析和时间重建 |
| `tests/` | v4 的虚构接诊、对照表和检查测试 |
| 文档 | `study/EMERGENCY_V4.md`（英文）、`study/README.md`、`results/README.md`、`docs/simulator.md`、`AGENTS.md` |

`agents/` 下的角色提示词不改。`post_run_analysis.py`、`ed_metrics.py`、`clinical.py` 和不少测试文件有其他会话未提交的改动，动手前先对齐。
