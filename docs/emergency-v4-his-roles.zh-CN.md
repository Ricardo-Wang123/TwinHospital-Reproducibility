# TwinHospital v4｜OpenHIS 账号、收费与双人发药

同一份病历可以由文书 AI 起草、经治医生确认，再由程序用医生账号写入 OpenHIS。要回答「谁写的」，看模拟器的作者记录。要回答「谁把它存进医院系统」，看这次写入的登录会话和医院返回的人员字段。

药房也有类似的区别。**发药药师登录并提交配药单，单上另列一名调配药师。** 系统能核对两个不同的人员身份。调配药师没有独立登录，因此记录无法证明两个人分别操作或作出独立判断。

[接诊流程](../study/EMERGENCY_V4.md) · [运行与补做](simulator.md#post-closure-pharmacy) · [报告分母](../results/README.md#emergency-v4-runs) · [回放](simulator.md#ward-replay)

## 1. 临床决定和医院写入

v3 和 v4 都由同一位经治医生确认病历、选择药名并决定去向。以下步骤按接诊顺序排列。论文把文书和开药分别记为 B 和 C，代码中分别为 C 和 B。[因素对照](../study/EMERGENCY_V3.md#factor-letters)

| 步骤 | 谁作决定或生成内容 | 证据在哪里 |
| --- | --- | --- |
| 挂号与缴挂号费 | 程序 | OpenHIS 收费员会话 |
| 预问诊和问答 | 预问诊工具、患者和医生 | 模拟器中的报告、交接与对话记录 |
| 接诊与记录诊断 | 经治医生 | OpenHIS 医生会话及接诊记录 |
| 起草、修改和确认病历 | 医生或文书 AI 起草，医生确认 | 每版的作者和编辑记录保存在模拟器中。OpenHIS 使用医生账号保存各版 |
| 拟方与签署 | 工具可以提建议，医生签署药名和去向 | 模拟器保留建议、签署版本和依据 |
| 审方 | 药师逐版审核，退回原医生修改并重新签署 | 审核决定和退回版本保留在模拟器中 |
| 下达医嘱、记录去向、锁定病历 | 获批后程序据签署内容生成 Plan | OpenHIS 医生会话。完成需读回医嘱、去向和锁定病历 |
| 收费、配药、发药 | v4 的确定性程序 | OpenHIS 收费员和发药药师会话、配药单与发药记录 |

**审方发生在医生签署后、OpenHIS 正式下达医嘱前。** 只有获批的药名进入正式医嘱。OpenHIS 2.0.5 的「处方点评」发生在发药后，用它保存退回记录会混淆两个时间点。模拟器也没有为每次退回生成并作废一张正式医嘱。[签署与审核](../src/twinhospital/linked/medication_names.py)

## 2. 临床闭环之后

v3 的测量到临床闭环为止。v4 默认在核验闭环后继续处理药房事务。这一段不调用模型，结果不返回临床角色。三个环节都使用本次就诊已经签署的医嘱。

| 步骤 | 登录账号 | 操作和核对内容 |
| --- | --- | --- |
| 结算 | 收费员宋子熙 | 读取待收药费，以现金结算，核对支付记录 |
| 配药 | 发药药师郑知禾 | 确认候选名单包含调配药师赵知言。在配药单上填写赵知言，提交预留批号和签署数量 |
| 发药 | 发药药师郑知禾 | 按配药单发药，核对实际出库明细 |
| 读回 | 医院适配器 | 对照本次就诊、签署药名、数量、批号、两名药师的姓名和发药人编号 |

按药名开具的医嘱默认每项为一个目录单位，记录为 `billing_quantity.source == "system_default"`。该数量用于计费和库存，不能解释为临床剂量。

**库存预留。** 按 OpenHIS 2.0.5 的后端实现，初始预留期为两小时。结算使发药单进入待配药状态，并更新为十二小时预留。超过初始窗口后仍可能结算和配药，是否成功还取决于单据状态、金额和当前库存。预留期本身无法判定一张单据能否补做。[运行说明](simulator.md#post-closure-pharmacy)

**关闭与补做。** 在配置或启动时指定 `--no-pharmacy-npc` 可关闭自动处理。批次关闭后，使用原配置和原医院实例，对未自动处理或允许重试的记录执行以下命令。

```sh
uv run twinhospital-run --config "$RUN" fulfil
```

程序先核对已锁定的病历、去向和医嘱，再使用原操作键继续。补做结果写入批次旁的 `fulfilment.private.sqlite`，已完成的运行文件保持原样。报告和回放在关联补做记录时再次核对临床闭环。回放将其标为「事后补做」。

## 3. 账号和发药怎样核验

| 检查 | 适用范围 | 需要的证据 |
| --- | --- | --- |
| `writes_use_designated_accounts` | 各项医院写入 | 每笔写入有指定账号的认证会话。接口返回创建人、签署人或经办人时，人员字段也要一致 |
| `pharmacy_two_person_dispense` | 已完成发药的就诊 | 模型调用在结算前结束。病历锁定、结算、配药和发药依次完成。调配人和发药人不同，数量、批号、支付和发药记录相符 |

配药页面提供候选人编号，配药单可读到调配人和发药人的姓名，发药记录可读到发药人编号。原生观测还可检查数据库中的 `med_medication_dispense.preparer_id`。`write_account_details` 区分仅凭会话核验和同时有单据人员字段的写入。

**三个比例使用不同分母。**

| 指标 | 分子 | 分母 |
| --- | --- | --- |
| 临床闭环率 | 经读回核验的临床闭环数 | 全部计划任务 |
| 发药完成率 | 完成发药并通过明细核对的就诊数 | 同一设计和原开关设置下的临床闭环数，含关闭自动发药和发药失败的记录 |
| 已发药就诊的账号核验通过率 | 其中账号核验通过的就诊数 | 已完成发药的就诊数。分母为零时该比例无定义 |

发药明细相符时，仍可能缺少账号证据。报告分别列出账号通过、失败和缺少检查结果的数量。药房失败保留原因和 OpenHIS 返回信息，不改变临床闭环结论，不触发临床重跑，也不计入 27 种临床流程的结果对比。

## 4. 怎样解释 OpenHIS 拒绝测试

以下预期依据另行取得的 OpenHIS 2.0.5 后端源码和[测试脚本](../src/twinhospital/tools/his_refusal_test.py)。本仓库提供[部署配置和桥接代码](../openhis/README.md)。表中列的是测试预期，实际行为需要相应实例的观测记录。

| 操作 | 对 OpenHIS 的预期 | 证据来源 |
| --- | --- | --- |
| 发药药师把自己填为调配人 | 拒绝 | 脚本在虚构实例提交 |
| 填写系统管理员为调配人 | 拒绝 | 同上 |
| 结算前提交配药单 | 拒绝 | 同上 |
| 医生修改自己已锁定的病历 | 拒绝 | 同上 |
| 其他账号修改医生的病历 | 拒绝 | 另行导入跨账号观测 |
| 药师锁定医生的病历 | 预计允许 | 另行导入跨账号观测。脚本另测桥接层拒绝 |
| 调配药师发放自己配的药 | 预计允许 | 另行导入跨账号观测。脚本另测桥接层拒绝 |
| 收费员签医嘱 | 未确定 | 另行导入跨账号观测 |

保存病历和锁定病历使用不同服务方法。保存时的创建人检查，不能证明其他账号能否锁定或解锁。同样，提交配药单时会比较调配人与当前登录人，发药时的权限需要另查。调价审批、财务审批和住院流程不在本次测试范围内。

[测试命令与实例条件](../study/EMERGENCY_V4.md#fictional-refusal-evidence) 要求专用虚构实例、临床已闭环且尚未结算的就诊。四项跨账号观测通过 `--evidence` 导入，缺失项列在 `unobserved`。允许操作还须有成功读回的证据。

解读时同时检查 `layer` 和 `evidence_kind`。桥接层拦截只说明模拟器的限制。HTTP 400 沿用 `refused` 标签，单凭状态码无法确定拒绝原因。404、429 等响应也不足以判断业务规则。三个配药测试都从未结算状态开始，若报错只涉及结算，就不能据此认定人员身份触发了拒绝。报告应保留起始状态、应用消息和成功对照。

## 5. 源码索引

| 实现 | 职责 |
| --- | --- |
| [native_accounts.py](../src/twinhospital/linked/native_accounts.py) · [native_his.py](../src/twinhospital/linked/native_his.py) | 写入所需的账号、请求路径、登录会话与人员设置 |
| [native_pharmacy.py](../src/twinhospital/linked/native_pharmacy.py) · [protocol_his.py](../src/twinhospital/linked/protocol_his.py) · [fhir_his.py](../src/twinhospital/linked/fhir_his.py) | 药房操作、桥接限制与 FHIR 操作参数 |
| [soap_visit_v4.py](../src/twinhospital/linked/soap_visit_v4.py) · [fulfilment.py](../src/twinhospital/linked/fulfilment.py) | 闭环后调用、状态恢复与发药明细核对 |
| [v4_checks.py](../src/twinhospital/linked/v4_checks.py) · [native_observation.py](../src/twinhospital/linked/native_observation.py) | 账号与双人发药检查、原生观测 |
| [pharmacy_fulfilment.py](../src/twinhospital/handoff/pharmacy_fulfilment.py) · [medication_name_results.py](../src/twinhospital/handoff/medication_name_results.py) | 关联补做记录、按原开关状态汇总 |
| [ward_replay](../src/twinhospital/tools/ward_replay/) · [虚构测试](../tests/test_pharmacy_fulfilment.py) | 回放与补做行为验证 |
