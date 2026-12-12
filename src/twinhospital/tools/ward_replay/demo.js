// Directly opening page.html uses this fictional walkthrough. Private exports omit this file entirely.
(() => {
  'use strict';
  const data = {flows: {}, disposition: {}, recordPage: null};
  function example(a, b, c) {
    const key = `A${a}-B${b}-C${c}`;
    const events = data.flows[key] = [];
    const add = (kind, who, act, extra) => events.push({seq: events.length + 1, kind, who, act, ...extra});
    const role = (who, act, decision) => add('role', who, act, decision ? {decision} : {});
    const his = act => add('his', 'his', act, {verified: true});
    const local = act => add('runtime', 'system', act, {verified: true});
    const interview = () => { role('doctor', 'ask'); role('patient', 'answer'); };
    // Exercise both destinations and a return without implying an effect of any factor.
    const returned = key === 'A3-B2-C1' || key === 'A3-B3-C3';
    const admit = key === 'A1-B1-C1';
    data.disposition[key] = admit ? 'admit' : 'discharge';
    his('registration.create');
    local('queue.enter');
    if (a !== 1) {
      add('marker', 'preconsult_ai', 'shared_intake_prepared', {shared: true});
      local('handoff.save');
    }
    role('doctor', 'read_opening_summary');
    his('encounter.begin_consultation');
    add('marker', 'his', 'ed_results_released', {wave: 'presentation'});
    if (a === 3) interview();
    if (a !== 1) {
      local('handoff.read');
      role('doctor', 'report_read');
    }
    interview();
    role('doctor', 'end_interview');
    add('marker', 'his', 'ed_results_released', {wave: 'reassessment'});
    role('doctor', 'record_diagnosis');
    his('consultation.save');
    if (b !== 1) role('doctor', b === 2 ? 'clinical_brief' : 'clinical_addendum');
    role(b === 1 ? 'doctor' : 'scribe', 'draft');
    his('note.save');
    role('doctor', 'finalize_note', 'accept');
    add('marker', 'doctor', 'soa_note_confirmed');
    if (c === 3) role('doctor', 'propose_medication_names');
    if (c !== 1) role('rx_ai', 'propose_medication_names');
    role('doctor', 'sign_medication_names');
    if (returned) {
      add('role', 'pharmacist', 'review_medication_names', {
        decision: 'return', prescription_change: {from_version: 1, added: ['示例药品乙'], removed: ['示例药品甲']},
      });
      role('doctor', 'sign_medication_names');
    }
    role('pharmacist', 'review_medication_names', 'approve');
    his('order.save');
    his('order.attest');
    his('encounter.record_disposition');
    his('note.revise');
    add('marker', 'his', 'soap_plan_written');
    his('note.attest');
    add('marker', 'his', 'ed_encounter_closed', {verified: true});
    if (!admit) ['charge.settle', 'dispense.prepare', 'dispense.issue', 'dispense.read'].forEach(his);
  }
  for (let a = 1; a <= 3; a++)
    for (let b = 1; b <= 3; b++)
      for (let c = 1; c <= 3; c++) example(a, b, c);
  document.getElementById('data').textContent = JSON.stringify(data);
  document.getElementById('demoBadge').hidden = false;
  document.title = 'TwinHospital · 虚构病例演示';
})();
