// Run:  node --test focus/tests/cr3.test.cjs
// CR3 (Bilal, 14 Dec 2026): re-opened checks, and check cards that count as things to
// put right. Without the server's new fields, everything is exactly as before.
const test = require('node:test');
const assert = require('node:assert/strict');
const M = require('../model.js');

const stageMsg = (extra) => Object.assign({
  type: 'compliance_alert', missing_items: [], covered_ids: [], stage: 'AFF',
  sections: [{ key: 'INC', label: 'Income', done: 2, total: 3, current: false },
             { key: 'AFF', label: 'Affordability', done: 1, total: 3, current: true }],
  section_checks: [
    { id: 'dr.aff_confirmed', label: 'DI given and affordability asked', done: false, parts: [] },
    { id: 'dr.aff_change', label: 'Want to change anything', done: false, parts: [] },
    { id: 'dr.aff_done', label: 'Something done', done: true, parts: [] }],
  still_to_do: [], open_criticals: [{ id: 'dr.inc_other', label: 'Other income asked', section_label: 'Income' }],
  warnings: [],
  trigger_actions: [{ id: 'q17.x', label: 'A card', severity: 'critical', message: 'Put it right', occurrence: 1 }]
}, extra || {});

const RE = { id: 'dr.aff_confirmed', label: 'DI given and affordability asked', section: 'AFF', at: 1430,
  why: 'Re-opened: the DI changed from £205 to £185.', quote: 'the gas has gone up', who: 'customer', done: false };

test('without the new fields nothing changes: no re-opened cards, checks never counted', () => {
  const m = M.newCall();
  M.applyMessage(m, stageMsg(), 0, 10);
  assert.deepEqual(m.reopened, []);
  assert.equal(m.countsChecks, false);
  const items = M.attention(m);
  assert.deepEqual(items.map((i) => i.kind), ['critical', 'missed', 'next']);
  assert.equal(M.fixCount(items, m.countsChecks), 1, 'only the correction card');
  assert.equal(items[2].row.id, 'dr.aff_confirmed', 'the first open check is the next thing to say');
});

test('a re-opened check is its own card, after the corrections, and nowhere else', () => {
  const m = M.newCall();
  M.applyMessage(m, stageMsg({ reopened: [RE], open_criticals: [{ id: 'dr.aff_confirmed', label: 'x' },
                                                                  { id: 'dr.inc_other', label: 'Other income asked' }] }), 0, 10);
  const items = M.attention(m);
  assert.deepEqual(items.map((i) => i.kind), ['critical', 'reopened', 'missed', 'next']);
  assert.equal(items[1].row.why, RE.why);
  assert.equal(items.filter((i) => i.row && i.row.id === 'dr.aff_confirmed').length, 1, 'never twice');
  assert.equal(items[3].row.id, 'dr.aff_change', 'not the next thing to say either');
});

test('newest re-open first; one ticked again is gone', () => {
  const m = M.newCall();
  M.applyMessage(m, stageMsg({ trigger_actions: [], reopened: [
    Object.assign({}, RE, { id: 'a', label: 'A', at: 100 }),
    Object.assign({}, RE, { id: 'b', label: 'B', at: 300 }),
    Object.assign({}, RE, { id: 'c', label: 'C', at: 200, done: true })] }), 0, 10);
  assert.deepEqual(M.attention(m).filter((i) => i.kind === 'reopened').map((i) => i.row.id), ['b', 'a']);
});

test('things to put right: a re-opened check always; a check card only when the server says so', () => {
  const m = M.newCall();
  M.applyMessage(m, stageMsg({ reopened: [RE] }), 0, 10);
  assert.equal(M.fixCount(M.attention(m), m.countsChecks), 2, 'the card and the re-opened check');
  M.applyMessage(m, stageMsg({ reopened: [RE], counts_checks: true }), 0, 11);
  assert.equal(m.countsChecks, true);
  assert.equal(M.fixCount(M.attention(m), m.countsChecks), 3, '... and the check card (Drafters)');
  assert.equal(M.fixCount(M.attention(m)), 2, 'never without the flag');
});

test('the checklist marks a re-opened row and never makes it "say next"', () => {
  const m = M.newCall();
  M.applyMessage(m, stageMsg({ reopened: [RE] }), 0, 10);
  const c = M.checklist(m);
  const row = c.rows.find((x) => x.row.id === 'dr.aff_confirmed');
  assert.equal(row.reopened.why, RE.why);
  assert.equal(row.now, false);
  assert.equal(c.rows.find((x) => x.row.id === 'dr.aff_change').now, true);
});

test('a good-job message without stage fields keeps the re-opened cards', () => {
  const m = M.newCall();
  M.applyMessage(m, stageMsg({ reopened: [RE], counts_checks: true }), 0, 10);
  M.applyMessage(m, { type: 'compliance_alert', missing_items: [], covered_ids: [], praise: [{ id: 'x' }] }, 0, 11);
  assert.equal(m.reopened.length, 1);
  assert.equal(m.countsChecks, true);
});
