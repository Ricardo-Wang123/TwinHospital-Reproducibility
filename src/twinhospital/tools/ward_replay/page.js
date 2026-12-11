'use strict';
const RAW = JSON.parse(document.getElementById('data').textContent);
const q = id => document.getElementById(id);
const NS = 'http://www.w3.org/2000/svg';
const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
const sleep = ms => new Promise(r => setTimeout(r, ms));
function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }

const ROLES = {patient: '患者', doctor: '医生', pharmacist: '药师', preconsult_ai: '预问诊 AI', scribe: '文书 AI', rx_ai: '处方 AI', his: 'OpenHIS', system: '流程'};
const ROLE_COLORS = {patient: '#e59462', doctor: '#2fb8a6', pharmacist: '#9681dc', preconsult_ai: '#42c49e', scribe: '#529ee8', rx_ai: '#e6943c', his: '#2bb7d6', system: '#7a959c'};
const LANE_GROUPS = [['patient', 'doctor', 'pharmacist'], ['preconsult_ai', 'scribe', 'rx_ai'], ['his', 'system']];
const SPRITES = ['patient', 'doctor', 'pharmacist', 'preconsult_ai', 'scribe', 'rx_ai', 'his'];
const SPRITE_IDX = Object.fromEntries(SPRITES.map((r, i) => [r, i]));
const TOOLS = new Set(['preconsult_ai', 'scribe', 'rx_ai']);
const FACTORS = [
  {key: 'A', name: '问诊', short: ['直接', '诊前报告', '诊中报告'], full: ['医生直接问诊', '问诊前先读预问诊报告', '首轮追问后再读预问诊报告']},
  {key: 'B', name: '病历', short: ['自写', '摘要 AI', '对话 AI'], full: ['医生自己写 S/O/A', '医生口述摘要，文书 AI 成稿', '完整对话加医生补充，文书 AI 成稿']},
  {key: 'C', name: '开药', short: ['自开', 'AI 先拟', '医先拟'], full: ['医生独立开药', '处方 AI 先拟，医生决定', '医生先拟，处方 AI 给建议']},
];
const STAGES = [
  {key: 'registration', name: '挂号接诊', note: '挂号、排队、医生读开诊摘要'},
  {key: 'a', name: 'A 问诊', factor: 0},
  {key: 'b', name: 'B 病历', factor: 1},
  {key: 'c', name: 'C 开药', factor: 2},
  {key: 'p', name: '计划与闭环', note: '写 Plan、锁定病历、回读核验'},
];
const ACT = {
  answer: '回答', ask: '提问', summary: '写成预问诊报告', report_read: '阅读预问诊报告',
  clinical_brief: '口述病历摘要', clinical_addendum: '补充病历信息', draft: '起草 S/O/A', finalize_note: '审核病历草稿',
  assessment_complete: '记录诊断', end_interview: '结束问诊', sign_medication_names: '签署药单',
  propose_medication_names: '提出用药方案', review_medication_names: '审核药单', search_formulary: '检索药品目录',
  read_opening_summary: '阅读开诊摘要', request_available_sources: '查看可调阅资料',
  shared_intake_prepared: '预问诊报告就绪', ed_results_released: '检查结果可见', soa_note_confirmed: '确认 S/O/A',
  note_returned_for_revision: '退回病历修订', soap_plan_written: '按签署内容写成 Plan', ed_encounter_closed: '急诊闭环核验',
  'registration.create': '挂号建档', 'queue.enter': '进入候诊队列', 'encounter.begin_consultation': '开始接诊',
  'handoff.save': '保存预问诊报告', 'handoff.read': '读取预问诊报告', 'consultation.save': '保存诊断',
  'note.save': '保存病历草稿', 'note.revise': '保存病历修订', 'order.save': '保存医嘱', 'order.attest': '签署医嘱',
  'encounter.record_disposition': '记录去向', 'note.attest': '锁定病历',
};
const DECISION = {approve: '通过', return: '退回', accept: '接受', revise: '要求修改', reject: '拒绝', edit: '编辑', correct: '更正', finalize: '定稿'};
const DISPOSITION = {admit: '住院', discharge: '离院'};

// Feet positions on the floor picture, in percent of its width and height.
const SPOT = {
  door: [50, 92], lobby: [50, 75], hallW: [30, 70.5], triage: [24.2, 66], consultFront: [39.5, 63.5], stool: [37.5, 57],
  deskFront: [46.5, 62.5], desk: [45.2, 57.8], corridor: [56.5, 64], corridorUp: [56.5, 44], docDoor: [56.5, 32.5], docSeat: [61.8, 26],
  precon: [20.2, 54.8], scribeSeat: [54.6, 25.4], rxSpot: [66.8, 55.2], pharm: [73.4, 54.8], hisSpot: [89.8, 74.2], triageDesk: [16, 55],
};
const SPOT_ROOM = {
  door: 'entrance', lobby: 'entrance', hallW: 'triage', triage: 'triage', triageDesk: 'triage', precon: 'triage',
  consultFront: 'consult', stool: 'consult', deskFront: 'consult', desk: 'consult',
  corridor: 'consult', corridorUp: 'doc', docDoor: 'doc', docSeat: 'doc', scribeSeat: 'doc',
  rxSpot: 'pharmacy', pharm: 'pharmacy', hisSpot: 'his',
};
const ROOM_GLOW = {
  triage:   {x: 16.5, y: 56, rx: '15%', ry: '24%'},
  consult:  {x: 38.5, y: 46, rx: '15%', ry: '23%'},
  doc:      {x: 57.5, y: 20, rx: '16%', ry: '15%'},
  pharmacy: {x: 69.5, y: 47, rx: '14%', ry: '22%'},
  his:      {x: 89.5, y: 57, rx: '11%', ry: '23%'},
  entrance: {x: 50.0, y: 86, rx: '14%', ry: '13%'},
};
const EDGES = [['door', 'lobby'], ['lobby', 'hallW'], ['hallW', 'triage'], ['hallW', 'consultFront'], ['lobby', 'consultFront'], ['consultFront', 'stool'],
  ['consultFront', 'deskFront'], ['deskFront', 'desk'], ['deskFront', 'corridor'], ['lobby', 'corridor'], ['corridor', 'corridorUp'], ['corridorUp', 'docDoor'], ['docDoor', 'docSeat']];
const GRAPH = {};
for (const [a, b] of EDGES) { (GRAPH[a] ||= []).push(b); (GRAPH[b] ||= []).push(a); }
const FIXED = {pharmacist: 'pharm', preconsult_ai: 'precon', scribe: 'scribeSeat', rx_ai: 'rxSpot', his: 'hisSpot'};
const CLIP = {pharm: '28%', rxSpot: '20%', precon: '16%'};
const IMG_W = 1672, IMG_H = 941, WALK_PX_S = 760, FLY_MS = 620, HOLD_MS = 560, CAM_ZOOM = 1.44;

function isReturn(e) { return e.act === 'review_medication_names' && e.decision === 'return'; }
function isChange(e) { return isReturn(e) || e.decision === 'revise' || e.decision === 'reject' || e.act === 'note_returned_for_revision'; }
function tone(e) {
  if (isChange(e)) return 'warn';
  if (e.verified || ['approve', 'accept'].includes(e.decision) || e.act === 'soa_note_confirmed') return 'ok';
  return '';
}

function prepare(id, raw) {
  const lv = id.match(/^A(\d)-B(\d)-C(\d)$/).slice(1).map(Number);
  const es = raw.map((e, i) => Object.assign({}, e, {i, who: e.kind === 'marker' && e.who === 'his' ? 'system' : e.who}));
  const at = act => es.findIndex(e => e.act === act);
  const cut = [at('encounter.begin_consultation'), at('consultation.save'), at('soa_note_confirmed'), at('encounter.record_disposition')];
  if (!(cut[0] > 0 && cut[0] < cut[1] && cut[1] < cut[2] && cut[2] < cut[3])) throw new Error('stage order ' + id);
  let round = 0;
  for (const e of es) {
    const i = e.i;
    e.stage = i < cut[0] ? 0 : i <= cut[1] ? 1 : i <= cut[2] ? 2 : i <= cut[3] ? 3 : 4;
    if (e.act === 'sign_medication_names') round++;
    if (e.act === 'sign_medication_names' || e.act === 'review_medication_names') e.round = round;
  }
  const starts = [0, 1, 2, 3, 4].map(s => es.findIndex(e => e.stage === s));
  const present = new Set(es.map(e => e.who));
  const count = f => es.filter(f).length;
  return {
    id, lv, es, starts, present, disposition: RAW.disposition[id],
    hisTotal: count(e => e.kind === 'his'), reviews: count(e => e.act === 'review_medication_names'),
    returns: count(isReturn), noteBack: count(e => e.act === 'note_returned_for_revision'),
  };
}
const FLOWS = {};
for (const [id, raw] of Object.entries(RAW.flows)) FLOWS[id] = prepare(id, raw);
const IDS = Object.keys(FLOWS).sort();

function label(F, e) {
  if (e.act === 'note.revise' && e.stage === 4) return '写入 Plan';
  if (e.act === 'shared_intake_prepared') return e.shared ? '载入共享预问诊报告' : '预问诊报告就绪';
  if (e.act === 'propose_medication_names' && e.who === 'rx_ai') return F.lv[2] === 2 ? '先拟用药方案' : '给出用药建议';
  if (e.act === 'encounter.record_disposition' && F.disposition) return '记录去向 · ' + DISPOSITION[F.disposition];
  let s = ACT[e.act] || e.act;
  if (DECISION[e.decision]) s += ' · ' + DECISION[e.decision];
  if (e.wave) s += e.wave === 'reassessment' ? ' · 复评' : ' · 接诊时';
  return s;
}

// Who hands what to whom. Sources and targets are roles, or "spot:" places on the floor.
function handoff(F, e) {
  const has = r => F.present.has(r);
  const send = (from, to, chip, desc) => ({from, to, chip, desc});
  const self = (chip, desc) => ({from: e.who, to: e.who, chip, desc});
  switch (e.act) {
    case 'ask': return send(e.who, 'patient', '?', e.who === 'doctor' ? '医生向患者提问。' : '预问诊 AI 在候诊时向患者提问。');
    case 'answer': {
      const prior = F.es.slice(0, e.i).reverse().find(x => x.act === 'ask');
      const to = prior ? prior.who : (e.stage === 0 && has('preconsult_ai') ? 'preconsult_ai' : 'doctor');
      return send('patient', to, '答', '患者只能从已释放给自己的病史事实中选句作答。');
    }
    case 'summary': return self('报告', '预问诊 AI 把问答写成预问诊报告。');
    case 'shared_intake_prepared': return self('报告', e.shared ? '载入同一病例已保存的预问诊报告；A2、A3 各组读的是同一份。' : '本组生成预问诊报告；其余 A2、A3 组读取这一份。');
    case 'read_opening_summary': return self('摘要', '接诊前，医生阅读开诊摘要。');
    case 'request_available_sources': return self('目录', '医生查看此刻可以调阅的资料目录。');
    case 'report_read': return self('报告', F.lv[0] === 3 ? '首轮追问之后，医生阅读预问诊报告。' : '问诊之前，医生先读预问诊报告。');
    case 'end_interview': return self('结束', '医生结束问诊，复评检查结果随后可见。');
    case 'assessment_complete': return self('诊断', '医生独立记录诊断。');
    case 'clinical_brief': return send('doctor', 'scribe', '摘要', '医生把口述摘要交给文书 AI。');
    case 'clinical_addendum': return send('doctor', 'scribe', '补充', '医生把完整对话和自己的补充交给文书 AI。');
    case 'draft': return e.who === 'scribe' ? send('scribe', 'doctor', '草稿', '文书 AI 交回 S/O/A 草稿，由医生审核。') : self('草稿', '医生自己起草 S/O/A。');
    case 'finalize_note':
      if (e.decision === 'revise') return has('scribe') ? send('doctor', 'scribe', '改', '医生要求文书 AI 修改草稿。') : self('改', '医生决定修改自己的草稿。');
      return self('✓', '医生审核病历草稿。');
    case 'note_returned_for_revision': return has('scribe') ? send('doctor', 'scribe', '↩', '草稿退回修订。') : self('↩', '草稿退回医生修订。');
    case 'soa_note_confirmed': return self('✓', '医生确认 S、O、A 三部分，进入开药。');
    case 'search_formulary': return self('查', '按名称检索药品目录。');
    case 'propose_medication_names':
      return e.who === 'rx_ai'
        ? send('rx_ai', 'doctor', 'Rx', F.lv[2] === 2 ? '处方 AI 先拟用药方案，由医生决定。' : '处方 AI 对医生的方案给出建议。')
        : send('doctor', 'rx_ai', 'Rx', '医生先拟用药方案，交处方 AI 评阅。');
    case 'sign_medication_names': return send('doctor', 'pharmacist', '药单', '医生签署药名和去向，送药师审核。');
    case 'review_medication_names':
      return isReturn(e) ? send('pharmacist', 'doctor', '↩ 退回', '药师退回药单，医生重新处理后再次签署。') : send('pharmacist', 'doctor', '✓ 通过', '药师审核通过，医嘱随后写入 OpenHIS。');
    case 'ed_results_released':
      return {from: null, to: 'doctor', chip: '结果', desc: e.wave === 'reassessment' ? '问诊结束后，复评检查结果对医生可见。' : '接诊开始：分诊生命体征和首批检查结果对医生可见。'};
    case 'soap_plan_written': return {from: null, to: null, desc: '系统按医生签署的药名和去向写成 Plan，不再调用医生。'};
    case 'ed_encounter_closed': return {from: null, to: 'his', chip: '✓', desc: '闭环核验：锁定的病历、签署的药品和去向都已从 OpenHIS 回读确认。'};
  }
  if (e.kind === 'his') {
    const disp = F.disposition ? '（' + DISPOSITION[F.disposition] + '）' : '';
    const m = {
      'registration.create': ['spot:triageDesk', 'his', '挂号', '在 OpenHIS 建立患者档案和急诊就诊。'],
      'queue.enter': ['spot:triageDesk', 'his', '排队', '患者进入 OpenHIS 候诊队列。'],
      'encounter.begin_consultation': ['doctor', 'his', '接诊', '医生在 OpenHIS 开始接诊。'],
      'handoff.save': ['preconsult_ai', 'his', '报告', '预问诊报告写入 OpenHIS。'],
      'handoff.read': ['his', 'doctor', '报告', '医生从 OpenHIS 读取预问诊报告。'],
      'consultation.save': ['doctor', 'his', '诊断', '诊断写入 OpenHIS。'],
      'note.save': ['doctor', 'his', '病历', '病历草稿写入 OpenHIS。'],
      'note.revise': ['doctor', 'his', e.stage === 4 ? 'Plan' : '病历', e.stage === 4 ? '按签署内容生成的 Plan 写入病历。' : '病历修订写入 OpenHIS。'],
      'order.save': ['doctor', 'his', '医嘱', '药师通过后，医嘱写入 OpenHIS。'],
      'order.attest': ['doctor', 'his', '签署', '医生在 OpenHIS 签署医嘱。'],
      'encounter.record_disposition': ['doctor', 'his', '去向', '去向' + disp + '写入 OpenHIS。'],
      'note.attest': ['doctor', 'his', '锁定', '病历以医生账号锁定。'],
    }[e.act];
    if (m) return send(m[0], m[1], m[2], m[3]);
  }
  return {from: null, to: e.who === 'system' ? null : e.who, desc: '日志记录了这一动作。'};
}

function proof(F, e) {
  if (e.act === 'ed_encounter_closed') return ['✓ 闭环通过：病历、药品和去向均已回读', 'ok'];
  if (e.kind === 'his') return e.verified ? ['✓ 已从 OpenHIS 回读核验', 'ok'] : ['已收到操作回执', ''];
  if (e.act === 'sign_medication_names') return ['第 ' + e.round + ' 轮药单', ''];
  if (e.act === 'review_medication_names') return isReturn(e) ? ['↩ 第 ' + e.round + ' 轮药审：退回', 'warn'] : ['✓ 第 ' + e.round + ' 轮药审：通过', 'ok'];
  if (isChange(e)) return ['↩ 要求修改', 'warn'];
  return ['', ''];
}

function sceneAt(F, k) {
  let patient = 'door', left = false;
  for (let i = 0; i <= k; i++) {
    const e = F.es[i];
    if (patient === 'door' && !left && (e.act === 'registration.create' || e.who === 'patient' || (e.who === 'preconsult_ai' && e.act === 'ask'))) patient = 'triage';
    if (e.act === 'encounter.begin_consultation') patient = 'stool';
    if (e.act === 'ed_encounter_closed') { patient = 'door'; left = true; }
  }
  return {patient, doctor: F.es[k].stage === 2 ? 'docSeat' : 'desk', left};
}
function spotOf(scene, role) { return scene[role] || FIXED[role]; }

// ---- state -------------------------------------------------------------------------------------------------
let cur = null, cursor = 0, epoch = 0, running = [], shown = {}, playing = false, playToken = 0, speed = 1;
let marks = [], overlay = null, followCam = false, pinnedRoom = null, activeRoom = null;
let manualCam = {s: 1, x: 0, y: 0, active: false};
const actorNodes = {};

function buildActors() {
  SPRITES.forEach((role, idx) => {
    const b = el('button', 'actor'); b.type = 'button'; b.dataset.role = role;
    const tag = el('span', 'tag', ROLES[role]);
    const sprite = el('span', 'sprite');
    sprite.style.setProperty('--idx', idx);
    sprite.setAttribute('aria-hidden', 'true');
    const shadow = el('span', 'shadow');
    shadow.setAttribute('aria-hidden', 'true');
    b.append(tag, sprite, shadow);
    b.addEventListener('click', () => {
      stopPlay();
      const es = cur.es; let i = es.findIndex((e, k) => k > cursor && e.who === role);
      if (i < 0) i = es.findIndex(e => e.who === role);
      if (i >= 0) render(i);
    });
    q('actors').append(b); actorNodes[role] = b;
  });
}
function place(role, spot) {
  const n = actorNodes[role], p = SPOT[spot];
  n.style.left = p[0] + '%'; n.style.top = p[1] + '%';
  n.classList.toggle('clip', !!CLIP[spot]); if (CLIP[spot]) n.style.setProperty('--clip', CLIP[spot]);
  shown[role] = spot;
}
function dist(a, b) { return Math.hypot((a[0] - b[0]) * IMG_W / 100, (a[1] - b[1]) * IMG_H / 100); }
function route(a, b) {
  const d = {[a]: 0}, prev = {}, todo = new Set(Object.keys(GRAPH));
  while (todo.size) {
    let u = null; for (const n of todo) if (d[n] !== undefined && (u === null || d[n] < d[u])) u = n;
    if (u === null || u === b) break;
    todo.delete(u);
    for (const v of GRAPH[u]) { const w = d[u] + dist(SPOT[u], SPOT[v]); if (d[v] === undefined || w < d[v]) { d[v] = w; prev[v] = u; } }
  }
  if (d[b] === undefined) return [a, b];
  const out = [b]; while (out[0] !== a) out.unshift(prev[out[0]]);
  return out;
}
function walk(role, from, to) {
  const n = actorNodes[role], pts = route(from, to).map(s => SPOT[s]);
  const at = [0]; for (let i = 1; i < pts.length; i++) at.push(at[i - 1] + dist(pts[i - 1], pts[i]));
  const total = at[at.length - 1];
  place(role, to);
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
  for (const n of Object.values(actorNodes)) n.classList.remove('walking');
}

// Camera system: supports Director Follow, Room Pin, AND Free Wheel Zoom + Drag Pan.
function clampShift(s, v) { const lim = 50 * Math.max(0, 1 - 1 / s); return Math.max(-lim, Math.min(lim, v)); }
function setCamTransform(s, x, y) {
  const inner = q('stageInner');
  inner.style.setProperty('--cam-s', s.toFixed(3));
  inner.style.setProperty('--cam-x', clampShift(s, x).toFixed(2) + '%');
  inner.style.setProperty('--cam-y', clampShift(s, y).toFixed(2) + '%');
  q('resetcam').textContent = Math.round(s * 100) + '%';
}
function applyCamera() {
  document.querySelectorAll('.rooms button').forEach(b => b.classList.toggle('pinned', b.dataset.room === pinnedRoom));
  if (manualCam.active) {
    setCamTransform(manualCam.s, manualCam.x, manualCam.y);
    return;
  }
  const target = pinnedRoom || (followCam ? activeRoom : null);
  const pos = target && ROOM_GLOW[target];
  if (!pos) { setCamTransform(1, 0, 0); return; }
  setCamTransform(CAM_ZOOM, 50 - pos.x, 50 - pos.y);
}
function resetCamera() {
  manualCam = {s: 1, x: 0, y: 0, active: false};
  pinnedRoom = null;
  if (followCam) { followCam = false; q('camtoggle').setAttribute('aria-pressed', 'false'); q('camtoggle').textContent = '◎ 跟随镜头'; }
  applyCamera();
}

// Free Pan & Wheel Zoom on #ward
(function initPanZoom() {
  const ward = q('ward'), inner = q('stageInner');
  let drag = null;
  ward.addEventListener('wheel', ev => {
    if (!ev.ctrlKey && !ev.shiftKey && Math.abs(ev.deltaY) < 1) return;
    ev.preventDefault();
    const curS = manualCam.active ? manualCam.s : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-s')) || 1;
    const curX = manualCam.active ? manualCam.x : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-x')) || 0;
    const curY = manualCam.active ? manualCam.y : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-y')) || 0;
    const factor = ev.deltaY < 0 ? 1.14 : 1 / 1.14;
    const nextS = Math.max(1, Math.min(2.4, curS * factor));
    followCam = false; pinnedRoom = null;
    q('camtoggle').setAttribute('aria-pressed', 'false'); q('camtoggle').textContent = '◎ 跟随镜头';
    if (nextS <= 1.02) { manualCam = {s: 1, x: 0, y: 0, active: false}; applyCamera(); return; }
    manualCam = {s: nextS, x: clampShift(nextS, curX), y: clampShift(nextS, curY), active: true};
    applyCamera();
  }, {passive: false});
  ward.addEventListener('pointerdown', ev => {
    if (ev.button !== 0 || ev.target.closest('button, a')) return;
    const s = manualCam.active ? manualCam.s : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-s')) || 1;
    if (s <= 1.02) return;
    const x = manualCam.active ? manualCam.x : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-x')) || 0;
    const y = manualCam.active ? manualCam.y : parseFloat(getComputedStyle(inner).getPropertyValue('--cam-y')) || 0;
    drag = {id: ev.pointerId, sx: ev.clientX, sy: ev.clientY, x, y, s};
    ward.setPointerCapture(ev.pointerId);
    ward.classList.add('dragging'); inner.classList.add('dragging');
  });
  ward.addEventListener('pointermove', ev => {
    if (!drag || ev.pointerId !== drag.id) return;
    const frame = q('stageFrame').getBoundingClientRect();
    const dx = (ev.clientX - drag.sx) / (frame.width * drag.s) * 100;
    const dy = (ev.clientY - drag.sy) / (frame.height * drag.s) * 100;
    followCam = false; pinnedRoom = null;
    q('camtoggle').setAttribute('aria-pressed', 'false'); q('camtoggle').textContent = '◎ 跟随镜头';
    manualCam = {s: drag.s, x: clampShift(drag.s, drag.x + dx), y: clampShift(drag.s, drag.y + dy), active: true};
    applyCamera();
  });
  function endDrag(ev) {
    if (!drag || ev.pointerId !== drag.id) return;
    drag = null; ward.classList.remove('dragging'); inner.classList.remove('dragging');
  }
  ward.addEventListener('pointerup', endDrag);
  ward.addEventListener('pointercancel', endDrag);
  ward.addEventListener('dblclick', ev => { if (!ev.target.closest('button, a')) resetCamera(); });
})();

function pointPct(ref, where) {
  if (ref.startsWith('spot:')) { const p = SPOT[ref.slice(5)]; return {x: p[0], y: p[1]}; }
  const box = q('stageInner').getBoundingClientRect();
  const c = actorNodes[ref].querySelector('.sprite').getBoundingClientRect();
  const visible = CLIP[shown[ref]] ? .62 : 1;
  return {
    x: (c.left + c.width / 2 - box.left) / box.width * 100,
    y: (c.top - box.top + c.height * (where === 'head' ? 0 : .42 * visible)) / box.height * 100,
  };
}
function curvePct(h) {
  const A = pointPct(h.from, 'chest'), B = pointPct(h.to, 'chest');
  const pxDist = Math.hypot((B.x - A.x) * IMG_W / 100, (B.y - A.y) * IMG_H / 100);
  const liftPct = Math.min(96, pxDist * .22 + 20) / IMG_H * 100;
  return {A, B, C: {x: (A.x + B.x) / 2, y: Math.min(A.y, B.y) - liftPct}};
}
function drawTrail(h, settled, rippleRole) {
  const svg = q('trail'); svg.replaceChildren(); svg.setAttribute('class', (h.tone || '') + (settled ? ' settled' : ''));
  if (h.from && h.to && h.from !== h.to) {
    const {A, B, C} = curvePct(h);
    const ax = A.x / 100 * IMG_W, ay = A.y / 100 * IMG_H;
    const cx = C.x / 100 * IMG_W, cy = C.y / 100 * IMG_H;
    const bx = B.x / 100 * IMG_W, by = B.y / 100 * IMG_H;
    const d = `M${ax.toFixed(1)} ${ay.toFixed(1)} Q${cx.toFixed(1)} ${cy.toFixed(1)} ${bx.toFixed(1)} ${by.toFixed(1)}`;
    for (const cls of ['under', 'glow', 'line']) { const p = document.createElementNS(NS, 'path'); p.setAttribute('d', d); p.setAttribute('class', cls); svg.append(p); }
    const startDot = document.createElementNS(NS, 'circle');
    startDot.setAttribute('cx', ax.toFixed(1)); startDot.setAttribute('cy', ay.toFixed(1)); startDot.setAttribute('r', '7'); startDot.setAttribute('class', 'origin');
    svg.append(startDot);
    const ang = Math.atan2(by - cy, bx - cx), L = 24;
    const pts = [[bx, by], [bx - L * Math.cos(ang - .4), by - L * Math.sin(ang - .4)], [bx - L * Math.cos(ang + .4), by - L * Math.sin(ang + .4)]];
    const head = document.createElementNS(NS, 'polygon'); head.setAttribute('points', pts.map(p => p[0].toFixed(1) + ',' + p[1].toFixed(1)).join(' ')); head.setAttribute('class', 'head'); svg.append(head);
    if (!reduceMotion) {
      const comet = document.createElementNS(NS, 'circle');
      comet.setAttribute('r', '5.5'); comet.setAttribute('class', 'comet');
      const motion = document.createElementNS(NS, 'animateMotion');
      motion.setAttribute('dur', '1.45s'); motion.setAttribute('repeatCount', 'indefinite'); motion.setAttribute('path', d);
      comet.append(motion); svg.append(comet);
    }
  }
  if (rippleRole && !reduceMotion) {
    const rp = pointPct(rippleRole, 'chest');
    const rx = rp.x / 100 * IMG_W, ry = rp.y / 100 * IMG_H;
    for (const cls of ['ripple', 'ripple r2']) {
      const ring = document.createElementNS(NS, 'circle');
      ring.setAttribute('cx', rx.toFixed(1)); ring.setAttribute('cy', ry.toFixed(1)); ring.setAttribute('r', '26'); ring.setAttribute('class', cls);
      svg.append(ring);
    }
  }
}
function fly(h) {
  const p = q('packet'); p.textContent = h.chip || '·'; p.className = 'packet ' + (h.tone || ''); p.hidden = false;
  const {A, B, C} = curvePct(h), frames = [];
  for (let i = 0; i <= 18; i++) {
    const t = i / 18, u = 1 - t;
    frames.push({left: (u * u * A.x + 2 * u * t * C.x + t * t * B.x).toFixed(2) + '%', top: (u * u * A.y + 2 * u * t * C.y + t * t * B.y).toFixed(2) + '%'});
  }
  p.style.left = B.x.toFixed(2) + '%'; p.style.top = B.y.toFixed(2) + '%';
  const anim = p.animate(frames, {duration: FLY_MS / speed, easing: 'cubic-bezier(.4,.05,.3,1)'});
  running.push(anim);
  return anim.finished.then(() => {
    const out = p.animate([{scale: 1, opacity: 1}, {scale: 1.42, opacity: 0}], {duration: 340 / Math.sqrt(speed), easing: 'ease-out', fill: 'forwards'});
    running.push(out);
    return out.finished.then(() => { p.hidden = true; out.cancel(); });
  }).catch(() => {});
}
function showBubble(role, text, t) {
  const b = q('bubble'); b.textContent = text; b.className = 'bubble ' + (t || ''); b.hidden = false;
  const box = q('stageInner').getBoundingClientRect(), head = pointPct(role, 'head');
  const tagH = actorNodes[role].querySelector('.tag').getBoundingClientRect().height / box.height * 100;
  const bwPct = b.getBoundingClientRect().width / box.width * 100;
  const bhPct = b.getBoundingClientRect().height / box.height * 100;
  const x = Math.min(99 - bwPct / 2, Math.max(1 + bwPct / 2, head.x));
  const y = Math.max(bhPct + 1.4, head.y - tagH - 1.4);
  b.style.left = x.toFixed(2) + '%'; b.style.top = y.toFixed(2) + '%';
  b.style.setProperty('--tail', Math.min(88, Math.max(12, 50 + (head.x - x) / Math.max(1, bwPct) * 100)).toFixed(1) + '%');
  if (!reduceMotion) { b.classList.remove('pop'); void b.offsetWidth; b.classList.add('pop'); }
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
  g.style.setProperty('--gx', pos.x + '%'); g.style.setProperty('--gy', pos.y + '%');
  g.style.setProperty('--grx', pos.rx); g.style.setProperty('--gry', pos.ry);
  g.style.setProperty('--gc', t === 'warn' ? 'rgba(255,152,78,.3)' : t === 'ok' ? 'rgba(84,238,176,.28)' : 'rgba(94,218,245,.26)');
  g.classList.add('on');
  applyCamera();
}
function hideOverlays() { q('bubble').hidden = true; q('packet').hidden = true; q('histicker').hidden = true; q('trail').replaceChildren(); overlay = null; }

function showOverlay(F, k) {
  const e = F.es[k], h = handoff(F, e);
  h.tone = tone(e);
  const speaker = e.who === 'system' ? h.to : e.who;
  if (speaker) showBubble(speaker, label(F, e) + (e.kind === 'his' && e.verified ? ' ✓' : ''), h.tone);
  const activeSpot = speaker && shown[speaker] ? shown[speaker] : (h.to && shown[h.to]);
  setRoomGlow(activeSpot ? SPOT_ROOM[activeSpot] : null, h.tone);
  const isHis = e.kind === 'his' || e.act === 'ed_encounter_closed';
  q('ward').classList.toggle('his-pulse', isHis);
  const ticker = q('histicker');
  if (isHis) {
    ticker.textContent = e.act === 'ed_encounter_closed' ? '✓ OpenHIS 闭环回读通过' : '✓ OpenHIS · ' + e.act + ' · #' + e.seq;
    ticker.hidden = false;
  } else ticker.hidden = true;
  const rippleRole = isHis ? 'his' : (isChange(e) ? speaker : null);
  if ((h.from && h.to && h.from !== h.to) || rippleRole) drawTrail(h, false, rippleRole);
  overlay = {k, h, rippleRole};
  return h;
}

// ---- chrome -------------------------------------------------------------------------------------------------
function levelText(F, s) { const st = STAGES[s]; return st.factor === undefined ? st.note : FACTORS[st.factor].key + F.lv[st.factor] + ' · ' + FACTORS[st.factor].full[F.lv[st.factor] - 1]; }
function buildFactors() {
  FACTORS.forEach((f, fi) => {
    const row = el('div', 'factor'), seg = el('div', 'seg');
    seg.setAttribute('role', 'group'); seg.setAttribute('aria-label', f.key + ' ' + f.name);
    f.short.forEach((name, li) => {
      const b = el('button'); b.type = 'button'; b.dataset.f = fi; b.dataset.l = li + 1; b.title = f.key + (li + 1) + '：' + f.full[li];
      b.append(el('b', null, f.key + (li + 1)), name);
      b.onclick = () => { const lv = cur.lv.slice(); lv[fi] = li + 1; const id = `A${lv[0]}-B${lv[1]}-C${lv[2]}`; const st = cur.es[cursor].stage; go(id, FLOWS[id].starts[st]); };
      seg.append(b);
    });
    row.append(el('span', 'flabel', f.key), seg); q('factors').append(row);
  });
}
function buildStepper(F) {
  const ol = q('stepper'); ol.replaceChildren();
  STAGES.forEach((s, si) => {
    const a = F.starts[si], b = si < 4 ? F.starts[si + 1] : F.es.length;
    const li = el('li'); li.style.setProperty('--w', Math.max(2, b - a));
    const bt = el('button'); bt.type = 'button'; bt.title = s.name + '：' + levelText(F, si) + '（' + (b - a) + ' 步）';
    bt.append(s.name, el('small', null, levelText(F, si)));
    bt.onclick = () => { stopPlay(); render(a); };
    li.append(bt); ol.append(li);
  });
}
function buildRail(F) {
  const rail = q('rail'), n = F.es.length; rail.replaceChildren(); rail.style.setProperty('--n', n);
  const stops = STAGES.map((s, si) => { const a = F.starts[si], b = si < 4 ? F.starts[si + 1] : n; return `${si % 2 ? 'var(--band-b)' : 'var(--band-a)'} ${a / n * 100}% ${b / n * 100}%`; });
  rail.style.setProperty('--bands', `linear-gradient(to right,${stops.join(',')})`);
  const head = el('div', 'stagehead'), heads = el('div', 'heads');
  STAGES.forEach((s, si) => {
    const a = F.starts[si], b = si < 4 ? F.starts[si + 1] : n;
    const bt = el('button', null, s.name); bt.type = 'button'; bt.style.gridColumn = (a + 1) + ' / ' + (b + 1); bt.title = s.name + '：跳到这一阶段开头';
    bt.onclick = () => { stopPlay(); render(a); }; heads.append(bt);
  });
  head.append(el('div', 'role', '阶段'), heads); rail.append(head);
  marks = new Array(n);
  LANE_GROUPS.forEach((group, gi) => group.forEach((role, ri) => {
    const row = el('div', 'lane' + (gi && !ri ? ' groupstart' : '')), track = el('div', 'track');
    row.style.setProperty('--rc', ROLE_COLORS[role] || '#6f878d');
    F.es.forEach((e, i) => {
      if (e.who !== role) return;
      const m = el('button', 'mark ' + e.kind + (isChange(e) ? ' change' : '')); m.type = 'button'; m.style.gridColumn = i + 1;
      m.title = '第 ' + (i + 1) + ' 步 · 日志 #' + e.seq + ' · ' + ROLES[e.who] + ' · ' + label(F, e); m.setAttribute('aria-label', m.title);
      m.onclick = () => { stopPlay(); render(i); };
      track.append(m); marks[i] = m;
    });
    if (!track.childElementCount) { row.classList.add('empty'); track.append(el('span', 'none', TOOLS.has(role) ? '本组未使用这一 AI 工具' : '本组没有这类事件')); }
    const roleCell = el('div', 'role');
    const dot = el('i', 'rdot'); dot.setAttribute('aria-hidden', 'true');
    roleCell.append(dot, ROLES[role]);
    row.append(roleCell, track); rail.append(row);
  }));
  const ph = el('div'); ph.id = 'playhead'; rail.append(ph);
}
function buildMatrix() {
  const maxSteps = Math.max(...IDS.map(id => FLOWS[id].es.length));
  const withReturn = IDS.filter(id => FLOWS[id].returns > 0).length;
  const withNoteBack = IDS.filter(id => FLOWS[id].noteBack > 0).length;
  q('wfsummary').textContent = `27 / 27 闭环回读 · 药师退回 ${withReturn} 组 · 病历退修 ${withNoteBack} 组`;
  for (let a = 1; a <= 3; a++) {
    const card = el('article'), grid = el('div', 'mini');
    card.append(el('h3', null, 'A' + a + ' · ' + FACTORS[0].full[a - 1]));
    grid.append(el('b')); for (let c = 1; c <= 3; c++) grid.append(el('b', null, 'C' + c));
    for (let b = 1; b <= 3; b++) {
      grid.append(el('b', null, 'B' + b));
      for (let c = 1; c <= 3; c++) {
        const id = `A${a}-B${b}-C${c}`, F = FLOWS[id];
        const bt = el('button', 'cell' + (F.reviews > 1 ? ' multi' : ''), F.reviews + ' 轮' + (F.returns ? ' ↩' : '') + (F.noteBack ? ' ✎' : ''));
        bt.type = 'button'; bt.dataset.flow = id;
        bt.style.setProperty('--pct', Math.max(22, Math.round(F.es.length / maxSteps * 100)) + '%');
        bt.title = id + ' · 药审 ' + F.reviews + ' 轮' + (F.returns ? '，药师退回 ' + F.returns + ' 次' : '') + (F.noteBack ? '，病历退修 ' + F.noteBack + ' 次' : '') + ' · 共 ' + F.es.length + ' 步';
        bt.setAttribute('aria-label', bt.title);
        bt.onclick = () => { go(id, 0); q('theater').scrollIntoView({block: 'start', behavior: reduceMotion ? 'auto' : 'smooth'}); };
        grid.append(bt);
      }
    }
    card.append(grid); q('matrix').append(card);
  }
}
function href(F, stage) { return RAW.recordPage ? RAW.recordPage + '#flow/' + F.id + '/' + stage : ''; }

function setFlow(id) {
  stopPlay(); cancelRunning(); hideOverlays();
  cur = FLOWS[id] || FLOWS['A3-B2-C1']; const F = cur;
  q('flowname').textContent = F.id;
  q('runstat').textContent = F.es.length + ' 步 · OpenHIS ' + F.hisTotal + ' 项全回读 · 药审 ' + F.reviews + ' 轮' + (F.returns ? '（退回 ' + F.returns + '）' : '') + (F.disposition ? ' · ' + DISPOSITION[F.disposition] : '');
  q('full').href = href(F, 'registration');
  document.querySelectorAll('.seg button').forEach(b => b.setAttribute('aria-pressed', String(F.lv[+b.dataset.f] === +b.dataset.l)));
  document.querySelectorAll('[data-flow]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.flow === F.id)));
  q('scrub').max = F.es.length - 1; q('returned').disabled = !F.es.some(isReturn);
  for (const role of SPRITES) {
    const ghost = TOOLS.has(role) && !F.present.has(role), n = actorNodes[role];
    n.classList.toggle('ghost', ghost);
    n.querySelector('.tag').textContent = ROLES[role] + (ghost ? ' · 未用' : '');
    n.title = ghost ? '本组未使用' + ROLES[role] : '跳到' + ROLES[role] + '的下一项动作';
    n.setAttribute('aria-label', n.title);
  }
  buildStepper(F); buildRail(F);
  const scene = sceneAt(F, 0); for (const role of SPRITES) place(role, spotOf(scene, role));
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
  if (!change.added.length && !change.removed.length) { box.append(el('p', null, '两版签署的药名相同。')); return; }
  const groups = el('dl');
  for (const [key, labelText] of [['added', '新增'], ['removed', '移除']]) {
    const names = change[key];
    if (!names.length) continue;
    const list = el('ul');
    for (const name of names) list.append(el('li', null, name));
    const value = el('dd'); value.append(list);
    groups.append(el('dt', key, labelText), value);
  }
  box.append(groups);
}

function updateChrome(F, k, flash) {
  const e = F.es[k], n = F.es.length, done = F.es.slice(0, k + 1), t = tone(e);
  q('scrub').value = k; q('pos').textContent = (k + 1) + ' / ' + n;
  q('prev').disabled = q('restart').disabled = k === 0; q('next').disabled = k === n - 1;
  [...q('stepper').children].forEach((li, si) => {
    const a = F.starts[si], b = si < 4 ? F.starts[si + 1] : n;
    li.className = si < e.stage ? 'done' : si === e.stage ? 'now' : '';
    li.firstChild.style.setProperty('--fill', si === e.stage ? ((k - a + 1) / (b - a) * 100) + '%' : '0%');
    if (si === e.stage) li.firstChild.setAttribute('aria-current', 'step'); else li.firstChild.removeAttribute('aria-current');
  });
  const card = q('stagecard'); card.replaceChildren(el('small', null, '第 ' + (k + 1) + ' / ' + n + ' 步'), el('strong', null, STAGES[e.stage].name), el('span', null, levelText(F, e.stage)));
  if (e.who === 'system') card.append(el('em', null, '流程：' + label(F, e)));
  if (flash && !reduceMotion) { card.classList.remove('flash'); void card.offsetWidth; card.classList.add('flash'); }
  const answers = done.filter(x => x.act === 'answer').length, back = done.filter(x => x.act === 'note_returned_for_revision').length;
  const reviews = done.filter(x => x.act === 'review_medication_names').length, returns = done.filter(isReturn).length;
  const his = done.filter(x => x.kind === 'his' && x.verified).length;
  const hud = q('hud'); hud.replaceChildren();
  for (const [name, value, warn] of [['患者作答', answers + ' 次'], ['病历退修', back + ' 次', back > 0], ['药师审核', reviews + ' 轮' + (returns ? ' · 退回 ' + returns : ''), returns > 0], ['OpenHIS 回读', his + ' / ' + F.hisTotal]]) {
    hud.append(el('span', null, name), el('b', warn ? 'warn' : null, value));
  }
  const h = handoff(F, e), [pt, pc] = proof(F, e);
  q('stepcard').className = 'card ' + t;
  q('stagechip').textContent = STAGES[e.stage].name;
  q('seq').textContent = '第 ' + (k + 1) + ' / ' + n + ' 步 · #' + e.seq;
  const avatar = q('roleavatar');
  if (SPRITE_IDX[e.who] !== undefined) {
    avatar.className = 'roleavatar';
    avatar.style.setProperty('--idx', SPRITE_IDX[e.who]);
    avatar.style.setProperty('--rc', ROLE_COLORS[e.who] || '#45cbb9');
  } else {
    avatar.className = 'roleavatar sys';
    avatar.style.setProperty('--rc', ROLE_COLORS.system);
  }
  q('title').textContent = ROLES[e.who] + ' · ' + label(F, e);
  q('desc').textContent = h.desc;
  q('proof').textContent = pt; q('proof').className = 'proof ' + pc;
  showPrescriptionChange(e);
  q('source').href = href(F, STAGES[e.stage].key);
  const ledger = q('ledger'); ledger.replaceChildren(); let doneOps = 0, nowRow = null;
  for (const x of F.es) {
    if (x.kind !== 'his') continue;
    const state = x.i < k ? 'done' : x.i === k ? 'now' : 'todo'; if (x.i <= k) doneOps++;
    const li = el('li', state), bt = el('button'); bt.type = 'button';
    bt.append(el('span', 'ic', x.i <= k ? '✓' : '○'), el('span', null, label(F, x)), el('small', null, '#' + x.seq));
    bt.title = x.i <= k ? '已写入并回读核验' : '尚未发生'; bt.onclick = () => { stopPlay(); render(x.i); };
    li.append(bt); ledger.append(li);
    if (state !== 'todo') nowRow = li;
  }
  q('ledgercount').textContent = doneOps + ' / ' + F.hisTotal + ' 已回读';
  if (nowRow) { const r = nowRow.offsetTop; if (r < ledger.scrollTop || r > ledger.scrollTop + ledger.clientHeight - 24) ledger.scrollTop = r - ledger.clientHeight / 2; }
  marks.forEach((m, i) => { if (!m) return; m.classList.toggle('future', i > k); m.setAttribute('aria-current', String(i === k)); });
  q('rail').querySelectorAll('.heads button').forEach((b, si) => b.classList.toggle('now', si === e.stage));
  const m = marks[k], ph = q('playhead');
  if (m) {
    ph.style.left = (m.offsetLeft + m.offsetWidth / 2) + 'px';
    const box = q('railbox'), lab = 116, x = m.offsetLeft;
    if (x + m.offsetWidth > box.scrollLeft + box.clientWidth - 8) box.scrollLeft = x + m.offsetWidth - box.clientWidth + 40;
    else if (x < box.scrollLeft + lab + 4) box.scrollLeft = Math.max(0, x - lab - 30);
  }
  for (const role of SPRITES) actorNodes[role].classList.remove('active', 'peer');
  const speaker = e.who === 'system' ? h.to : e.who;
  if (speaker && actorNodes[speaker]) actorNodes[speaker].classList.add('active');
  for (const r of [h.from, h.to]) if (r && actorNodes[r] && r !== speaker) actorNodes[r].classList.add('peer');
  const scene = sceneAt(F, k);
  actorNodes.patient.querySelector('.tag').textContent = scene.left && F.disposition ? '患者 · ' + DISPOSITION[F.disposition] : '患者';
  try { history.replaceState(null, '', '#' + F.id + '/' + (k + 1)); } catch (err) { /* file pages may refuse */ }
}

async function render(k, opts = {}) {
  const F = cur, my = ++epoch;
  k = Math.max(0, Math.min(F.es.length - 1, k));
  cancelRunning(); hideOverlays();
  const prev = cursor; cursor = k;
  const animate = !!opts.animate && !reduceMotion;
  updateChrome(F, k, F.es[k].stage !== (F.es[prev] || {}).stage);
  const scene = sceneAt(F, k), walks = [];
  for (const role of SPRITES) {
    const to = spotOf(scene, role), from = shown[role];
    if (animate && from && from !== to && GRAPH[from] && GRAPH[to]) walks.push(walk(role, from, to)); else place(role, to);
  }
  if (walks.length) { await Promise.all(walks); if (my !== epoch) return; }
  const h = showOverlay(F, k);
  if (animate && h.from && h.to && h.from !== h.to) {
    await fly(h); if (my !== epoch) return;
    q('trail').classList.add('settled');
  } else if (h.from && h.to && h.from !== h.to) q('trail').classList.add('settled');
}
function redraw() { if (!cur) return; const k = cursor; if (overlay && overlay.k === k && !running.length) { hideOverlays(); showOverlay(cur, k); q('trail').classList.add('settled'); } }

function setPlayLabel() { q('play').textContent = playing ? '⏸ 暂停' : '▶ 播放'; q('play').setAttribute('aria-pressed', String(playing)); }
function stopPlay() { playing = false; playToken++; setPlayLabel(); }
async function play() {
  if (playing) return;
  playing = true; const t = ++playToken; setPlayLabel();
  if (cursor >= cur.es.length - 1) { await render(0); await sleep(HOLD_MS / speed); }
  while (playing && t === playToken && cursor < cur.es.length - 1) {
    await render(cursor + 1, {animate: true});
    if (!playing || t !== playToken) return;
    await sleep(HOLD_MS / speed);
  }
  if (t === playToken) stopPlay();
}
function togglePlay() { if (playing) stopPlay(); else play(); }
function toggleFollowCam() {
  followCam = !followCam;
  if (followCam) { pinnedRoom = null; manualCam.active = false; }
  q('camtoggle').setAttribute('aria-pressed', String(followCam));
  q('camtoggle').textContent = followCam ? '◎ 退出跟随' : '◎ 跟随镜头';
  applyCamera();
}
function toggleTheme() {
  const dark = document.documentElement.dataset.theme !== 'dark';
  document.documentElement.dataset.theme = dark ? 'dark' : '';
  q('themetoggle').setAttribute('aria-pressed', String(dark));
  q('themetoggle').textContent = dark ? '日间院区' : '夜班剧场';
}
function toggleDrawer() {
  const closed = q('theater').classList.toggle('drawer-closed');
  q('drawertoggle').setAttribute('aria-pressed', String(!closed));
  q('drawertoggle').textContent = closed ? '检视面板' : '收起面板';
  setTimeout(redraw, 360);
}
function toggleFullscreen() {
  const th = q('theater');
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  else if (th.requestFullscreen) th.requestFullscreen().catch(() => {});
}
document.addEventListener('fullscreenchange', () => {
  const on = !!document.fullscreenElement;
  q('fstoggle').setAttribute('aria-pressed', String(on));
  q('fstoggle').textContent = on ? '退出全屏' : '全屏';
  setTimeout(redraw, 120);
});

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
q('fstoggle').onclick = toggleFullscreen;
q('returned').onclick = () => { stopPlay(); render(cur.es.findIndex(isReturn)); };
q('closed').onclick = () => { stopPlay(); render(cur.es.findIndex(e => e.act === 'ed_encounter_closed')); };
document.querySelectorAll('.rooms button').forEach(btn => {
  btn.onclick = () => {
    const r = btn.dataset.room;
    manualCam.active = false;
    pinnedRoom = pinnedRoom === r ? null : r;
    if (pinnedRoom && followCam) {
      followCam = false;
      q('camtoggle').setAttribute('aria-pressed', 'false');
      q('camtoggle').textContent = '◎ 跟随镜头';
    }
    applyCamera();
  };
});
document.addEventListener('keydown', ev => {
  if (ev.altKey || ev.ctrlKey || ev.metaKey) return;
  const t = ev.target, field = t.closest && t.closest('input, select, textarea');
  if (ev.key === ' ' && !field && !(t.closest && t.closest('button, a, summary'))) { ev.preventDefault(); togglePlay(); return; }
  if (field) return;
  if (ev.key === 'ArrowRight') { ev.preventDefault(); stopPlay(); render(cursor + 1, {animate: true}); }
  else if (ev.key === 'ArrowLeft') { ev.preventDefault(); stopPlay(); render(cursor - 1); }
  else if (ev.key === 'Home') { ev.preventDefault(); stopPlay(); render(0); }
  else if (ev.key === 'End') { ev.preventDefault(); stopPlay(); render(cur.es.length - 1); }
  else if (ev.key === 'f' || ev.key === 'F') { ev.preventDefault(); toggleFollowCam(); }
  else if (ev.key === 'i' || ev.key === 'I') { ev.preventDefault(); toggleDrawer(); }
  else if (ev.key === 'z' || ev.key === 'Z') { ev.preventDefault(); toggleFullscreen(); }
});
document.addEventListener('visibilitychange', () => { if (document.hidden) stopPlay(); });
new ResizeObserver(() => redraw()).observe(q('stageFrame'));

function fromHash() {
  const [r, step] = decodeURIComponent(location.hash.slice(1)).split('/');
  const id = FLOWS[r] ? r : 'A3-B2-C1', wanted = FLOWS[r] ? step : 'return';
  setFlow(id); const F = cur;
  let k = 0;
  if (wanted === 'return') k = Math.max(0, F.es.findIndex(isReturn));
  else if (wanted === 'closed') k = F.es.findIndex(e => e.act === 'ed_encounter_closed');
  else if (/^\d+$/.test(wanted || '')) k = +wanted - 1;
  else { const s = STAGES.findIndex(x => x.key === wanted); if (s >= 0) k = F.starts[s]; }
  render(k);
}
q('full').hidden = q('source').hidden = !RAW.recordPage;
buildActors(); buildFactors(); buildMatrix(); fromHash();
window.addEventListener('hashchange', fromHash);
