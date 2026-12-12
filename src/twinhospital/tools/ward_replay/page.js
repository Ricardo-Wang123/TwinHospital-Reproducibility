'use strict';
const RAW = JSON.parse(document.getElementById('data').textContent);
const q = id => document.getElementById(id);
const NS = 'http://www.w3.org/2000/svg';
const sleep = ms => new Promise(r => setTimeout(r, ms));
function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

// ============================================================================
// 人物使用 people.webp 的 3×2 网格，设备使用 sprites.webp 的第 6–12 号格。
// ----------------------------------------------------------------------------
//  0: patient              患者（焦糖开衫、持挂号单，唯一会走动的人物）
//  1: doctor               医生（白大褂+青绿洗手服+听诊器）
//  2: pharmacist           审方/发药药师（圆框眼镜+紫领白大褂+审方板与药盒）
//  3: pharmacist_preparer  调配药师（翠绿卫生帽+墨绿围裙+配药托盘）
//  4: cashier              收费员（酒红行政马甲+收据）
//  5: registrar            挂号员（藏青导诊马甲+金色领结）
//  6: preconsult_off       预问诊 AI 平板 · 熄灭
//  7: preconsult_on        预问诊 AI 平板 · 亮起
//  8: scribe_off           文书 AI 桌面录音设备与草稿屏 · 熄灭
//  9: scribe_on            文书 AI 桌面录音设备与草稿屏 · 亮起
// 10: rx_off               处方 AI 开药侧栏 · 熄灭
// 11: rx_on                处方 AI 开药侧栏 · 亮起
// 12: his_glow             OpenHIS 机房终端发光节点
// ============================================================================
const SPRITE_CELLS = {
  patient: 0,
  doctor: 1,
  pharmacist: 2,
  pharmacist_preparer: 3,
  cashier: 4,
  registrar: 5,
  preconsult_off: 6,
  preconsult_on: 7,
  scribe_off: 8,
  scribe_on: 9,
  rx_off: 10,
  rx_on: 11,
  his_glow: 12,
};

const ROLES = {
  patient: '患者',
  registrar: '挂号员',
  doctor: '医生',
  pharmacist: '药师',
  pharmacist_preparer: '调配药师',
  cashier: '收费员',
  preconsult_ai: '预问诊平板',
  scribe: '文书录音设备',
  rx_ai: '处方侧栏',
  his: 'OpenHIS',
  runtime: '模拟器',
  system: '系统流程',
};

const ROLE_COLORS = {
  patient: '#ea9258',
  registrar: '#5c9be8',
  doctor: '#34c4b2',
  pharmacist: '#9c88e8',
  pharmacist_preparer: '#38c77a',
  cashier: '#e46d86',
  preconsult_ai: '#46dca8',
  scribe: '#5eb4ff',
  rx_ai: '#f5a742',
  his: '#46d8f0',
  system: '#7c9aa2',
};

const HUMAN_ROLES = ['patient', 'registrar', 'doctor', 'pharmacist', 'pharmacist_preparer', 'cashier'];
const LANE_GROUPS = [
  {label: '人物', roles: ['patient', 'registrar', 'doctor', 'pharmacist', 'cashier', 'pharmacist_preparer']},
  {label: '设备', roles: ['preconsult_ai', 'scribe', 'rx_ai']},
  {label: '系统', roles: ['his', 'runtime', 'system']},
];

const FACTORS = [
  {key: 'A', name: '问诊', short: ['直接问诊', '诊前报告', '诊中报告'], full: ['医生直接问诊', '医生在问诊前阅读预问诊报告', '医生在问诊中阅读预问诊报告']},
  {key: 'B', name: '病历', short: ['医生撰写', '口述起草', '对话起草'], full: ['医生独立撰写病历', '医生口述要点，AI 起草病历', 'AI 根据问诊对话和补充信息起草病历']},
  {key: 'C', name: '开药', short: ['医生开药', 'AI 先拟', '医生先拟'], full: ['医生独立开药', 'AI 先拟药单，医生决定', '医生先拟药单，AI 评阅']},
];

const STAGE_META = [
  {key: 'registration', name: '挂号分诊', note: '挂号建档、候诊排队、分诊准备'},
  {key: 'a', name: 'A 问诊', factor: 0},
  {key: 'b', name: 'B 病历', factor: 1},
  {key: 'c', name: 'C 开药', factor: 2},
  {key: 'p', name: '计划闭环', note: '生成 Plan、锁定病历、急诊闭环核验'},
  {key: 'dispense', name: '取药', note: '收费结算、调配药师配药、发药药师发药与读回'},
];

const DISPENSE_ACTS = new Set(['charge.settle', 'dispense.prepare', 'dispense.issue', 'dispense.read']);
const RUNTIME_ACTS = new Set(['queue.enter', 'handoff.save', 'handoff.read']);

const ACT = {
  answer: '回答',
  ask: '提问',
  summary: '生成预问诊报告',
  report_read: '阅读预问诊报告',
  clinical_brief: '口述病历摘要',
  clinical_addendum: '补充病历信息',
  draft: '起草 S/O/A',
  finalize_note: '审核病历草稿',
  assessment_complete: '记录诊断',
  record_diagnosis: '记录诊断',
  end_interview: '结束问诊',
  interview: '问诊交流',
  sign_medication_names: '签署药单',
  propose_medication_names: '提出用药方案',
  review_medication_names: '审核药单',
  search_formulary: '检索药品目录',
  read_opening_summary: '阅读开诊摘要',
  read_opening_ips: '阅读开诊摘要',
  request_available_sources: '查看可调阅资料',
  request_ed_source_inventory: '查看可调阅资料',
  confirm: '确认内容',
  correct: '更正内容',
  finalize: '定稿确认',
  revise_draft: '修订草稿',
  replace: '替换内容',
  shared_intake_prepared: '预问诊报告就绪',
  ed_results_released: '检查结果可见',
  soa_note_confirmed: '确认 S/O/A',
  note_returned_for_revision: '退回病历修订',
  soap_plan_written: '按签署内容生成 Plan',
  ed_encounter_closed: '急诊闭环核验',
  'registration.create': '挂号建档',
  'queue.enter': '进入候诊队列',
  'encounter.begin_consultation': '开始接诊',
  'handoff.save': '保存预问诊报告',
  'handoff.read': '读取预问诊报告',
  'consultation.save': '保存诊断',
  'note.save': '保存病历草稿',
  'note.revise': '保存病历修订',
  'order.save': '保存医嘱',
  'order.attest': '签署医嘱',
  'encounter.record_disposition': '记录去向',
  'note.attest': '锁定病历',
  'charge.settle': '药费结算',
  'dispense.prepare': '指定调配药师',
  'dispense.issue': '核对发药',
  'dispense.read': '发药记录读回核验',
};

const DECISION = {
  approve: '通过',
  return: '退回',
  accept: '接受',
  revise: '要求修改',
  reject: '拒绝',
  edit: '编辑',
  correct: '更正',
  finalize: '定稿',
};

const DISPOSITION = {admit: '住院', discharge: '离院'};

// OpenHIS 账号推断表（当事件自带 account 字段时优先显示事件字段）
const INFER_ACCOUNT = {
  'registration.create': 'cashier',
  'encounter.begin_consultation': 'doctor',
  'consultation.save': 'doctor',
  'note.save': 'doctor',
  'note.revise': 'doctor',
  'order.save': 'doctor',
  'order.attest': 'doctor',
  'encounter.record_disposition': 'doctor',
  'note.attest': 'doctor',
  'charge.settle': 'cashier',
  'dispense.prepare': 'pharmacist',
  'dispense.issue': 'pharmacist',
  'dispense.read': 'pharmacist',
};

const ACT_TERMINAL = {
  'registration.create': 'registration',
  'queue.enter': 'registration',
  'handoff.save': 'preconsult',
  'encounter.begin_consultation': 'doctor',
  'handoff.read': 'doctor',
  'consultation.save': 'doctor',
  'note.save': 'doctor',
  'note.revise': 'doctor',
  'order.save': 'doctor',
  'order.attest': 'doctor',
  'encounter.record_disposition': 'doctor',
  'note.attest': 'doctor',
  'charge.settle': 'cashier',
  'dispense.prepare': 'pharmacist',
  'dispense.issue': 'pharmacist',
  'dispense.read': 'pharmacist',
};

// ============================================================================
// 新版急诊平面图（1672×941）百分比坐标表
// ============================================================================
const SPOT = {
  // 病人可走动路径点（严禁穿墙）
  entrance: [49.8, 89.2],
  lobbyCenter: [49.8, 66.2],
  regFront: [33.5, 67.5],
  waitHub: [31.5, 55.2],
  waitingSeat: [27.4, 53.0],
  triageFront: [29.4, 38.6],
  admitDoor: [35.2, 29.2],
  admitExit: [35.4, 18.6],
  consultDoor: [50.6, 56.6],
  consultIn: [50.6, 46.8],
  consultSeat: [45.8, 49.4],
  corridorEast: [61.0, 57.2],
  cashierFront: [68.2, 55.6],
  pharmacyFront: [67.2, 49.2],

  // 固定岗位人物坐标（绝不走动）
  registrarDesk: [25.1, 80.0],
  doctorSeat: [56.1, 50.1],
  pharmDispense: [72.5, 50.3],
  pharmPrepare: [81.6, 36.2],
  cashierDesk: [72.6, 79.2],

  // 固定工位 AI 设备与 HIS 机房节点坐标（绝不走动）
  preconsultTriage: [28.0, 29.6],
  preconsultConsult: [50.4, 41.2],
  scribeDesk: [55.0, 36.2],
  rxScreen: [61.2, 42.4],
  hisHub: [88.8, 54.0],
};

const STAFF_SPOT = {
  registrar: 'registrarDesk',
  doctor: 'doctorSeat',
  pharmacist: 'pharmDispense',
  pharmacist_preparer: 'pharmPrepare',
  cashier: 'cashierDesk',
};

// 病人寻路图（仅用于患者移动）
const EDGES = [
  ['entrance', 'lobbyCenter'],
  ['lobbyCenter', 'regFront'],
  ['regFront', 'waitHub'],
  ['waitHub', 'waitingSeat'],
  ['waitHub', 'triageFront'],
  ['triageFront', 'admitDoor'],
  ['admitDoor', 'admitExit'],
  ['lobbyCenter', 'consultDoor'],
  ['waitHub', 'consultDoor'],
  ['consultDoor', 'consultIn'],
  ['consultIn', 'consultSeat'],
  ['consultDoor', 'corridorEast'],
  ['lobbyCenter', 'corridorEast'],
  ['corridorEast', 'cashierFront'],
  ['corridorEast', 'pharmacyFront'],
  ['cashierFront', 'pharmacyFront'],
];
const GRAPH = {};
for (const [a, b] of EDGES) {
  (GRAPH[a] ||= []).push(b);
  (GRAPH[b] ||= []).push(a);
}

// 房间聚光灯与镜头中心坐标
const ROOM_GLOW = {
  registration: {x: 23.5, y: 71.0, rx: '14%', ry: '17%'},
  triage: {x: 23.0, y: 33.5, rx: '13%', ry: '15%'},
  waiting: {x: 21.5, y: 52.0, rx: '13%', ry: '16%'},
  admit: {x: 36.2, y: 17.5, rx: '10%', ry: '15%'},
  consult: {x: 52.5, y: 39.5, rx: '16%', ry: '21%'},
  cashier: {x: 70.5, y: 66.0, rx: '12%', ry: '17%'},
  pharmacy: {x: 75.5, y: 35.0, rx: '15%', ry: '20%'},
  his: {x: 88.5, y: 52.0, rx: '10%', ry: '18%'},
  entrance: {x: 49.8, y: 83.0, rx: '13%', ry: '13%'},
};

const SPOT_ROOM = {
  entrance: 'entrance',
  lobbyCenter: 'entrance',
  regFront: 'registration',
  registrarDesk: 'registration',
  waitHub: 'waiting',
  waitingSeat: 'waiting',
  triageFront: 'triage',
  preconsultTriage: 'triage',
  admitDoor: 'admit',
  admitExit: 'admit',
  consultDoor: 'consult',
  consultIn: 'consult',
  consultSeat: 'consult',
  doctorSeat: 'consult',
  preconsultConsult: 'consult',
  scribeDesk: 'consult',
  rxScreen: 'consult',
  corridorEast: 'cashier',
  cashierFront: 'cashier',
  cashierDesk: 'cashier',
  pharmacyFront: 'pharmacy',
  pharmDispense: 'pharmacy',
  pharmPrepare: 'pharmacy',
  hisHub: 'his',
};

// OpenHIS 终端小牌配置与地面网络线路（严格贴合插画中的青色地面线槽）
const TERMINALS = {
  registration: {label: 'cashier', pos: [23.5, 63.4], room: 'registration', title: '挂号窗口终端'},
  preconsult: {label: '模拟器', pos: [21.0, 32.0], posA3: [50.4, 31.8], room: 'triage', title: '预问诊设备终端'},
  doctor: {label: 'doctor', pos: [61.6, 27.4], room: 'consult', title: '诊室医生终端'},
  cashier: {label: 'cashier', pos: [68.2, 60.6], room: 'cashier', title: '收费窗口终端'},
  pharmacist_preparer: {label: 'pharmacist_preparer', pos: [84.4, 22.8], room: 'pharmacy', title: '药房调配终端'},
  pharmacist: {label: 'pharmacist', pos: [77.6, 44.8], room: 'pharmacy', title: '药房发药终端'},
};

const CABLES = {
  registration: [[23.5, 67.5], [31.5, 76.5], [33.9, 76.5], [35.9, 60.2], [50.6, 60.2], [74.4, 60.2], [73.2, 52.5], [84.0, 52.5], [88.8, 54.0]],
  preconsult_triage: [[28.0, 35.8], [34.5, 35.8], [31.9, 59.8], [50.6, 60.2], [74.4, 60.2], [73.2, 52.5], [84.0, 52.5], [88.8, 54.0]],
  preconsult_consult: [[50.4, 41.2], [50.6, 60.2], [74.4, 60.2], [73.2, 52.5], [84.0, 52.5], [88.8, 54.0]],
  doctor: [[59.4, 36.2], [50.6, 39.0], [50.6, 60.2], [74.4, 60.2], [73.2, 52.5], [84.0, 52.5], [88.8, 54.0]],
  cashier: [[68.2, 62.6], [74.4, 60.2], [73.2, 52.5], [84.0, 52.5], [88.8, 54.0]],
  pharmacist: [[76.2, 44.8], [73.2, 52.5], [84.0, 52.5], [88.8, 54.0]],
  pharmacist_preparer: [[81.6, 36.2], [76.2, 44.8], [73.2, 52.5], [84.0, 52.5], [88.8, 54.0]],
};

const IMG_W = 1672, IMG_H = 941, WALK_PX_S = 700, FLY_MS = 560, RETURN_MS = 460, HOLD_MS = 620, CAM_ZOOM = 1.28;

// ============================================================================
// 工具函数（兼容未知 who 与未知 act，绝不报错）
// ============================================================================
function roleName(who) { return ROLES[who] || String(who || '未知岗位'); }
function roleColor(who) { return ROLE_COLORS[who] || '#7c9aa2'; }
function isReturn(e) { return e.act === 'review_medication_names' && e.decision === 'return'; }
function isChange(e) { return isReturn(e) || e.decision === 'revise' || e.decision === 'reject' || e.act === 'note_returned_for_revision'; }
function tone(e) {
  if (isChange(e)) return 'warn';
  if (e.verified || ['approve', 'accept'].includes(e.decision) || e.act === 'soa_note_confirmed') return 'ok';
  return '';
}

function eventAccount(e) {
  return e.kind === 'his' ? (e.verified_account || INFER_ACCOUNT[e.act] || '') : '';
}

function eventTerminal(F, e) {
  if (ACT_TERMINAL[e.act]) return ACT_TERMINAL[e.act];
  const acct = eventAccount(e);
  if (acct === 'administrator') return 'registration';
  if (acct === 'preconsult_ai') return 'preconsult';
  if (acct === 'cashier') return 'cashier';
  if (acct === 'pharmacist_preparer') return 'pharmacist_preparer';
  if (acct === 'pharmacist') return 'pharmacist';
  if (acct === 'doctor') return 'doctor';
  if (e.who === 'cashier') return 'cashier';
  if (e.who === 'pharmacist_preparer') return 'pharmacist_preparer';
  if (e.who === 'pharmacist') return 'pharmacist';
  if (e.who === 'preconsult_ai') return 'preconsult';
  return 'doctor';
}

function cableKeyFor(F, termKey) {
  if (termKey === 'preconsult') return F.lv[0] === 3 ? 'preconsult_consult' : 'preconsult_triage';
  return CABLES[termKey] ? termKey : 'doctor';
}

function effectiveActor(F, e) {
  if (e.kind === 'runtime') {
    if (e.act === 'queue.enter') return 'registrar';
    return e.act === 'handoff.save' ? 'preconsult_ai' : 'doctor';
  }
  if (e.kind === 'his') {
    const term = eventTerminal(F, e);
    if (term === 'registration') return 'registrar';
    if (term === 'preconsult') return 'preconsult_ai';
    if (term === 'cashier') return 'cashier';
    if (term === 'pharmacist_preparer') return 'pharmacist_preparer';
    if (term === 'pharmacist') return 'pharmacist';
    return 'doctor';
  }
  return e.who;
}

// ============================================================================
// 数据预处理与阶段切分（保留前 4 个切分点，病历锁定后有取药事件则增设取药阶段）
// ============================================================================
function prepare(id, raw) {
  const m = id.match(/^A(\d)-B(\d)-C(\d)$/);
  const lv = m ? m.slice(1).map(Number) : [1, 1, 1];
  const es = raw.map((e, i) => {
    // Earlier v3 extracts called every business receipt "his", including simulator-only operations.
    if (RUNTIME_ACTS.has(e.act)) return {...e, i, kind: 'runtime', who: 'runtime'};
    const who = e.kind === 'his' ? 'his' : e.who === 'his' ? 'system' : e.who;
    return {...e, i, who: who || 'system'};
  });
  const at = act => es.findIndex(e => e.act === act);
  const cut = [
    at('encounter.begin_consultation'),
    at('consultation.save'),
    at('soa_note_confirmed'),
    at('encounter.record_disposition'),
  ];
  const validCut = cut[0] > 0 && cut[0] < cut[1] && cut[1] < cut[2] && cut[2] < cut[3];
  const firstDispense = validCut
    ? es.findIndex((e, idx) => idx > cut[3] && (DISPENSE_ACTS.has(e.act) || e.who === 'cashier' || e.who === 'pharmacist_preparer'))
    : -1;
  const hasDispense = firstDispense >= 0;

  let round = 0;
  for (const e of es) {
    const i = e.i;
    if (!validCut) {
      e.stage = 0;
    } else if (i < cut[0]) {
      e.stage = 0;
    } else if (i <= cut[1]) {
      e.stage = 1;
    } else if (i <= cut[2]) {
      e.stage = 2;
    } else if (i <= cut[3]) {
      e.stage = 3;
    } else if (hasDispense && i >= firstDispense) {
      e.stage = 5;
    } else {
      e.stage = 4;
    }
    if (e.act === 'sign_medication_names') round++;
    if (e.act === 'sign_medication_names' || e.act === 'review_medication_names') e.round = round;
  }

  const stageCount = hasDispense ? 6 : 5;
  const stages = STAGE_META.slice(0, stageCount);
  const starts = stages.map((_, si) => {
    const idx = es.findIndex(e => e.stage === si);
    return idx >= 0 ? idx : 0;
  });
  const present = new Set(es.map(e => e.who));
  const count = f => es.filter(f).length;
  return {
    id,
    lv,
    es,
    stages,
    starts,
    hasDispense,
    present,
    disposition: (RAW.disposition || {})[id] || '',
    hisTotal: count(e => e.kind === 'his'),
    reviews: count(e => e.act === 'review_medication_names'),
    returns: count(isReturn),
    noteBack: count(e => e.act === 'note_returned_for_revision'),
  };
}

const FLOWS = {};
for (const [id, raw] of Object.entries(RAW.flows || {})) FLOWS[id] = prepare(id, raw);
const IDS = Object.keys(FLOWS).sort();

function label(F, e) {
  if (e.act === 'note.revise' && e.stage === 4) return '写入 Plan';
  if (e.act === 'shared_intake_prepared') return e.shared ? '载入共享预问诊报告' : '预问诊报告就绪';
  if (e.act === 'propose_medication_names' && e.who === 'rx_ai') return F.lv[2] === 2 ? '侧栏先拟用药方案' : '侧栏给出用药建议';
  if (e.act === 'encounter.record_disposition' && F.disposition) return '记录去向 · ' + (DISPOSITION[F.disposition] || F.disposition);
  let s = ACT[e.act] || String(e.act || '事件');
  if (e.decision && DECISION[e.decision]) s += ' · ' + DECISION[e.decision];
  else if (e.decision) s += ' · ' + e.decision;
  if (e.wave) s += e.wave === 'reassessment' ? ' · 复评' : ' · 接诊时';
  return s;
}

function handoff(F, e) {
  const has = r => F.present.has(r);
  const send = (from, to, chip, desc, extra) => Object.assign({from, to, chip, desc}, extra || {});
  const self = (chip, desc, extra) => Object.assign({from: e.who, to: e.who, chip, desc}, extra || {});
  switch (e.act) {
    case 'queue.enter':
      return self('候诊排队', '模拟器保存候诊队列，并核对本次挂号的就诊编号。');
    case 'handoff.save':
      return self('保存报告', '模拟器将预问诊报告保存到本次就诊的附属存储。');
    case 'handoff.read':
      return self('读取报告', '医生从模拟器读取预问诊报告。报告没有写进 OpenHIS。');
    case 'ask':
      return send(e.who, 'patient', '提问', e.who === 'doctor' ? '医生在诊室内向患者问诊。' : (F.lv[0] === 3 ? '诊室里的预问诊平板同步向患者采集信息。' : '分诊台旁的预问诊平板在候诊前引导患者填写。'));
    case 'answer': {
      const prior = F.es.slice(0, e.i).reverse().find(x => x.act === 'ask');
      const to = prior ? prior.who : (e.stage === 0 && has('preconsult_ai') ? 'preconsult_ai' : 'doctor');
      return send('patient', to, '作答', '患者只能从已释放给自己的病史事实中选句作答。');
    }
    case 'summary':
      return self('报告', F.lv[0] === 3 ? '诊室预问诊平板同步汇总生成预问诊报告。' : '分诊台预问诊平板将问答整理成预问诊报告。');
    case 'shared_intake_prepared':
      return self('报告', e.shared ? '载入同一病例已保存的预问诊报告；A2、A3 各组读取同一份。' : '本组生成预问诊报告；其余 A2、A3 组共享这一份。');
    case 'read_opening_summary':
    case 'read_opening_ips':
      return self('摘要', '接诊前，医生在诊室终端阅读开诊摘要。');
    case 'request_available_sources':
    case 'request_ed_source_inventory':
      return self('目录', '医生查看此刻可调阅的临床资料目录。');
    case 'report_read':
      return send('preconsult_ai', 'doctor', '报告', F.lv[0] === 3 ? '首轮问诊后，医生在诊室阅读预问诊平板生成的报告。' : '问诊开始前，医生先阅读分诊台提交的预问诊报告。');
    case 'end_interview':
      return self('结束', '医生结束问诊，复评检查结果随后对医生可见。');
    case 'assessment_complete':
    case 'record_diagnosis':
      return self('诊断', '医生独立综合信息并记录诊断。');
    case 'clinical_brief':
      return send('doctor', 'scribe', '口述要点', '医生对着桌上的文书录音设备口述病历要点。', {aiStyle: 'ai-scribe'});
    case 'clinical_addendum':
      return send('doctor', 'scribe', '补充信息', '医生向桌上的文书设备补充信息，结合问诊全程录音起草。', {aiStyle: 'ai-scribe'});
    case 'draft':
      return e.who === 'scribe'
        ? send('scribe', 'doctor', '递交草稿', '文书设备在草稿屏生成 S/O/A 并递送到医生主屏审核。', {aiStyle: 'ai-scribe'})
        : self('草稿', '医生在主屏独立起草 S/O/A 病历。');
    case 'finalize_note':
      if (e.decision === 'revise') {
        return has('scribe')
          ? send('doctor', 'scribe', '退回修改', '医生要求文书设备按意见修订病历草稿。', {aiStyle: 'ai-scribe'})
          : self('修订', '医生决定修改自己起草的病历草稿。');
      }
      return self('✓', '医生审核并确认病历草稿。');
    case 'note_returned_for_revision':
      return has('scribe')
        ? send('doctor', 'scribe', '↩ 退修', '病历草稿退回文书设备修订。', {aiStyle: 'ai-scribe'})
        : self('↩ 退修', '病历草稿退回医生自行修订。');
    case 'soa_note_confirmed':
      return self('✓', '医生确认 Subjective、Objective 与 Assessment，进入开药阶段。');
    case 'search_formulary':
      return self('检索目录', '在药品目录中按名称检索标准目录药名。');
    case 'propose_medication_names':
      return e.who === 'rx_ai'
        ? send('rx_ai', 'doctor', 'Rx 建议', F.lv[2] === 2 ? '医生屏幕右侧的处方 AI 侧栏先亮起并拟出用药方案，交医生决定。' : '处方 AI 侧栏对医生拟定的药单给出评阅建议。', {aiStyle: 'ai-rx'})
        : send('doctor', 'rx_ai', '先拟药单', '医生先拟定用药方案，处方侧栏随后介入评阅。', {aiStyle: 'ai-rx'});
    case 'sign_medication_names':
      return send('doctor', 'pharmacist', '送审药单', '医生签署药名与去向，送审方药师前置审核。');
    case 'review_medication_names':
      return isReturn(e)
        ? send('pharmacist', 'doctor', '退回药单', '药师把药单退给医生。医生重新签署后，药师再次审核。')
        : send('pharmacist', 'doctor', '审方通过', '药师通过药单，随后由医生将医嘱写入 OpenHIS。');
    case 'ed_results_released':
      return {from: null, to: 'doctor', chip: '检验结果', desc: e.wave === 'reassessment' ? '问诊结束后，复评检查结果释放给医生。' : '接诊开始，分诊生命体征和首批急诊检查结果对医生可见。'};
    case 'soap_plan_written':
      return {from: null, to: 'doctor', chip: 'Plan', desc: '系统按医生签署的药单与去向自动生成 Plan，不再调用医生。'};
    case 'ed_encounter_closed':
      return {from: null, to: 'his', chip: '✓ 闭环', desc: '系统核对锁定的病历、签署的医嘱和就诊去向。'};
  }
  if (e.kind === 'his') {
    const term = eventTerminal(F, e);
    const disp = F.disposition ? '（' + (DISPOSITION[F.disposition] || F.disposition) + '）' : '';
    const map = {
      'registration.create': ['挂号建档', '挂号员创建患者档案，登记本次急诊就诊。'],
      'encounter.begin_consultation': ['开始接诊', '医生在系统中开始本次接诊。'],
      'consultation.save': ['保存诊断', '医生将诊断结果写入系统。'],
      'note.save': ['保存病历', F.lv[1] > 1 ? '系统保存文书 AI 起草的病历。' : '医生保存病历草稿。'],
      'note.revise': [e.stage === 4 ? '写入计划' : '保存修订', e.stage === 4 ? '系统根据已签署的内容写入诊疗计划。' : '系统保存修订后的病历。'],
      'order.save': ['保存医嘱', '药师审方通过后，医生保存用药医嘱。'],
      'order.attest': ['签署医嘱', '医生签署医嘱，系统预留药房库存。'],
      'encounter.record_disposition': ['记录去向', '医生记录就诊去向' + disp + '。'],
      'note.attest': ['锁定病历', '医生锁定最终病历，此后不可再编辑。'],
      'charge.settle': ['结算药费', '收费员结算药费，发药单转为待配药。'],
      'dispense.prepare': ['提交配药单', '发药药师登录提交配药单，指定另一位调配药师。系统核对预留批号和数量。'],
      'dispense.issue': ['核对发药', '发药药师在窗口核对并发药。'],
      'dispense.read': ['发药读回', '系统核对发药状态、经办人员、数量与批号。此步只读。', true],
    };
    const info = map[e.act];
    const chip = info ? info[0] : label(F, e);
    const desc = info ? info[1] : '系统记录了操作 ' + e.act + '。';
    const isReadFromHis = !!(info && info[2]);
    return {from: term, to: 'his', chip, desc, hisCable: true, term, isReadFromHis};
  }
  return {from: null, to: e.who === 'system' ? null : e.who, chip: label(F, e), desc: `日志记录了 ${roleName(e.who)} 执行的动作（${e.act || '未知'}）。`};
}

function proof(e) {
  if (e.kind === 'runtime') return ['✓ 模拟器回读 · 不计入 HIS 账本', ''];
  if (e.act === 'ed_encounter_closed') {
    if (!e.verified) return ['未记录闭环核验结果', ''];
    if (e.fulfilment_source === 'after_the_fact') {
      return e.fulfilment === 'not_completed'
        ? ['临床闭环已核验 · 补发未完成', 'warn']
        : ['临床闭环已核验 · 后续为事后补做', 'ok'];
    }
    if (e.fulfilment === 'not_completed') return ['临床闭环已核验 · 发药未完成', 'warn'];
    if (e.fulfilment === 'disabled') return ['临床闭环已核验 · 未启用发药', 'ok'];
    return ['✓ 临床闭环核验通过', 'ok'];
  }
  if (e.kind === 'his') {
    if (e.verified && e.fulfilment_source === 'after_the_fact') return ['✓ 事后补做 · OpenHIS 已读回核对', 'ok'];
    return e.verified ? ['✓ OpenHIS 已读回核对', 'ok'] : ['未记录核验结果', ''];
  }
  if (e.act === 'sign_medication_names') return ['第 ' + (e.round || 1) + ' 轮签署药单', ''];
  if (e.act === 'review_medication_names') {
    return isReturn(e)
      ? ['↩ 第 ' + (e.round || 1) + ' 轮审方 · 未写入 OpenHIS', 'warn']
      : ['✓ 第 ' + (e.round || 1) + ' 轮审方 · 仅模拟记录', 'ok'];
  }
  if (isChange(e)) return ['↩ 退回修改', 'warn'];
  return ['', ''];
}

// ============================================================================
// 合理动线：只有病人走动，其余人物永不离岗
// ============================================================================
function patientSpotAt(F, k) {
  let pos = 'entrance';
  let status = '';
  for (let i = 0; i <= k; i++) {
    const e = F.es[i];
    if (e.act === 'registration.create' || e.act === 'queue.enter') {
      pos = 'regFront';
    } else if (
      e.stage === 0 &&
      (e.who === 'preconsult_ai' || e.who === 'patient' || e.act === 'handoff.save' || e.act === 'shared_intake_prepared')
    ) {
      pos = 'triageFront';
    } else if (e.stage === 0 && (e.act === 'read_opening_summary' || e.act === 'read_opening_ips')) {
      pos = pos === 'triageFront' ? 'waitingSeat' : (pos === 'regFront' ? 'waitingSeat' : pos);
    } else if (e.act === 'encounter.begin_consultation') {
      pos = 'consultSeat';
    } else if (e.act === 'ed_encounter_closed') {
      if (F.disposition === 'admit') {
        pos = 'admitExit';
        status = '住院';
      } else if (F.hasDispense) {
        pos = 'consultDoor';
      } else if (F.disposition === 'discharge') {
        pos = 'entrance';
        status = '离院';
      }
    } else if (e.stage === 5 && F.disposition !== 'discharge') {
      continue;
    } else if (e.act === 'charge.settle') {
      pos = 'cashierFront';
    } else if (e.act === 'dispense.prepare' || e.act === 'dispense.issue') {
      pos = 'pharmacyFront';
    } else if (e.act === 'dispense.read') {
      pos = 'entrance';
      status = '离院';
    }
  }
  return {pos, status};
}

// ============================================================================
// 可选轻微提示音（Web Audio API，默认关闭，零外部请求）
// ============================================================================
let soundEnabled = false, audioCtx = null;
function playTone(kind) {
  if (!soundEnabled || isReducedMotion()) return;
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    if (!audioCtx) audioCtx = new Ctx();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    const now = audioCtx.currentTime;
    const osc = audioCtx.createOscillator();
    const gain = audioCtx.createGain();
    osc.connect(gain);
    gain.connect(audioCtx.destination);
    if (kind === 'his-ok') {
      osc.type = 'sine';
      osc.frequency.setValueAtTime(660, now);
      osc.frequency.exponentialRampToValueAtTime(990, now + 0.08);
      gain.gain.setValueAtTime(0.035, now);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.16);
      osc.start(now);
      osc.stop(now + 0.17);
    } else if (kind === 'warn') {
      osc.type = 'triangle';
      osc.frequency.setValueAtTime(340, now);
      osc.frequency.exponentialRampToValueAtTime(240, now + 0.12);
      gain.gain.setValueAtTime(0.04, now);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.18);
      osc.start(now);
      osc.stop(now + 0.19);
    } else {
      osc.type = 'sine';
      osc.frequency.setValueAtTime(520, now);
      gain.gain.setValueAtTime(0.022, now);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.09);
      osc.start(now);
      osc.stop(now + 0.1);
    }
  } catch (err) { /* audio blocked or unavailable */ }
}

// ============================================================================
// 全局状态与 DOM 构建
// ============================================================================
let cur = null, cursor = 0, epoch = 0, running = [], shownPatient = 'entrance', playing = false, playToken = 0, speed = 1;
let marks = [], overlay = null, followCam = false, pinnedRoom = null, activeRoom = null;
let manualCam = {s: 1, x: 0, y: 0, active: false};
let userReduceMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
const actorNodes = {}, deviceNodes = {}, terminalNodes = {};

function isReducedMotion() { return userReduceMotion; }
function syncMotionState() {
  document.documentElement.dataset.motion = userReduceMotion ? 'reduce' : '';
  q('motiontoggle').setAttribute('aria-pressed', String(userReduceMotion));
  q('motiontoggle').title = userReduceMotion ? '恢复动画' : '减少动画';
}

function positionPerson(node, index) {
  node.style.setProperty('--col', index % 3);
  node.style.setProperty('--row', Math.floor(index / 3));
}

function buildActors() {
  HUMAN_ROLES.forEach(role => {
    const b = el('button', 'actor');
    b.type = 'button';
    b.dataset.role = role;
    b.setAttribute('aria-label', ROLES[role]);
    const tag = el('span', 'tag', ROLES[role]);
    const sprite = el('span', 'sprite');
    positionPerson(sprite, SPRITE_CELLS[role]);
    sprite.setAttribute('aria-hidden', 'true');
    const shadow = el('span', 'shadow');
    shadow.setAttribute('aria-hidden', 'true');
    b.append(tag, sprite, shadow);
    b.title = role === 'patient' ? '患者（唯一在院区内走动）' : ROLES[role] + '（固定岗位，点击跳到相关步骤）';
    b.addEventListener('click', () => {
      if (!cur) return;
      stopPlay();
      const es = cur.es;
      const matches = e => e.who === role || effectiveActor(cur, e) === role ||
        (role === 'pharmacist_preparer' && e.act === 'dispense.prepare');
      let i = es.findIndex((e, k) => k > cursor && matches(e));
      if (i < 0) i = es.findIndex(matches);
      if (i >= 0) render(i);
    });
    q('actors').append(b);
    actorNodes[role] = b;

    if (STAFF_SPOT[role]) {
      const sp = STAFF_SPOT[role], p = SPOT[sp];
      b.style.left = p[0] + '%';
      b.style.top = p[1] + '%';
    }
  });
}

function buildDevices() {
  const specs = [
    {id: 'preconsult_ai', name: '预问诊平板', offIdx: SPRITE_CELLS.preconsult_off, onIdx: SPRITE_CELLS.preconsult_on, spot: 'preconsultTriage'},
    {id: 'scribe', name: '文书设备', offIdx: SPRITE_CELLS.scribe_off, onIdx: SPRITE_CELLS.scribe_on, spot: 'scribeDesk'},
    {id: 'rx_ai', name: '处方侧栏', offIdx: SPRITE_CELLS.rx_off, onIdx: SPRITE_CELLS.rx_on, spot: 'rxScreen'},
    {id: 'his', name: 'OpenHIS 机房', offIdx: SPRITE_CELLS.his_glow, onIdx: SPRITE_CELLS.his_glow, spot: 'hisHub'},
  ];
  specs.forEach(spec => {
    const b = el('button', 'device');
    b.type = 'button';
    b.dataset.dev = spec.id;
    b.setAttribute('aria-label', spec.name);
    const tag = el('span', 'dtag', spec.name);
    const waves = el('span', 'waves');
    waves.setAttribute('aria-hidden', 'true');
    const sprite = el('span', 'dsprite');
    sprite.style.setProperty('--idx', spec.offIdx);
    sprite.setAttribute('aria-hidden', 'true');
    b.append(tag, waves, sprite);
    const p = SPOT[spec.spot];
    b.style.left = p[0] + '%';
    b.style.top = p[1] + '%';
    b.addEventListener('click', () => {
      if (!cur) return;
      stopPlay();
      const es = cur.es;
      const match = e => spec.id === 'his' ? e.kind === 'his' : (e.who === spec.id || (spec.id === 'preconsult_ai' && (e.act === 'handoff.save' || e.act === 'handoff.read')));
      let i = es.findIndex((e, k) => k > cursor && match(e));
      if (i < 0) i = es.findIndex(match);
      if (i >= 0) render(i);
    });
    q('devices').append(b);
    deviceNodes[spec.id] = Object.assign(spec, {node: b, tag, sprite});
  });
}

function buildTerminals() {
  for (const [key, cfg] of Object.entries(TERMINALS)) {
    const d = el('div', 'tplate');
    d.dataset.term = key;
    d.title = cfg.title + (key === 'preconsult' ? ' · 模拟器' : ' · 岗位示意');
    const led = el('span', 'tled');
    const txt = el('span', 'tacc', cfg.label);
    const chk = el('span', 'tchk', '✓');
    d.append(led, txt, chk);
    d.style.left = cfg.pos[0] + '%';
    d.style.top = cfg.pos[1] + '%';
    q('terminals').append(d);
    terminalNodes[key] = {node: d, txt, cfg};
  }
}

function polyPath(pts) {
  return pts.map((p, i) => `${i ? 'L' : 'M'}${(p[0] / 100 * IMG_W).toFixed(1)} ${(p[1] / 100 * IMG_H).toFixed(1)}`).join(' ');
}

function drawBaseCables(F) {
  const svg = q('netlines');
  svg.replaceChildren();
  const keys = ['registration', F && F.lv[0] === 3 ? 'preconsult_consult' : 'preconsult_triage', 'doctor', 'cashier', 'pharmacist', 'pharmacist_preparer'];
  for (const k of keys) {
    const p = document.createElementNS(NS, 'path');
    p.setAttribute('d', polyPath(CABLES[k]));
    p.setAttribute('class', 'cable-base');
    svg.append(p);
  }
}

function highlightCable(F, termKey, mode) {
  drawBaseCables(F);
  const svg = q('netlines');
  const ck = cableKeyFor(F, termKey);
  const d = polyPath(CABLES[ck]);
  const clsGlow = mode === 'return' ? 'cable-return-glow' : 'cable-active-glow';
  const clsLine = mode === 'return' ? 'cable-return' : 'cable-active';
  for (const cls of [clsGlow, clsLine]) {
    const p = document.createElementNS(NS, 'path');
    p.setAttribute('d', d);
    p.setAttribute('class', cls);
    svg.append(p);
  }
}

// 更新三台工位 AI 设备状态（熄灭 / 待机 / 监听 / 亮起工作中）
function updateDevices(F, k) {
  const e = F.es[k];
  const st = e.stage;

  // 1. 预问诊平板：A1 熄灭在分诊台；A2 亮起在分诊台；A3 亮起放进诊室医患之间
  const pre = deviceNodes.preconsult_ai;
  const prePos = F.lv[0] === 3 ? SPOT.preconsultConsult : SPOT.preconsultTriage;
  pre.node.style.left = prePos[0] + '%';
  pre.node.style.top = prePos[1] + '%';
  const preTerm = terminalNodes.preconsult;
  const tp = F.lv[0] === 3 ? preTerm.cfg.posA3 : preTerm.cfg.pos;
  preTerm.node.style.left = tp[0] + '%';
  preTerm.node.style.top = tp[1] + '%';
  preTerm.node.classList.toggle('off', F.lv[0] === 1);

  if (F.lv[0] === 1) {
    pre.node.className = 'device off';
    pre.sprite.style.setProperty('--idx', pre.offIdx);
    pre.tag.textContent = '预问诊平板·灭';
  } else {
    const preWorking = e.who === 'preconsult_ai' || e.act === 'handoff.save' || e.act === 'handoff.read' || e.act === 'report_read' || (F.lv[0] === 3 && st === 1 && (e.act === 'ask' || e.act === 'answer'));
    pre.node.className = 'device on' + (preWorking ? ' working' : '');
    pre.sprite.style.setProperty('--idx', pre.onIdx);
    pre.tag.textContent = F.lv[0] === 3 ? (preWorking ? '诊室平板·同步' : '诊室平板') : (preWorking ? '分诊平板·采集' : '分诊平板');
  }

  // 2. 文书 AI 桌面录音设备 + 草稿屏（始终在医生桌上）
  const sc = deviceNodes.scribe;
  if (F.lv[1] === 1) {
    sc.node.className = 'device off';
    sc.sprite.style.setProperty('--idx', sc.offIdx);
    sc.tag.textContent = '文书设备·灭';
  } else if (F.lv[1] === 3) {
    // B3：问诊阶段即亮起监听，病历阶段起草
    const listening = st === 1 && e.act !== 'consultation.save';
    const working = e.who === 'scribe' || e.act === 'clinical_addendum' || (st === 2 && (e.act === 'note.save' || e.act === 'note.revise' || e.act === 'note_returned_for_revision'));
    const lit = listening || working || st >= 2;
    sc.node.className = 'device ' + (working ? 'on working' : listening ? 'on listening' : lit ? 'on' : 'standby');
    sc.sprite.style.setProperty('--idx', lit ? sc.onIdx : sc.offIdx);
    sc.tag.textContent = listening ? '录音·监听中' : working ? '文书·起草中' : '文书设备';
  } else {
    // B2：医生口述要点时亮起起草
    const working = e.who === 'scribe' || e.act === 'clinical_brief' || (st === 2 && (e.act === 'note.save' || e.act === 'note.revise' || e.act === 'note_returned_for_revision'));
    const lit = working || st >= 2;
    sc.node.className = 'device ' + (working ? 'on working' : lit ? 'on' : 'standby');
    sc.sprite.style.setProperty('--idx', lit ? sc.onIdx : sc.offIdx);
    sc.tag.textContent = working ? '文书·听写起草' : lit ? '文书·已成稿' : '文书·待机';
  }

  // 3. 处方 AI 开药侧栏（始终在医生开药屏幕右侧，标签置底防与上方冲突）
  const rx = deviceNodes.rx_ai;
  if (F.lv[2] === 1) {
    rx.node.className = 'device off tag-bottom';
    rx.sprite.style.setProperty('--idx', rx.offIdx);
    rx.tag.textContent = '处方侧栏·灭';
  } else {
    const working = e.who === 'rx_ai' || (F.lv[2] === 3 && e.act === 'propose_medication_names');
    const c3Ready = F.lv[2] === 3 ? F.es.slice(0, k + 1).some(x => x.stage === 3 && (x.who === 'rx_ai' || x.act === 'propose_medication_names')) : st >= 3;
    const lit = working || c3Ready;
    rx.node.className = 'device tag-bottom ' + (working ? 'on working' : lit ? 'on' : 'standby');
    rx.sprite.style.setProperty('--idx', lit ? rx.onIdx : rx.offIdx);
    rx.tag.textContent = working ? (F.lv[2] === 2 ? '侧栏·先拟方案' : '侧栏·评阅建议') : lit ? '处方侧栏·亮' : '处方侧栏·待机';
  }

  // 4. OpenHIS 机房核心节点
  const his = deviceNodes.his;
  const isHis = e.kind === 'his' || e.act === 'ed_encounter_closed';
  his.node.className = 'device on' + (isHis ? ' working' : '');
  his.sprite.style.setProperty('--idx', his.onIdx);
  his.tag.textContent = isHis ? 'OpenHIS · 核验中' : 'OpenHIS 机房';
}

function updateTerminals(F, k, phase) {
  const verifiedSet = new Set();
  const latestAccount = {};
  for (let i = 0; i <= k; i++) {
    const x = F.es[i];
    if (x.kind === 'his') {
      const tk = eventTerminal(F, x);
      const acc = eventAccount(x);
      if (acc) latestAccount[tk] = acc;
      if (x.verified && (i < k || phase === 'verified')) verifiedSet.add(tk);
    }
  }
  const curE = F.es[k];
  const curTerm = curE.kind === 'his' ? eventTerminal(F, curE) : null;
  for (const [key, item] of Object.entries(terminalNodes)) {
    item.txt.textContent = latestAccount[key] || item.cfg.label;
    item.node.classList.toggle('verified', verifiedSet.has(key));
    item.node.classList.toggle('writing', curTerm === key && phase === 'writing');
    item.node.classList.toggle('active-verify', curTerm === key && phase === 'verified' && !!curE.verified);
    if (key === 'cashier' || key === 'pharmacist_preparer') {
      item.node.classList.toggle('off', !F.hasDispense && !verifiedSet.has(key));
    }
  }
}

// ============================================================================
// 病人移动与寻路
// ============================================================================
function placePatient(spot) {
  const n = actorNodes.patient, p = SPOT[spot] || SPOT.entrance;
  n.style.left = p[0] + '%';
  n.style.top = p[1] + '%';
  shownPatient = spot;
}

function dist(a, b) { return Math.hypot((a[0] - b[0]) * IMG_W / 100, (a[1] - b[1]) * IMG_H / 100); }

function route(a, b) {
  if (!GRAPH[a] || !GRAPH[b]) return [a, b];
  const d = {[a]: 0}, prev = {}, todo = new Set(Object.keys(GRAPH));
  while (todo.size) {
    let u = null;
    for (const n of todo) if (d[n] !== undefined && (u === null || d[n] < d[u])) u = n;
    if (u === null || u === b) break;
    todo.delete(u);
    for (const v of GRAPH[u]) {
      const w = d[u] + dist(SPOT[u], SPOT[v]);
      if (d[v] === undefined || w < d[v]) { d[v] = w; prev[v] = u; }
    }
  }
  if (d[b] === undefined) return [a, b];
  const out = [b];
  while (out[0] !== a) out.unshift(prev[out[0]]);
  return out;
}

function walkPatient(from, to) {
  const n = actorNodes.patient;
  const pts = route(from, to).map(s => SPOT[s] || SPOT.entrance);
  const at = [0];
  for (let i = 1; i < pts.length; i++) at.push(at[i - 1] + dist(pts[i - 1], pts[i]));
  const total = at[at.length - 1];
  placePatient(to);
  if (!total) return Promise.resolve();
  const frames = pts.map((p, i) => ({left: p[0] + '%', top: p[1] + '%', offset: at[i] / total}));
  n.classList.add('walking');
  const anim = n.animate(frames, {duration: Math.max(260, total / WALK_PX_S * 1000 / speed), easing: 'linear'});
  running.push(anim);
  return anim.finished.catch(() => {}).finally(() => n.classList.remove('walking'));
}

function cancelRunning() {
  for (const a of running) a.cancel();
  running = [];
  if (actorNodes.patient) actorNodes.patient.classList.remove('walking');
}

// ============================================================================
// 沉浸式镜头：默认显示全景，可跟随当前操作岗位，支持拖拽、滚轮缩放与点击聚焦
// ============================================================================
function clampShift(s, v) { const lim = 50 * Math.max(0, 1 - 1 / s); return Math.max(-lim, Math.min(lim, v)); }
function setCamTransform(s, x, y) {
  const inner = q('stageInner');
  inner.style.setProperty('--cam-s', s.toFixed(3));
  inner.style.setProperty('--cam-x', clampShift(s, x).toFixed(2) + '%');
  inner.style.setProperty('--cam-y', clampShift(s, y).toFixed(2) + '%');
  q('ward').classList.toggle('zoomed', s > 1.02);
  q('resetcam').textContent = Math.round(s * 100) + '%';
}
function applyCamera() {
  document.querySelectorAll('.rooms button').forEach(b => b.classList.toggle('pinned', b.dataset.room === pinnedRoom));
  if (manualCam.active) { setCamTransform(manualCam.s, manualCam.x, manualCam.y); return; }
  const target = pinnedRoom || (followCam ? activeRoom : null);
  const pos = target && ROOM_GLOW[target];
  if (!pos) { setCamTransform(1, 0, 0); return; }
  setCamTransform(CAM_ZOOM, 50 - pos.x, 50 - pos.y);
}
function resetCamera() {
  manualCam = {s: 1, x: 0, y: 0, active: false};
  pinnedRoom = null;
  followCam = false;
  q('camtoggle').setAttribute('aria-pressed', 'false');
  applyCamera();
}
function toggleFollowCam() {
  followCam = !followCam;
  if (followCam) { pinnedRoom = null; manualCam.active = false; }
  q('camtoggle').setAttribute('aria-pressed', String(followCam));
  applyCamera();
}

(function initPanZoom() {
  const ward = q('ward'), inner = q('stageInner');
  let drag = null;
  ward.addEventListener('wheel', ev => {
    if (ev.ctrlKey || ev.metaKey || Math.abs(ev.deltaY) < 1) return;
    const curS = manualCam.active ? manualCam.s : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-s')) || 1;
    if (curS <= 1 && ev.deltaY > 0) return;
    ev.preventDefault();
    const curX = manualCam.active ? manualCam.x : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-x')) || 0;
    const curY = manualCam.active ? manualCam.y : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-y')) || 0;
    const factor = ev.deltaY < 0 ? 1.14 : 1 / 1.14;
    const nextS = Math.max(1, Math.min(2.4, curS * factor));
    followCam = false; pinnedRoom = null;
    q('camtoggle').setAttribute('aria-pressed', 'false');
    if (nextS <= 1.02) { manualCam = {s: 1, x: 0, y: 0, active: false}; applyCamera(); return; }
    manualCam = {s: nextS, x: clampShift(nextS, curX), y: clampShift(nextS, curY), active: true};
    applyCamera();
  }, {passive: false});

  ward.addEventListener('pointerdown', ev => {
    if (ev.button !== 0 || ev.target.closest('button, a, input, select')) return;
    const s = manualCam.active ? manualCam.s : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-s')) || 1;
    if (s <= 1.02) return;
    const x = manualCam.active ? manualCam.x : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-x')) || 0;
    const y = manualCam.active ? manualCam.y : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-y')) || 0;
    drag = {id: ev.pointerId, sx: ev.clientX, sy: ev.clientY, x, y, s};
    ward.setPointerCapture(ev.pointerId);
    ward.classList.add('dragging');
    inner.classList.add('dragging');
  });
  ward.addEventListener('pointermove', ev => {
    if (!drag || ev.pointerId !== drag.id) return;
    const frame = q('stageFrame').getBoundingClientRect();
    const dx = (ev.clientX - drag.sx) / (frame.width * drag.s) * 100;
    const dy = (ev.clientY - drag.sy) / (frame.height * drag.s) * 100;
    followCam = false; pinnedRoom = null;
    q('camtoggle').setAttribute('aria-pressed', 'false');
    manualCam = {s: drag.s, x: clampShift(drag.s, drag.x + dx), y: clampShift(drag.s, drag.y + dy), active: true};
    applyCamera();
  });
  function endDrag(ev) {
    if (!drag || ev.pointerId !== drag.id) return;
    drag = null;
    ward.classList.remove('dragging');
    inner.classList.remove('dragging');
  }
  ward.addEventListener('pointerup', endDrag);
  ward.addEventListener('pointercancel', endDrag);
  ward.addEventListener('dblclick', ev => { if (!ev.target.closest('button, a')) resetCamera(); });
})();

// ============================================================================
// 数据流、地面线路数据包、回读 ✓ 光脉冲与气泡叠加层
// ============================================================================
function pointPct(ref, where) {
  if (!ref) return {x: 50, y: 50};
  if (ref.startsWith('spot:')) { const p = SPOT[ref.slice(5)] || [50, 50]; return {x: p[0], y: p[1]}; }
  // Clinical hand-offs target people. OpenHIS packets follow CABLES separately.
  const node = actorNodes[ref] || (deviceNodes[ref] && deviceNodes[ref].node);
  if (!node) return {x: 50, y: 50};
  const box = q('stageInner').getBoundingClientRect();
  if (!box.width || !box.height) return {x: parseFloat(node.style.left) || 50, y: parseFloat(node.style.top) || 50};
  const spEl = node.querySelector('.sprite, .dsprite');
  const c = spEl ? spEl.getBoundingClientRect() : node.getBoundingClientRect();
  return {
    x: (c.left + c.width / 2 - box.left) / box.width * 100,
    y: (c.top - box.top + c.height * (where === 'head' ? 0 : 0.44)) / box.height * 100,
  };
}

function curvePct(h) {
  const A = pointPct(h.from, 'chest'), B = pointPct(h.to, 'chest');
  const pxDist = Math.hypot((B.x - A.x) * IMG_W / 100, (B.y - A.y) * IMG_H / 100);
  const liftPct = Math.min(82, pxDist * 0.2 + 16) / IMG_H * 100;
  return {A, B, C: {x: (A.x + B.x) / 2, y: Math.min(A.y, B.y) - liftPct}};
}

function drawTrail(h, settled, rippleTarget) {
  const svg = q('trail');
  svg.replaceChildren();
  svg.setAttribute('class', [h.tone || '', h.aiStyle || '', settled ? 'settled' : ''].filter(Boolean).join(' '));
  if (!h.hisCable && h.from && h.to && h.from !== h.to) {
    const {A, B, C} = curvePct(h);
    const ax = A.x / 100 * IMG_W, ay = A.y / 100 * IMG_H;
    const cx = C.x / 100 * IMG_W, cy = C.y / 100 * IMG_H;
    const bx = B.x / 100 * IMG_W, by = B.y / 100 * IMG_H;
    const d = `M${ax.toFixed(1)} ${ay.toFixed(1)} Q${cx.toFixed(1)} ${cy.toFixed(1)} ${bx.toFixed(1)} ${by.toFixed(1)}`;
    for (const cls of ['under', 'glow', 'line']) {
      const p = document.createElementNS(NS, 'path');
      p.setAttribute('d', d); p.setAttribute('class', cls); svg.append(p);
    }
    const startDot = document.createElementNS(NS, 'circle');
    startDot.setAttribute('cx', ax.toFixed(1)); startDot.setAttribute('cy', ay.toFixed(1)); startDot.setAttribute('r', '6'); startDot.setAttribute('class', 'origin');
    svg.append(startDot);
    const ang = Math.atan2(by - cy, bx - cx), L = 21;
    const pts = [[bx, by], [bx - L * Math.cos(ang - 0.4), by - L * Math.sin(ang - 0.4)], [bx - L * Math.cos(ang + 0.4), by - L * Math.sin(ang + 0.4)]];
    const head = document.createElementNS(NS, 'polygon');
    head.setAttribute('points', pts.map(p => p[0].toFixed(1) + ',' + p[1].toFixed(1)).join(' ')); head.setAttribute('class', 'head');
    svg.append(head);
    if (!isReducedMotion()) {
      const comet = document.createElementNS(NS, 'circle');
      comet.setAttribute('r', '5'); comet.setAttribute('class', 'comet');
      const motion = document.createElementNS(NS, 'animateMotion');
      motion.setAttribute('dur', '1.35s'); motion.setAttribute('repeatCount', 'indefinite'); motion.setAttribute('path', d);
      comet.append(motion); svg.append(comet);
    }
  }
  if (rippleTarget && !isReducedMotion()) {
    const rp = pointPct(rippleTarget, 'chest');
    const rx = rp.x / 100 * IMG_W, ry = rp.y / 100 * IMG_H;
    for (const cls of ['ripple', 'ripple r2']) {
      const ring = document.createElementNS(NS, 'circle');
      ring.setAttribute('cx', rx.toFixed(1)); ring.setAttribute('cy', ry.toFixed(1)); ring.setAttribute('r', '24'); ring.setAttribute('class', cls);
      svg.append(ring);
    }
  }
}

function animatePolyline(node, pts, durationMs) {
  const at = [0];
  for (let i = 1; i < pts.length; i++) at.push(at[i - 1] + dist(pts[i - 1], pts[i]));
  const total = at[at.length - 1] || 1;
  const frames = pts.map((p, i) => ({left: p[0].toFixed(2) + '%', top: p[1].toFixed(2) + '%', offset: at[i] / total}));
  node.style.left = pts[pts.length - 1][0].toFixed(2) + '%';
  node.style.top = pts[pts.length - 1][1].toFixed(2) + '%';
  const anim = node.animate(frames, {duration: Math.max(220, durationMs), easing: 'cubic-bezier(.35,.06,.28,1)'});
  running.push(anim);
  return anim.finished.catch(() => {});
}

function flyCurve(h) {
  const p = q('packet');
  p.textContent = h.chip || '·';
  p.className = 'packet ' + (h.tone || '');
  p.hidden = false;
  const {A, B, C} = curvePct(h), frames = [];
  for (let i = 0; i <= 16; i++) {
    const t = i / 16, u = 1 - t;
    frames.push({
      left: (u * u * A.x + 2 * u * t * C.x + t * t * B.x).toFixed(2) + '%',
      top: (u * u * A.y + 2 * u * t * C.y + t * t * B.y).toFixed(2) + '%',
    });
  }
  p.style.left = B.x.toFixed(2) + '%'; p.style.top = B.y.toFixed(2) + '%';
  const anim = p.animate(frames, {duration: FLY_MS / speed, easing: 'cubic-bezier(.4,.05,.3,1)'});
  running.push(anim);
  return anim.finished.then(() => {
    const out = p.animate([{scale: 1, opacity: 1}, {scale: 1.38, opacity: 0}], {duration: 280 / Math.sqrt(speed), easing: 'ease-out', fill: 'forwards'});
    running.push(out);
    return out.finished.then(() => { p.hidden = true; out.cancel(); });
  }).catch(() => {});
}

async function flyHisPacketAndReadback(F, e, h, myEpoch) {
  const ck = cableKeyFor(F, h.term);
  const pts = CABLES[ck];
  const forward = h.isReadFromHis ? pts.slice().reverse() : pts;
  const backward = pts.slice().reverse();
  highlightCable(F, h.term, 'write');
  const p = q('packet');
  p.textContent = h.chip;
  p.className = 'packet';
  p.hidden = false;
  await animatePolyline(p, forward, FLY_MS / speed);
  if (myEpoch !== epoch) return;
  p.hidden = true;
  if (e.verified) {
    highlightCable(F, h.term, 'return');
    const rb = q('readbackPulse');
    rb.textContent = '✓ 回读';
    rb.hidden = false;
    await animatePolyline(rb, backward, RETURN_MS / speed);
    if (myEpoch !== epoch) return;
    rb.hidden = true;
    updateTerminals(F, e.i, 'verified');
    playTone('his-ok');
  }
}

function showBubble(targetId, text, t) {
  const node = actorNodes[targetId] || (deviceNodes[targetId] && deviceNodes[targetId].node);
  if (!node) return;
  const b = q('bubble');
  b.textContent = text;
  b.className = 'bubble ' + (t || '');
  b.hidden = false;
  const box = q('stageInner').getBoundingClientRect();
  const head = pointPct(targetId, 'head');
  const tagEl = node.querySelector('.tag, .dtag');
  const tagH = tagEl && box.height && getComputedStyle(tagEl).visibility === 'visible'
    ? tagEl.getBoundingClientRect().height / box.height * 100 : 0;
  const bwPct = box.width ? b.getBoundingClientRect().width / box.width * 100 : 18;
  const bhPct = box.height ? b.getBoundingClientRect().height / box.height * 100 : 4;
  const x = Math.min(98.5 - bwPct / 2, Math.max(1.5 + bwPct / 2, head.x));
  const y = Math.max(bhPct + 1.4, head.y - tagH - 1.2);
  b.style.left = x.toFixed(2) + '%';
  b.style.top = y.toFixed(2) + '%';
  b.style.setProperty('--tail', Math.min(88, Math.max(12, 50 + (head.x - x) / Math.max(1, bwPct) * 100)).toFixed(1) + '%');
}

// Keep the action and people legible before placing the optional equipment labels.
function fitLabels() {
  const ward = q('ward');
  const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
  const taken = [...ward.querySelectorAll('.bubble, .rooms button, .actor .tag')]
    .filter(visible).map(n => n.getBoundingClientRect());
  const candidates = [...ward.querySelectorAll('.dtag, .tplate')].filter(visible)
    .map(n => [n, n.getBoundingClientRect()]);
  for (const [label, rect] of candidates) {
    if (taken.some(r => r.right + 3 > rect.left && rect.right + 3 > r.left &&
        r.bottom + 3 > rect.top && rect.bottom + 3 > r.top)) {
      label.classList.add('occluded');
    } else {
      taken.push(rect);
    }
  }
}

function setRoomGlow(room, t) {
  activeRoom = room;
  const g = q('roomglow');
  document.querySelectorAll('.rooms button').forEach(b => {
    const on = b.dataset.room === room;
    b.classList.toggle('lit', on);
    b.classList.toggle('warn', on && t === 'warn');
  });
  const pos = room && ROOM_GLOW[room];
  if (!pos) { g.classList.remove('on'); applyCamera(); return; }
  g.style.setProperty('--gx', pos.x + '%');
  g.style.setProperty('--gy', pos.y + '%');
  g.style.setProperty('--grx', pos.rx);
  g.style.setProperty('--gry', pos.ry);
  g.style.setProperty('--gc', t === 'warn' ? 'rgba(255,152,78,.3)' : t === 'ok' ? 'rgba(84,238,176,.28)' : 'rgba(94,218,245,.26)');
  g.classList.add('on');
  applyCamera();
}

function hideOverlays() {
  q('ward').querySelectorAll('.occluded').forEach(n => n.classList.remove('occluded'));
  q('bubble').hidden = true;
  q('packet').hidden = true;
  q('readbackPulse').hidden = true;
  q('trail').replaceChildren();
  if (cur) drawBaseCables(cur);
  overlay = null;
}

function roomForStep(F, e, h) {
  if (e.act === 'ed_encounter_closed') {
    if (F.disposition === 'admit') return 'admit';
    if (!F.hasDispense && F.disposition === 'discharge') return 'entrance';
  }
  if (e.act === 'dispense.read') return 'pharmacy';
  if (e.kind === 'his') {
    const tk = eventTerminal(F, e);
    if (tk === 'preconsult') return F.lv[0] === 3 ? 'consult' : 'triage';
    return (TERMINALS[tk] && TERMINALS[tk].room) || 'consult';
  }
  const actRole = effectiveActor(F, e);
  if (actRole === 'patient') return SPOT_ROOM[shownPatient] || 'consult';
  if (actRole === 'preconsult_ai') return F.lv[0] === 3 ? 'consult' : 'triage';
  if (actRole === 'scribe' || actRole === 'rx_ai' || actRole === 'doctor') return 'consult';
  if (actRole === 'pharmacist' || actRole === 'pharmacist_preparer') return 'pharmacy';
  if (actRole === 'cashier') return 'cashier';
  if (actRole === 'registrar') return 'registration';
  if (actRole === 'his') return 'his';
  return 'consult';
}

function showOverlay(F, k, instantVerify) {
  const e = F.es[k], h = handoff(F, e);
  h.tone = tone(e);
  const speaker = e.who === 'system' ? h.to : effectiveActor(F, e);
  const bubbleText = e.kind === 'his' ? h.chip : label(F, e);
  setRoomGlow(roomForStep(F, e, h), h.tone);

  const isHis = e.kind === 'his' || e.act === 'ed_encounter_closed';
  q('ward').classList.toggle('his-pulse', isHis);

  if (h.hisCable && instantVerify) {
    highlightCable(F, h.term, e.verified ? 'return' : 'write');
    updateTerminals(F, k, e.verified ? 'verified' : 'writing');
  }

  if (speaker) showBubble(speaker, bubbleText, h.tone);
  if (q('ward').classList.contains('detailed')) fitLabels();
  if (speaker && !isReducedMotion()) q('bubble').classList.add('pop');

  const rippleTarget = isHis ? 'his' : (isChange(e) ? speaker : null);
  if ((!h.hisCable && h.from && h.to && h.from !== h.to) || rippleTarget) {
    drawTrail(h, !!instantVerify, rippleTarget);
  }
  overlay = {k, h, rippleTarget};
  return h;
}

// ============================================================================
// 流程选择、阶段条、时间线、流程对照与角色时间轨
// ============================================================================
function levelText(F, s) {
  const st = F.stages[s] || STAGE_META[s] || {note: ''};
  return st.factor === undefined ? st.note : FACTORS[st.factor].key + F.lv[st.factor] + ' · ' + FACTORS[st.factor].full[F.lv[st.factor] - 1];
}

// Anchor a comparison to the same action and occurrence when possible.
// Relative stage position is only a fallback for workflows without that action.
function equivalentStep(fromFlow, fromIdx, toFlow) {
  const event = fromFlow.es[fromIdx], stage = event.stage;
  if (stage >= toFlow.stages.length) return toFlow.es.length - 1;
  const same = e => e.stage === stage && e.act === event.act && e.who === event.who;
  const occurrence = fromFlow.es.slice(0, fromIdx).filter(same).length;
  const candidates = toFlow.es.filter(same);
  if (candidates.length) return candidates[Math.min(occurrence, candidates.length - 1)].i;
  const span = f => (f.starts[stage + 1] ?? f.es.length) - f.starts[stage] - 1;
  const progress = (fromIdx - fromFlow.starts[stage]) / Math.max(1, span(fromFlow));
  return toFlow.starts[stage] + Math.round(progress * span(toFlow));
}

function buildFactors() {
  FACTORS.forEach((f, index) => {
    const row = el('label', 'factor'), select = el('select');
    select.setAttribute('aria-label', f.key + ' ' + f.name);
    f.short.forEach((name, i) => select.add(new Option(f.key + (i + 1) + '  ' + name, i + 1)));
    select.onchange = () => {
      const lv = cur.lv.slice();
      lv[index] = +select.value;
      const id = lv.map((level, i) => FACTORS[i].key + level).join('-');
      go(id, equivalentStep(cur, cursor, FLOWS[id]));
    };
    row.append(el('span', 'flabel', f.name), select);
    q('factors').append(row);
  });
}

function buildStepper(F) {
  const ol = q('stepper');
  ol.replaceChildren();
  F.stages.forEach((s, si) => {
    const a = F.starts[si], b = si + 1 < F.stages.length ? F.starts[si + 1] : F.es.length;
    const li = el('li');
    li.style.setProperty('--w', Math.max(2, b - a));
    const bt = el('button', null, s.name);
    bt.type = 'button';
    bt.title = s.name + '：' + levelText(F, si) + '（' + (b - a) + ' 步）';
    bt.onclick = () => { stopPlay(); render(a); };
    li.append(bt);
    ol.append(li);
  });
}

function buildTimeline(F) {
  const ol = q('timeline');
  ol.replaceChildren();
  let lastStage = -1;
  F.es.forEach((e, i) => {
    if (e.stage !== lastStage) {
      lastStage = e.stage;
      const st = F.stages[e.stage] || STAGE_META[e.stage] || {name: '阶段 ' + (e.stage + 1)};
      const heading = el('li', 'tl-stage', st.factor === undefined ? st.name : levelText(F, e.stage));
      ol.append(heading);
    }
    const li = el('li');
    li.dataset.step = i;
    const bt = el('button');
    bt.type = 'button';
    const dotCls = 'tl-dot ' + (isChange(e) ? 'warn' : 'kind-' + e.kind);
    const dot = el('span', dotCls);
    dot.style.setProperty('--rc', roleColor(effectiveActor(F, e)));
    const main = el('span', 'tl-main');
    main.append(el('span', 'tl-act', label(F, e)));
    main.append(el('span', 'tl-sub', roleName(effectiveActor(F, e))));
    const badge = el('span', 'tl-badge' + (isChange(e) ? ' warn' : e.verified ? ' verified' : ''));
    bt.title = '第 ' + (i + 1) + ' 步 · 日志 #' + e.seq;
    bt.append(dot, main, badge);
    bt.onclick = () => { stopPlay(); render(i); };
    li.append(bt);
    ol.append(li);
  });
}

function buildRail(F) {
  const rail = q('rail'), n = F.es.length;
  rail.replaceChildren();
  rail.style.setProperty('--n', n);
  const stops = F.stages.map((s, si) => {
    const a = F.starts[si], b = si + 1 < F.stages.length ? F.starts[si + 1] : n;
    return `${si % 2 ? 'var(--band-b)' : 'var(--band-a)'} ${a / n * 100}% ${b / n * 100}%`;
  });
  rail.style.setProperty('--bands', `linear-gradient(to right,${stops.join(',')})`);
  const head = el('div', 'stagehead'), heads = el('div', 'heads');
  F.stages.forEach((s, si) => {
    const a = F.starts[si], b = si + 1 < F.stages.length ? F.starts[si + 1] : n;
    const bt = el('button', null, s.name);
    bt.type = 'button';
    bt.style.gridColumn = (a + 1) + ' / ' + (b + 1);
    bt.title = s.name + '：跳到这一阶段开头';
    bt.onclick = () => { stopPlay(); render(a); scrollToPart('theater'); };
    heads.append(bt);
  });
  head.append(el('div', 'role', '阶段'), heads);
  rail.append(head);

  marks = new Array(n);
  const known = new Set(LANE_GROUPS.flatMap(g => g.roles));
  const extraRoles = [...new Set(F.es.map(e => e.who).filter(w => !known.has(w)))];
  const groups = extraRoles.length ? [...LANE_GROUPS, {label: '其他', roles: extraRoles}] : LANE_GROUPS;

  groups.forEach((group, gi) => group.roles.forEach((role, ri) => {
    if (!F.present.has(role)) return;
    const row = el('div', 'lane' + (gi && !ri ? ' groupstart' : ''));
    const track = el('div', 'track');
    row.style.setProperty('--rc', roleColor(role));
    F.es.forEach((e, i) => {
      // One marker per source event. Hospital operations have their own lane.
      if (e.who !== role) return;
      const m = el('button', 'mark ' + e.kind + (isChange(e) ? ' change' : ''));
      m.type = 'button';
      m.style.gridColumn = i + 1;
      m.title = '第 ' + (i + 1) + ' 步 · 日志 #' + e.seq + ' · ' + roleName(e.who) + ' · ' + label(F, e);
      m.setAttribute('aria-label', m.title);
      m.onclick = () => { stopPlay(); render(i); scrollToPart('theater'); };
      track.append(m);
      marks[i] = m;
    });
    const roleCell = el('div', 'role');
    const dot = el('i', 'rdot');
    dot.setAttribute('aria-hidden', 'true');
    roleCell.append(dot, roleName(role), el('span', 'rkind', group.label));
    row.append(roleCell, track);
    rail.append(row);
  }));
  const ph = el('div'); ph.id = 'playhead'; rail.append(ph);
}

function buildMatrix(compact = false) {
  const maxSteps = Math.max(1, ...IDS.map(id => FLOWS[id].es.length));
  const withReturn = IDS.filter(id => FLOWS[id].returns > 0).length;
  const withNoteBack = IDS.filter(id => FLOWS[id].noteBack > 0).length;
  const discharges = IDS.filter(id => FLOWS[id].disposition === 'discharge').length;
  const admissions = IDS.filter(id => FLOWS[id].disposition === 'admit').length;
  const unknown = IDS.length - discharges - admissions;
  if (!compact) {
    q('wfsummary').textContent = `离院 ${discharges} · 住院 ${admissions}` +
      (unknown ? ' · 未知 ' + unknown : '') + ` · 药师退回 ${withReturn} 组 · 病历退修 ${withNoteBack} 组`;
  }
  for (let a = 1; a <= 3; a++) {
    const card = el('article'), grid = el('div', compact ? 'tgroup' : 'mini');
    const heading = el('h3', null, 'A' + a + ' · ' + FACTORS[0].full[a - 1]);
    (compact ? grid : card).append(heading);
    grid.append(el('b'));
    for (let c = 1; c <= 3; c++) grid.append(el('b', null, 'C' + c + ' ' + FACTORS[2].short[c - 1]));
    for (let b = 1; b <= 3; b++) {
      grid.append(el('b', null, 'B' + b + (compact ? '' : ' ' + FACTORS[1].short[b - 1])));
      for (let c = 1; c <= 3; c++) {
        const id = `A${a}-B${b}-C${c}`, F = FLOWS[id];
        if (!F) { grid.append(el('span')); continue; }
        const dispMark = DISPOSITION[F.disposition] || '未知';
        const cls = compact ? 'tcell' + (F.returns ? ' ret' : '') : 'cell' + (F.returns ? ' multi' : '');
        const bt = el('button', cls, F.reviews + ' 轮' + (F.returns ? ' ↩' : '') + (F.noteBack ? ' ✎' : '') + ' ' + dispMark);
        bt.type = 'button';
        bt.dataset.flow = id;
        bt.style.setProperty('--pct', Math.max(22, Math.round(F.es.length / maxSteps * 100)) + '%');
        bt.title = `${id}（${DISPOSITION[F.disposition] || '未知'}）· 药审 ${F.reviews} 轮${F.returns ? '，药师退回 ' + F.returns + ' 次' : ''}${F.noteBack ? '，病历退修 ' + F.noteBack + ' 次' : ''} · 共 ${F.es.length} 步`;
        bt.setAttribute('aria-label', bt.title);
        bt.onclick = () => {
          const keepK = equivalentStep(cur, cursor, F);
          go(id, keepK);
          if (!compact || matchMedia('(max-width:900px)').matches) scrollToPart('theater');
        };
        grid.append(bt);
      }
    }
    card.append(grid);
    q(compact ? 'thumbgrid' : 'matrix').append(card);
  }
}

function href(F, stage) { return RAW.recordPage ? RAW.recordPage + '#flow/' + F.id + '/' + stage : ''; }

function setFlow(id) {
  stopPlay();
  cancelRunning();
  hideOverlays();
  cur = FLOWS[id] || FLOWS['A3-B3-C3'] || FLOWS[IDS[0]];
  const F = cur;
  q('flowname').textContent = F.id;
  const dispText = DISPOSITION[F.disposition] || '未记录';
  q('disppill').textContent = '去向：' + dispText;
  q('disppill').className = 'disppill ' + (F.disposition || '');
  q('railh').textContent = F.id + ' · ' + F.es.length + ' 步 · ' + dispText;
  q('full').href = href(F, 'registration');
  document.querySelectorAll('.factor select').forEach((select, i) => {
    select.value = F.lv[i];
    select.title = FACTORS[i].full[F.lv[i] - 1];
  });
  document.querySelectorAll('[data-flow]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.flow === F.id)));
  q('scrub').max = Math.max(0, F.es.length - 1);
  q('returned').disabled = !F.es.some(isReturn);
  q('closed').disabled = !F.es.some(e => e.act === 'ed_encounter_closed');
  buildStepper(F);
  buildTimeline(F);
  buildLedger(F);
  buildRail(F);
  drawBaseCables(F);
  placePatient(patientSpotAt(F, 0).pos);
}

function go(id, k) { setFlow(id); render(k); }

function showPrescriptionChange(event) {
  const box = q('rxchange');
  box.replaceChildren();
  box.hidden = !isReturn(event);
  if (box.hidden) return;
  const change = event.prescription_change;
  if (!change) { box.append(el('p', null, '此回放缺少两版签署药单的对照数据。')); return; }
  const version = change.from_version;
  box.append(el('h4', null, `退回后重签 · 第 ${version} 版 → 第 ${version + 1} 版`));
  if (!(change.added || []).length && !(change.removed || []).length) {
    box.append(el('p', null, '两版签署的药名相同。'));
    return;
  }
  const groups = el('dl');
  for (const [key, labelText] of [['added', '新增'], ['removed', '移除']]) {
    const names = change[key] || [];
    if (!names.length) continue;
    const list = el('ul');
    for (const name of names) list.append(el('li', null, name));
    const value = el('dd');
    value.append(list);
    groups.append(el('dt', key, labelText), value);
  }
  box.append(groups);
}

function avatarIdxFor(F, e) {
  const actRole = effectiveActor(F, e);
  if (SPRITE_CELLS[actRole] !== undefined) return {idx: SPRITE_CELLS[actRole], dev: false};
  if (actRole === 'preconsult_ai') return {idx: F.lv[0] === 1 ? SPRITE_CELLS.preconsult_off : SPRITE_CELLS.preconsult_on, dev: true};
  if (actRole === 'scribe') return {idx: F.lv[1] === 1 ? SPRITE_CELLS.scribe_off : SPRITE_CELLS.scribe_on, dev: true};
  if (actRole === 'rx_ai') return {idx: F.lv[2] === 1 ? SPRITE_CELLS.rx_off : SPRITE_CELLS.rx_on, dev: true};
  if (e.kind === 'his' || actRole === 'his') return {idx: SPRITE_CELLS.his_glow, dev: true};
  return null;
}

function accountText(e) {
  return (e.verified_account ? '核验账号 ' : '推断账号 ') + (eventAccount(e) || '未知');
}

function showHandoff(F, e, h) {
  const bar = q('handoff');
  const actor = effectiveActor(F, e);
  let from = h.from || actor, to = h.to;
  if (e.kind === 'runtime') {
    from = e.act === 'handoff.read' ? 'runtime' : actor;
    to = e.act === 'handoff.read' ? actor : 'runtime';
  }
  if (h.hisCable) {
    from = h.isReadFromHis ? 'his' : actor;
    to = h.isReadFromHis ? actor : 'his';
  }
  const dot = el('i');
  dot.style.setProperty('--rc', roleColor(from));
  bar.className = tone(e);
  bar.replaceChildren(dot, roleName(from));
  if (to && to !== from) bar.append(el('span', 'arrow', '→'), roleName(to));
  bar.append(el('span', 'route-action', label(F, e)));
}

function buildLedger(F) {
  const ledger = q('ledger');
  ledger.replaceChildren();
  for (const x of F.es) {
    if (x.kind !== 'his') continue;
    const row = el('li'), bt = el('button'), main = el('span', 'tl-main');
    row.dataset.step = x.i;
    bt.type = 'button';
    main.append(el('span', 'tl-act', label(F, x)), el('span', 'tl-sub', x.act + ' · ' + accountText(x)));
    bt.append(el('span', 'ic'), main, el('span', 'tl-badge', '#' + x.seq));
    bt.title = main.lastChild.textContent;
    bt.onclick = () => { stopPlay(); render(x.i); };
    row.append(bt);
    ledger.append(row);
  }
}

function syncPane() {
  const pane = document.querySelector('.pane:not([hidden])');
  const row = pane.querySelector('.now') || pane.querySelector('.done:last-child, .done:has(+ .todo)');
  if (!row || !pane.clientHeight) return;
  const top = row.offsetTop;
  if (top < pane.scrollTop || top + row.offsetHeight > pane.scrollTop + pane.clientHeight)
    pane.scrollTop = Math.max(0, top - pane.clientHeight * .35);
}

function positionPlayhead() {
  const m = marks[cursor], box = q('railbox');
  if (!m) return;
  const x = m.offsetLeft, lab = q('rail').querySelector('.role').offsetWidth;
  q('playhead').style.left = (x + m.offsetWidth / 2) + 'px';
  if (x + m.offsetWidth > box.scrollLeft + box.clientWidth - 8) box.scrollLeft = x + m.offsetWidth - box.clientWidth + 40;
  else if (x < box.scrollLeft + lab + 4) box.scrollLeft = Math.max(0, x - lab - 30);
}

function updateChrome(F, k) {
  const e = F.es[k], n = F.es.length, done = F.es.slice(0, k + 1), t = tone(e);
  const stObj = F.stages[e.stage] || STAGE_META[e.stage] || {key: 'registration', name: '就诊'};
  q('railcaption').textContent = '第 ' + (k + 1) + ' 步 · ' + roleName(effectiveActor(F, e)) + ' · ' + label(F, e);
  q('scrub').value = k;
  q('pos').textContent = (k + 1) + ' / ' + n;
  q('prev').disabled = q('restart').disabled = k === 0;
  q('next').disabled = k === n - 1;

  [...q('stepper').children].forEach((li, si) => {
    const a = F.starts[si], b = si + 1 < F.stages.length ? F.starts[si + 1] : n;
    li.className = si < e.stage ? 'done' : si === e.stage ? 'now' : '';
    li.firstChild.style.setProperty('--fill', si === e.stage ? ((k - a + 1) / Math.max(1, b - a) * 100) + '%' : '0%');
    if (si === e.stage) li.firstChild.setAttribute('aria-current', 'step');
    else li.firstChild.removeAttribute('aria-current');
  });

  const answers = done.filter(x => x.act === 'answer').length;
  const back = done.filter(x => x.act === 'note_returned_for_revision').length;
  const reviews = done.filter(x => x.act === 'review_medication_names').length;
  const returns = done.filter(isReturn).length;
  const his = done.filter(x => x.kind === 'his' && x.verified).length;
  const hud = q('hud');
  hud.replaceChildren();
  for (const [name, value, warn] of [
    ['作答', answers],
    ['退修', back, back > 0],
    ['审方', reviews, returns > 0],
    ['HIS 回读', his + '/' + F.hisTotal],
  ]) {
    hud.append(el('span', null, name), el('b', warn ? 'warn' : null, value));
  }

  const h = handoff(F, e), [pt, pc] = proof(e);
  showHandoff(F, e, h);
  const ticker = q('histicker');
  ticker.hidden = !['his', 'runtime'].includes(e.kind);
  ticker.textContent = e.kind === 'runtime' ? e.act + ' · 模拟器' : e.act + ' · ' + accountText(e);
  q('stepcard').scrollTop = 0;
  q('stepcard').className = 'card ' + t;
  q('stagechip').textContent = stObj.name;
  q('seq').textContent = '第 ' + (k + 1) + ' 步 · 日志 #' + e.seq;

  const avatar = q('roleavatar');
  const av = avatarIdxFor(F, e);
  if (av) {
    avatar.className = 'roleavatar' + (av.dev ? ' dev' : '');
    if (av.dev) avatar.style.setProperty('--idx', av.idx);
    else positionPerson(avatar, av.idx);
    avatar.style.setProperty('--rc', roleColor(effectiveActor(F, e)));
  } else {
    avatar.className = 'roleavatar sys';
    avatar.style.setProperty('--rc', ROLE_COLORS.system);
  }
  const titleRole = roleName(effectiveActor(F, e));
  q('title').textContent = titleRole + ' · ' + label(F, e);
  q('desc').textContent = h.desc;
  q('proof').textContent = pt;
  q('proof').className = 'proof ' + pc;
  showPrescriptionChange(e);
  q('source').href = href(F, stObj.key);

  for (const li of q('timeline').querySelectorAll('[data-step]')) {
    const i = +li.dataset.step, x = F.es[i];
    li.classList.toggle('now', i === k);
    li.classList.toggle('future', i > k);
    const symbol = i <= k && x.verified ? '✓ ' : isReturn(x) ? '↩ ' : '';
    li.querySelector('.tl-badge').textContent = symbol + String(i + 1).padStart(2, '0');
    li.firstChild.setAttribute('aria-current', i === k ? 'step' : 'false');
  }
  for (const row of q('ledger').children) {
    const i = +row.dataset.step;
    row.className = i < k ? 'done' : i === k ? 'now' : 'todo';
    row.querySelector('.ic').textContent = i > k ? '○' : F.es[i].verified ? '✓' : '?';
  }
  q('ledgercount').textContent = his + '/' + F.hisTotal;
  syncPane();

  // Sync Below-Fold Swimlane
  marks.forEach((m, i) => {
    if (!m) return;
    m.classList.toggle('future', i > k);
    m.setAttribute('aria-current', String(i === k));
  });
  q('rail').querySelectorAll('.heads button').forEach((b, si) => b.classList.toggle('now', si === e.stage));
  positionPlayhead();

  // Highlight active human roles
  for (const role of HUMAN_ROLES) actorNodes[role].classList.remove('active', 'peer');
  const speaker = effectiveActor(F, e);
  if (speaker && actorNodes[speaker]) actorNodes[speaker].classList.add('active');
  if (e.act === 'dispense.prepare') actorNodes.pharmacist_preparer.classList.add('peer');
  for (const r of [h.from, h.to]) if (r && actorNodes[r] && r !== speaker) actorNodes[r].classList.add('peer');

  // Update patient tag for disposition status
  const ps = patientSpotAt(F, k);
  actorNodes.patient.querySelector('.tag').textContent = ps.status ? '患者 · ' + ps.status : '患者';

  // Update devices and terminals
  updateDevices(F, k);
  updateTerminals(F, k, 'writing');

  try { history.replaceState(null, '', '#' + F.id + '/' + (k + 1)); } catch (err) { /* ignore file:// history limits */ }
}

async function render(k, opts = {}) {
  const F = cur, my = ++epoch;
  if (!F || !F.es.length) return;
  k = Math.max(0, Math.min(F.es.length - 1, k));
  cancelRunning();
  hideOverlays();
  cursor = k;
  const animate = !!opts.animate && !isReducedMotion();
  updateChrome(F, k);

  // Move ONLY the patient along corridors
  const ps = patientSpotAt(F, k);
  if (animate && shownPatient !== ps.pos) {
    await walkPatient(shownPatient, ps.pos);
    if (my !== epoch) return;
  } else {
    placePatient(ps.pos);
  }

  const e = F.es[k];
  const h = showOverlay(F, k, !animate);
  if (animate) {
    if (h.hisCable) {
      await flyHisPacketAndReadback(F, e, h, my);
      if (my !== epoch) return;
    } else if (h.from && h.to && h.from !== h.to) {
      playTone(isChange(e) ? 'warn' : 'step');
      await flyCurve(h);
      if (my !== epoch) return;
      q('trail').classList.add('settled');
    } else {
      playTone(isChange(e) ? 'warn' : 'step');
    }
  } else if (h.from && h.to && h.from !== h.to && !h.hisCable) {
    q('trail').classList.add('settled');
  }
}

function redraw() {
  if (!cur) return;
  const k = cursor;
  if (overlay && overlay.k === k && !running.some(a => a.playState === 'running')) {
    hideOverlays();
    showOverlay(cur, k, true);
    q('trail').classList.add('settled');
  }
}

// ============================================================================
// 播放控制与交互绑定
// ============================================================================
function setPlayLabel() {
  q('play').querySelector('span').textContent = playing ? '暂停' : '播放';
  q('play').querySelector('path').setAttribute('d', playing ? 'M5 4h5v16H5ZM14 4h5v16h-5Z' : 'M6 4 20 12 6 20Z');
  q('play').setAttribute('aria-pressed', String(playing));
}
function stopPlay() { playing = false; playToken++; setPlayLabel(); }
async function play() {
  if (playing || !cur) return;
  playing = true;
  const t = ++playToken;
  setPlayLabel();
  if (cursor >= cur.es.length - 1) {
    await render(0);
    await sleep(HOLD_MS / speed);
  }
  while (playing && t === playToken && cursor < cur.es.length - 1) {
    await render(cursor + 1, {animate: true});
    if (!playing || t !== playToken) return;
    await sleep(HOLD_MS / speed);
  }
  if (t === playToken) stopPlay();
}
function togglePlay() { if (playing) stopPlay(); else play(); }

function toggleTheme() {
  const dark = document.documentElement.dataset.theme !== 'dark';
  document.documentElement.dataset.theme = dark ? 'dark' : '';
  const button = q('themetoggle');
  button.setAttribute('aria-label', button.title = dark ? '切换至日间模式' : '切换至夜间模式');
  button.querySelector('path').setAttribute('d', dark
    ? 'M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0'
    : 'M21 14A9 9 0 0 1 10 3a9.1 9.1 0 1 0 11 11Z');
}
function toggleDrawer() {
  if (matchMedia('(max-width:900px)').matches) return;
  const closed = q('theater').classList.toggle('drawer-closed');
  const button = q('drawertoggle');
  button.setAttribute('aria-expanded', String(!closed));
  button.setAttribute('aria-label', button.title = closed ? '展开侧栏（I）' : '收起侧栏（I）');
  if (!closed) syncPane();
}
function toggleSound() {
  soundEnabled = !soundEnabled;
  q('soundtoggle').setAttribute('aria-pressed', String(soundEnabled));
  q('soundtoggle').title = soundEnabled ? '音效：开' : '音效：关';
  if (soundEnabled) playTone('his-ok');
}
function toggleMotion() {
  userReduceMotion = !userReduceMotion;
  syncMotionState();
  if (userReduceMotion) render(cursor);
  else redraw();
}

const tabs = [...document.querySelectorAll('.panel-tabs button')];
function selectTab(active) {
  for (const tab of tabs) {
    const selected = tab === active;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    q(tab.getAttribute('aria-controls')).hidden = !selected;
  }
  syncPane();
}
tabs.forEach((tab, i) => {
  tab.onclick = () => selectTab(tab);
  tab.onkeydown = ev => {
    const offset = ev.key === 'ArrowRight' ? 1 : ev.key === 'ArrowLeft' ? -1 : 0;
    if (!offset) return;
    ev.preventDefault();
    ev.stopPropagation();
    const next = tabs[(i + offset + tabs.length) % tabs.length];
    selectTab(next);
    next.focus();
  };
});
selectTab(tabs[0]);

function scrollToPart(id) {
  stopPlay();
  q(id).scrollIntoView({block: 'start', behavior: isReducedMotion() ? 'instant' : 'smooth'});
}
q('analysisToggle').onclick = () => scrollToPart('analysis');
q('backToReplay').onclick = () => scrollToPart('theater');
q('overview').onclick = () => scrollToPart('workflows');
q('annotations').onclick = () => {
  const detailed = q('ward').classList.toggle('detailed');
  q('annotations').setAttribute('aria-pressed', String(detailed));
  redraw();
};

q('play').onclick = togglePlay;
q('prev').onclick = () => { stopPlay(); render(cursor - 1); };
q('next').onclick = () => { stopPlay(); render(cursor + 1, {animate: true}); };
q('restart').onclick = () => { stopPlay(); render(0); };
q('scrub').oninput = () => { stopPlay(); render(+q('scrub').value); };
q('speed').onchange = () => { speed = +q('speed').value; };
q('camtoggle').onclick = toggleFollowCam;
q('resetcam').onclick = resetCamera;
q('themetoggle').onclick = toggleTheme;
q('drawertoggle').onclick = toggleDrawer;
q('soundtoggle').onclick = toggleSound;
q('motiontoggle').onclick = toggleMotion;
q('returned').onclick = () => {
  stopPlay();
  let idx = cur.es.findIndex((e, i) => i > cursor && isReturn(e));
  if (idx < 0) idx = cur.es.findIndex(isReturn);
  if (idx >= 0) render(idx);
};
q('closed').onclick = () => { stopPlay(); const idx = cur.es.findIndex(e => e.act === 'ed_encounter_closed'); if (idx >= 0) render(idx); };

document.querySelectorAll('.rooms button').forEach(btn => {
  btn.onclick = () => {
    const r = btn.dataset.room;
    manualCam.active = false;
    pinnedRoom = pinnedRoom === r ? null : r;
    if (pinnedRoom && followCam) {
      followCam = false;
      q('camtoggle').setAttribute('aria-pressed', 'false');
    }
    applyCamera();
  };
});

document.addEventListener('keydown', ev => {
  if (ev.altKey || ev.ctrlKey || ev.metaKey) return;
  const t = ev.target, field = t && t.closest && t.closest('input, select, textarea');
  if (ev.key === ' ' && !field && !(t && t.closest && t.closest('button, a, summary'))) {
    ev.preventDefault();
    togglePlay();
    return;
  }
  if (field) return;
  if (ev.key === 'ArrowRight') { ev.preventDefault(); stopPlay(); render(cursor + 1, {animate: true}); }
  else if (ev.key === 'ArrowLeft') { ev.preventDefault(); stopPlay(); render(cursor - 1); }
  else if (ev.key === 'Home') { ev.preventDefault(); stopPlay(); render(0); }
  else if (ev.key === 'End') { ev.preventDefault(); stopPlay(); render(cur.es.length - 1); }
  else if (ev.key === 'f' || ev.key === 'F') { ev.preventDefault(); toggleFollowCam(); }
  else if (ev.key === 'i' || ev.key === 'I') { ev.preventDefault(); toggleDrawer(); }
});

document.addEventListener('visibilitychange', () => { if (document.hidden) stopPlay(); });
new ResizeObserver(() => { redraw(); syncPane(); }).observe(q('stageFrame'));
new ResizeObserver(positionPlayhead).observe(q('railbox'));

function fromHash() {
  const parts = location.hash.slice(1).split('/');
  const r = parts[0], step = parts[1];
  const defaultFlow = FLOWS['A3-B3-C3'] ? 'A3-B3-C3' : (FLOWS['A3-B2-C1'] ? 'A3-B2-C1' : IDS[0]);
  const id = IDS.includes(r) ? r : defaultFlow;
  const wanted = IDS.includes(r) ? step : '1';
  setFlow(id);
  const F = cur;
  let k = 0;
  if (wanted === 'return') {
    const ri = F.es.findIndex(isReturn);
    k = ri >= 0 ? ri : 0;
  } else if (wanted === 'closed') {
    const ci = F.es.findIndex(e => e.act === 'ed_encounter_closed');
    k = ci >= 0 ? ci : 0;
  } else if (/^\d+$/.test(wanted || '')) {
    k = +wanted - 1;
  } else {
    const s = F.stages.findIndex(x => x.key === wanted);
    if (s >= 0) k = F.starts[s];
  }
  render(k);
}

q('full').hidden = q('source').hidden = !RAW.recordPage;
syncMotionState();
buildActors();
buildDevices();
buildTerminals();
buildFactors();
buildMatrix(true);
buildMatrix();
fromHash();
window.addEventListener('hashchange', fromHash);
