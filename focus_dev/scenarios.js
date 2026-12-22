/* Scenarios for the Focus panel, in the server's real message shapes
 * (live_rulebook_call.py _send_state / _check_row, q17_handling card rows,
 * crisis.py, ie_panel.py, server.py session_summary). Sample wording only -
 * no customer data. Used by harness.html for screenshots and by the Qt
 * screenshot script, so both draw exactly the same states. */
(function (root) {
  'use strict';
  var SECTIONS = ['Onboarding', 'Creditor Check', 'Fact Find', 'Vulnerability', 'Assets', 'Income', 'Expenditure',
    'Affordability', 'Solutions', 'IVA Explained', 'Fees', 'Questions', 'Next Steps', 'Summary', 'Close'];
  function sections(cur) {
    return SECTIONS.map(function (l, i) {
      return { key: l.toUpperCase().replace(/ /g, '_'), label: l, done: i < cur ? 4 : (i === cur ? 2 : 0), total: 4, current: i === cur };
    });
  }
  var BASE_STATE = {
    phase: 'idle', signedOut: false, login: { busy: false, error: '', info: '', forgotBusy: false },
    user: { name: 'Sam Advisor', email: 'sam.advisor@example.co.uk', dept: 'SFM' }, company: 'The Insolvency Group',
    recording: false, hideLocked: false, paused: false, elapsed: 0, callSeq: 0, ref: '', livePipeline: true, hideFields: false,
    shift: { calls: 11, avg: '84%', flags: 3 }, micGate: false,
    mics: ['Headset Microphone (Jabra Evolve2 30)', 'Microphone Array (Realtek Audio)'], micIndex: 0,
    spks: ['Headset Earphone (Jabra Evolve2 30) [Loopback]', 'Speakers (Realtek Audio) [Loopback]'], spkIndex: 0,
    apiBase: 'https://flow.example:8001', wsUrl: 'ws://192.168.0.10:8765', version: '2.9.57', dock: 'right'
  };
  function st(extra) { return { kind: 'state', data: Object.assign({}, BASE_STATE, extra) }; }
  function live(extra) { return st(Object.assign({ phase: 'live', recording: true, hideLocked: true, callSeq: 1, ref: 'REF-48213', elapsed: 755 }, extra || {})); }

  var INCOME_CHECKS = [
    { id: 'inc.pay', label: 'Take-home pay asked', done: true, severity: 'high', evidence: 'What comes into your account each month after tax?', prompt: null, missing_parts: [], parts: [], urgent: false, urgent_reason: null, section_label: 'Income' },
    { id: 'inc.slip', label: 'Payslip requested', done: true, severity: 'normal', evidence: 'Could you send over your latest payslip?', prompt: null, missing_parts: [], parts: [], urgent: false, urgent_reason: null, section_label: 'Income' },
    { id: 'inc.all', label: 'Ask about every source of household income', done: false, severity: 'high', evidence: null,
      prompt: 'Ask about every source of income in the household.', missing_parts: ['Partner’s take-home pay', 'Any other money coming in'],
      parts: [{ text: 'Partner’s take-home pay', done: false, na: false, why: null, evidence: null },
              { text: 'Child Benefit and any tax credits', done: true, na: false, why: null, evidence: 'and you get Child Benefit' },
              { text: 'Any other money coming in', done: false, na: false, why: null, evidence: null }],
      urgent: false, urgent_reason: null, section_label: 'Income' },
    { id: 'inc.freq', label: 'Confirm how often each amount is paid', done: false, severity: 'normal', evidence: null, prompt: 'Confirm whether each amount is weekly, four-weekly or monthly.', missing_parts: [], parts: [], urgent: false, urgent_reason: null, section_label: 'Income' },
    { id: 'inc.evid', label: 'Ask for evidence of benefits', done: false, severity: 'normal', evidence: null, prompt: 'Ask for a benefit award letter or statement.', missing_parts: [], parts: [], urgent: false, urgent_reason: null, section_label: 'Income' }
  ];
  var WARNINGS = [
    { id: 'w1', severity: 'critical', text: 'Don’t suggest a figure before the client gives one.' },
    { id: 'w2', severity: 'high', text: 'Don’t quote guideline amounts as targets.' },
    { id: 'w3', severity: 'high', text: 'Don’t move money between categories to make it fit.' },
    { id: 'w4', severity: 'high', text: 'Don’t say what the IVA payment “needs” to be.' }
  ];
  var STILL = [
    { id: 'cc.spend', label: 'Ask about recent spending on credit', section_label: 'Creditor Check', severity: 'high', prompt: 'Ask about any credit taken in the last 6 months.', missing_parts: [] },
    { id: 'ff.events', label: 'Recent life events', section_label: 'Fact Find', severity: 'normal', prompt: null, missing_parts: ['Job change', 'Illness', 'Bereavement'] }
  ];
  function stage(extra) {
    return { kind: 'msg', data: Object.assign({ type: 'compliance_alert', missing_items: [], covered_ids: ['inc.pay', 'inc.slip'], audio_ts: 750.2,
      stage: 'INCOME', score: { covered: 12, total: 40, earned: 12, fraction: 0.3 }, sections: sections(5),
      section_checks: INCOME_CHECKS, still_to_do: STILL, open_criticals: [], warnings: WARNINGS, crisis_resolved: false,
      trigger_actions: [], alert: null }, extra || {}) };
  }
  var CARD_AFFORD = { id: 'Q17.AFFORD_STEER', label: 'Affordability steering', severity: 'critical',
    message: 'You suggested a food figure before the client gave their own.',
    action: 'Withdraw the figure and ask the client for their own.',
    script: '“Sorry, I shouldn’t have suggested that. What do you actually spend on food and housekeeping each month?”',
    coaching_only: false, timing: 'immediate', recovery_mode: 'script', route: null, route_name: null, resolution: '', must_not_clear: [],
    alternatives: ['“Just to check I’ve got it right, you said around £300 a month. Is that correct?”'], filled: {}, generic: [],
    quote: 'shall we put 320 for food', breach_context: '', about: 'food', occurrence: 1 };
  var CARD_CTAX = { id: 'Q17.UNRESOLVED_AMOUNTS', label: 'Council tax: two amounts', severity: 'high',
    message: 'The client gave two amounts for council tax, £120 and £135. Settle which one is right.',
    action: 'Ask the client which amount is the monthly one.',
    script: '“I’ve heard £120 and £135 for council tax. Which is the monthly amount?”',
    coaching_only: false, alternatives: [], occurrence: 1, quote: '', about: 'council tax' };
  var CARD_GUIDE = { id: 'Q17.GUIDELINE_SAID', label: 'Guideline figure said aloud', severity: 'high',
    message: 'A guideline amount was quoted to the client as a target.', action: '', script: null,
    coaching_only: true, auto_clear_seconds: 60, alternatives: [], occurrence: 1, quote: '', about: '' };
  // 2.9.58: the I&E panel's clarification popup, exactly as
  // live_rulebook_call._prompt_rows sends it - a card with its own title.
  var CARD_POPUP = { id: 'ie.prompt.income.Income.Wages', title: 'Income clarification required', label: 'Income clarification required',
    severity: 'high', message: 'The customer mentioned wages of £1,840, but whether this is weekly or monthly still needs confirming. Clarify the correct amount, frequency and whether this is household income or already included elsewhere. Do not include, exclude or duplicate it based on an assumption.',
    action: null, script: null, coaching_only: false, occurrence: 1, about: 'Wages', source: 'panel' };
  var CARD_POPUP_LONG = { id: 'ie.prompt.payer.Expenditure.Rent', title: 'Household expenditure needs confirming', label: 'Household expenditure needs confirming',
    severity: 'high', message: 'The customer indicated that someone else pays or reimburses some of rent. Clarify what amount the household actually pays before including or excluding it.',
    action: null, script: null, coaching_only: false, occurrence: 1, about: 'Rent', source: 'panel' };
  // 2.9.60: a popup carrying why it opened and the customer's words (Faseeh, 20 Oct).
  var CARD_POPUP_SAID = { id: 'ie.prompt.income.earnings.other_earnings', title: 'Income clarification required', label: 'Income clarification required',
    severity: 'high', message: 'The customer mentioned other earnings of £1,000 or £1,500, but which amount is right still needs confirming. Clarify the correct amount, frequency and whether this is household income or already included elsewhere. Do not include, exclude or duplicate it based on an assumption.',
    action: null, script: null, coaching_only: false, occurrence: 1, about: 'other_earnings', source: 'panel',
    quote: 'maybe 1000 or 1500 from the business', why: 'Two figures, not settled: £1,000 or £1,500' };
  var CRISIS = { type: 'crisis_alert', line: 'I’m really sorry you’re feeling this way. You don’t have to deal with this on your own, and there are people you can talk to right now, any time of day.',
    resources: [{ name: 'Samaritans', detail: '116 123 — free, 24/7' }, { name: 'Shout', detail: 'text 85258' }, { name: 'Mind', detail: '0300 123 3393' }],
    immediate: true, escalation: 'IMMEDIATE RISK TO LIFE — stay with them and call 999 now.', evidence: 'I just don’t see the point any more', audio_ts: 812.4 };

  function ieMsg(view) {
    var income = { total: 1840, text: '£1,840', amber: false, groups: [
      { key: 'wages', label: 'Wages', icon: 'briefcase', total: 1520, text: '£1,520', unresolved: false, amber: false, dot: null,
        items: [{ key: 'wage.client', label: 'Client take-home pay', state: 'captured', value: 1520, text: '£1,520', flag: null, note: null, parts: [] }] },
      { key: 'benefits', label: 'Benefits', icon: 'hand', total: 320, text: '£320', unresolved: false, amber: false, dot: null,
        items: [{ key: 'ben.cb', label: 'Child Benefit', state: 'captured', value: 102, text: '£102', flag: null, note: null, parts: [] },
                { key: 'ben.uc', label: 'Universal Credit', state: 'captured', value: 218, text: '£218', flag: null, note: null, parts: [] }] }] };
    if (view === 'income') {
      return { kind: 'msg', data: { type: 'ie_panel', visible: true, view: 'income', solutions: false,
        header: { household: '2 adults, 1 child', vehicles: 'Pending', affordability: 'Pending' }, income: income,
        expenditure: { total: null, text: '£0', amber: false, groups: [] },
        di: { shown: false, value: null, text: 'Pending recalculation', note: null } } };
    }
    return { kind: 'msg', data: { type: 'ie_panel', visible: true, view: 'expenditure', solutions: false,
      header: { household: '2 adults, 1 child', vehicles: '1', affordability: '£100–£150' }, income: income,
      expenditure: { total: 1428, text: '£1,428', amber: true, groups: [
        { key: 'home', label: 'Home and contents', icon: 'home', total: 812, text: '£812', unresolved: false, amber: false, dot: null,
          items: [{ key: 'rent', label: 'Rent', state: 'captured', value: 650, text: '£650', flag: null, note: null, parts: [] },
                  { key: 'ctax', label: 'Council tax', state: 'captured', value: 135, text: '£135', flag: null, note: null, parts: [] },
                  { key: 'ins', label: 'Contents insurance', state: 'captured', value: 12, text: '£12', flag: null, note: null, parts: [] }] },
        { key: 'utilities', label: 'Utilities', icon: 'bolt', total: null, text: 'Unresolved', unresolved: true, amber: true, dot: null,
          items: [{ key: 'gas', label: 'Gas and electricity', state: 'captured', value: 142, text: '£142', flag: null, note: null, parts: [] },
                  { key: 'water', label: 'Water', state: 'unresolved', value: null, text: '£34 / £38', flag: 'Unresolved', note: null, parts: [] },
                  { key: 'tv', label: 'TV licence', state: 'captured', value: 15, text: '£15', flag: null, note: 'The standard licence fee', parts: [] }] },
        { key: 'comms', label: 'Communications and leisure', icon: 'phone', total: 67, text: '£67', unresolved: false, amber: false, dot: null,
          items: [{ key: 'mobile', label: 'Mobile phones', state: 'captured', value: 49, text: '£49', flag: null, note: 'Two phones: £17 and £32',
                    parts: [{ label: 'Client’s phone', text: '£17', flag: null }, { label: 'Son’s phone', text: '£32', flag: null }] },
                  { key: 'bb', label: 'Broadband', state: 'captured', value: 18, text: '£18', flag: null, note: null, parts: [] }] },
        { key: 'food', label: 'Food and housekeeping', icon: 'cart', total: 240, text: '£240', unresolved: false, amber: false, dot: null,
          items: [{ key: 'groc', label: 'Groceries', state: 'captured', value: 240, text: '£240', flag: 'Only a “yes” to the advisor’s figure', note: null, parts: [] }] },
        { key: 'travel', label: 'Travel', icon: 'car', total: null, text: 'Pending', unresolved: false, amber: false, dot: null,
          items: [{ key: 'fuel', label: 'Fuel', state: 'pending', value: null, text: '—', flag: null, parts: [] }] }] },
      di: { shown: true, value: 412, text: '£412', note: null } } };
  }

  var S = {};
  S['login'] = { size: [360, 900], steps: [st({ phase: 'login' })] };
  S['login-busy'] = { size: [360, 900], steps: [st({ phase: 'login', login: { busy: true } })], fill: { 'f-email': 'sam.advisor@example.co.uk', 'f-pw': 'password1' } };
  S['login-error'] = { size: [360, 900], steps: [st({ phase: 'login', login: { error: 'Incorrect email or password.' } })], fill: { 'f-email': 'sam.advisor@example.co.uk' } };
  S['login-forgot'] = { size: [360, 900], steps: [st({ phase: 'login', login: { info: 'If that email is registered, a reset link is on its way. Check your inbox, set a new password, then sign in here.' } })], fill: { 'f-email': 'sam.advisor@example.co.uk' } };
  S['signed-out'] = { size: [360, 900], steps: [st({ phase: 'login', signedOut: true })] };
  // Single sign-on (sso_sign_in.py), only when the backend offers it to the widget.
  S['login-sso'] = { size: [360, 900], steps: [st({ phase: 'login', login: { sso: true, alt: 'Sign in with email and password instead' } })] };
  S['login-sso-busy'] = { size: [360, 900], steps: [st({ phase: 'login', login: { sso: true, busy: true, alt: 'Cancel' } })] };
  S['login-sso-only'] = { size: [360, 900], steps: [st({ phase: 'login', login: { sso: true, alt: '' } })] };
  S['login-sso-refused'] = { size: [360, 900], steps: [st({ phase: 'login', login: { sso: true, alt: 'Sign in with email and password instead', error: "You're signed in, but you haven't been added to Spark Flow yet. Ask an admin to add you in Settings > Team." } })] };
  S['login-sso-password'] = { size: [360, 900], steps: [st({ phase: 'login', login: { alt: 'Sign in with your company account instead' } })] };
  S['signed-out-sso'] = { size: [360, 900], steps: [st({ phase: 'login', signedOut: true, login: { sso: true, alt: 'Sign in with email and password instead' } })] };
  S['idle'] = { size: [360, 900], steps: [st({})] };
  S['idle-manual'] = { size: [360, 900], steps: [st({})], clicks: ['[data-act="manual"]'] };
  S['idle-settings'] = { size: [360, 900], steps: [st({})], clicks: ['[data-act="settings"]'] };
  var LONG_MICS = ['Microphone Array (Intel® Smart Sound Technology for Digital Microphones)',
    'Headset Microphone (Jabra Evolve2 30)', 'Microphone (Realtek(R) Audio)'];
  S['settings-dropdown'] = { size: [360, 900], steps: [st({ mics: LONG_MICS, micIndex: 0 })],
    clicks: ['[data-act="settings"]', '[data-act="dd"][data-v="mic"]'] };
  S['settings-dropdown-picked'] = { size: [360, 900], steps: [st({ mics: LONG_MICS, micIndex: 0 })],
    clicks: ['[data-act="settings"]', '[data-act="dd"][data-v="mic"]', '[data-act="ddPick"][data-k="1"]'] };
  S['mic-gate'] = { size: [360, 900], steps: [st({ micGate: true })] };
  S['starting'] = { size: [360, 900], steps: [st({ phase: 'starting', hideLocked: true })] };
  S['live-listening'] = { size: [360, 900], steps: [live({ elapsed: 4 })] };
  S['live-next'] = { size: [360, 900], steps: [live({}), stage()] };
  S['live-critical'] = { size: [360, 900], steps: [live({ elapsed: 760 }), stage({ trigger_actions: [CARD_AFFORD] }), ieMsg('income')] };
  S['live-critical-alt'] = { size: [360, 900], steps: [live({ elapsed: 760 }), stage({ trigger_actions: [CARD_AFFORD] })], clicks: ['[data-act="alt"]'] };
  S['live-three'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_AFFORD] }), stage({ trigger_actions: [CARD_AFFORD, CARD_CTAX, CARD_GUIDE] }), ieMsg('expenditure')] };
  S['popup-front'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_POPUP] })] };
  S['popup-said'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_POPUP_SAID] })] };
  S['popup-long-title'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_POPUP_LONG] })] };
  S['popup-queued'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_POPUP] }), stage({ trigger_actions: [CARD_POPUP, CARD_CTAX] })] };
  S['popup-peek'] = { size: [416, 900], steps: [live({}), stage(), ieMsg('expenditure')], clicks: ['[data-act="collapse"]'], later: [stage({ trigger_actions: [CARD_POPUP] })] };
  S['live-queue-pick'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_AFFORD] }), stage({ trigger_actions: [CARD_AFFORD, CARD_CTAX, CARD_GUIDE] })], clicks: ['.qrow:nth-of-type(2)'] };
  S['live-safety'] = { size: [360, 900], steps: [live({ elapsed: 815 }), stage(), { kind: 'msg', data: CRISIS }, stage({ section_checks: INCOME_CHECKS.concat([
      { id: 'vul.safe', label: 'Ask whether they feel safe right now', done: false, urgent: true, urgent_reason: 'A vulnerability has been disclosed - ask these now', parts: [], missing_parts: [] },
      { id: 'vul.support', label: 'Ask whether anyone is supporting them', done: false, urgent: true, urgent_reason: 'A vulnerability has been disclosed - ask these now', parts: [], missing_parts: [] },
      { id: 'vul.text', label: 'Offer to text the helpline numbers', done: false, urgent: true, urgent_reason: 'A vulnerability has been disclosed - ask these now', parts: [], missing_parts: [] }]) })] };
  S['live-urgent'] = { size: [360, 900], steps: [live({ elapsed: 900 }), stage({ crisis_resolved: true, section_checks: INCOME_CHECKS.concat([
      { id: 'vul.safe', label: 'Ask whether they feel safe right now', done: true, urgent: true, parts: [], missing_parts: [] },
      { id: 'vul.support', label: 'Ask whether anyone is supporting them', done: false, urgent: true, urgent_reason: 'A vulnerability has been disclosed - ask these now', parts: [], missing_parts: [] },
      { id: 'vul.text', label: 'Offer to text the helpline numbers', done: false, urgent: true, urgent_reason: 'A vulnerability has been disclosed - ask these now', parts: [], missing_parts: [] }]) })] };
  var MISSED = [{ id: 'onb.dpa', label: 'Data protection check', section_label: 'Onboarding', prompt: 'Confirm the client’s identity before discussing the debts.', missing_parts: ['Date of birth', 'First line of address'] }];
  S['live-missed'] = { size: [360, 900], steps: [live({}), stage({ open_criticals: MISSED })] };
  S['live-missed-pick'] = { size: [360, 900], steps: [live({}), stage({ open_criticals: MISSED })], clicks: ['.qrow'] };
  S['live-paused'] = { size: [360, 900], steps: [live({ paused: true, elapsed: 1250 }), stage(), ieMsg('expenditure')] };
  S['live-buffering'] = { size: [360, 900], steps: [live({ elapsed: 1300 }), stage(), { kind: 'msg', data: { type: 'connection_status', state: 'buffering' } }] };
  S['live-transcript-failed'] = { size: [360, 900], steps: [live({ elapsed: 1300 }), stage(), { kind: 'msg', data: { type: 'transcription_status', state: 'failed' } }] };
  S['live-recording-only'] = { size: [360, 900], steps: [live({ livePipeline: false, elapsed: 310 })] };
  S['live-all-clear'] = { size: [360, 900], steps: [live({ elapsed: 1420 }), stage({ section_checks: INCOME_CHECKS.map(function (c) { return Object.assign({}, c, { done: true, prompt: null, missing_parts: [] }); }), still_to_do: [] }), ieMsg('expenditure')] };
  S['sheet-checklist'] = { size: [360, 900], steps: [live({}), stage()], clicks: ['[data-v="list"]'] };
  S['sheet-ie-income'] = { size: [360, 900], steps: [live({}), stage(), ieMsg('income')], clicks: ['[data-v="ie"]'] };
  S['sheet-ie-exp'] = { size: [360, 900], steps: [live({}), stage(), ieMsg('expenditure')], clicks: ['[data-v="ie"]', '[data-k="exp.comms"]', '[data-act="parts"]'] };
  // K1 / H7.3 (server 18 Dec 2026): a DI that stands on a line not settled yet comes WITH its
  // figure and a "check: ..." note - shown under it, as the dashboard does. Sample wording.
  function ieWithDi(di) { var m = ieMsg('expenditure'); m.data.di = di; return m; }
  S['k1-di-check'] = { size: [360, 900], steps: [live({}), stage(), ieWithDi({ shown: true, value: 412, text: '£412', note: 'check: Child Benefit share not known' })], clicks: ['[data-v="ie"]'] };
  S['k1-di-check-long'] = { size: [360, 900], steps: [live({}), stage(), ieWithDi({ shown: true, value: -38, text: '-£38', note: 'check: Gas and electricity, Water, Mobile phones; Child Benefit share not known' })], clicks: ['[data-v="ie"]'] };
  S['k1-di-pending-note'] = { size: [360, 900], steps: [live({}), stage(), ieWithDi({ shown: true, value: null, text: 'Pending recalculation', note: 'Council tax not heard' })], clicks: ['[data-v="ie"]'] };
  S['sheet-dont'] = { size: [360, 900], steps: [live({}), stage()], clicks: ['[data-v="dont"]'] };
  S['sheet-newcard'] = { size: [360, 900], steps: [live({}), stage(), ieMsg('expenditure')], clicks: ['[data-v="ie"]'], later: [stage({ trigger_actions: [CARD_CTAX] })] };
  S['pinned'] = { size: [721, 900], steps: [live({}), stage({ trigger_actions: [CARD_AFFORD] }), ieMsg('expenditure')], clicks: ['[data-v="ie"]', '[data-act="pin"]'] };
  S['strip'] = { size: [64, 900], steps: [live({}), stage({ trigger_actions: [CARD_AFFORD] }), ieMsg('expenditure')], clicks: ['[data-act="collapse"]'] };
  S['strip-peek'] = { size: [416, 900], steps: [live({}), stage(), ieMsg('expenditure')], clicks: ['[data-act="collapse"]'], later: [stage({ trigger_actions: [CARD_CTAX] })] };
  // Case continuity (server 25 Oct): a callback on the same reference. Sample
  // names only. Recording 2 of the case; the first call dropped in Loans.
  function caseInfo(extra) {
    return Object.assign({ continuing: true, reference: 'REF-48213', case_number: 1, recording: 2, recordings: 2,
      last_call: { date: '14 Oct', time: '10:42', advisor: 'Priya Shah', how: 'dropped', recording: 1 },
      continue_here: { key: 'LOANS', label: 'Loans' },
      carried: { checks: 33, parts: 4, figures: 7, cards: 2 }, name_check: null }, extra || {});
  }
  var EARLIER = { recording: 1, advisor: 'Priya Shah', date: '14 Oct' };
  var ONB_CHECKS = [
    { id: 'onb.fca_statement', label: 'FCA regulated statement', done: true, severity: 'critical', evidence: 'We are authorised and regulated by the Financial Conduct Authority', carried_from: EARLIER, prompt: null, missing_parts: [], parts: [], urgent: false, section_label: 'Onboarding' },
    { id: 'onb.dpa_dob', label: 'Date of birth confirmed', done: true, severity: 'critical', evidence: 'Can you confirm your date of birth for me', prompt: null, missing_parts: [], parts: [], urgent: false, section_label: 'Onboarding' },
    { id: 'onb.dpa_address', label: 'First line of address confirmed', done: false, severity: 'critical', evidence: null, prompt: 'Confirm the first line of the client’s address.', missing_parts: [], parts: [], urgent: false, section_label: 'Onboarding' },
    { id: 'onb.dpa_postcode', label: 'Postcode confirmed', done: false, severity: 'critical', evidence: null, prompt: 'Confirm the client’s postcode.', missing_parts: [], parts: [], urgent: false, section_label: 'Onboarding' },
    { id: 'onb.dpa_email', label: 'Email address confirmed', done: false, severity: 'critical', evidence: null, prompt: 'Confirm the client’s email address.', missing_parts: [], parts: [], urgent: false, section_label: 'Onboarding' },
    { id: 'onb.recording_notice', label: 'Call recording notice', done: true, severity: 'high', evidence: 'This call is recorded for training and quality', carried_from: EARLIER, prompt: null, missing_parts: [], parts: [], urgent: false, section_label: 'Onboarding' },
    { id: 'onb.company_website', label: 'Company website given', done: true, severity: 'normal', evidence: 'you can find us online at', carried_from: EARLIER, prompt: null, missing_parts: [], parts: [], urgent: false, section_label: 'Onboarding' }
  ];
  function caseStage(extra) {
    var secs = sections(0);
    return stage(Object.assign({ stage: 'ONBOARDING', sections: secs, section_checks: ONB_CHECKS, still_to_do: [], warnings: [],
      case: caseInfo() }, extra || {}));
  }
  function ieCarried() {
    var m = ieMsg('expenditure');
    m.data.expenditure.groups.forEach(function (g) {
      (g.items || []).forEach(function (it) { if (it.key !== 'gas' && it.state !== 'pending') it.carried_from = EARLIER; });
    });
    m.data.income.groups.forEach(function (g) { (g.items || []).forEach(function (it) { it.carried_from = EARLIER; }); });
    return m;
  }
  var CARD_CARRIED = Object.assign({}, CARD_CTAX, { occurrence: -101,
    carried: { recording: 1, advisor: 'Priya Shah', date: '14 Oct', time: '10:58', held: false } });
  var CARD_CARRIED_HELD = { id: 'q17.partial_nonmonthly_expenditure_uncaptured', label: 'Non-monthly cost not captured', severity: 'high',
    message: 'The client mentioned a yearly boiler service. Capture it as a monthly amount before you go through the options.',
    action: 'Ask what the boiler service costs and how often, then add it as a monthly figure.',
    script: '“You mentioned the boiler service is once a year. How much is it, so I can include it monthly?”',
    coaching_only: false, alternatives: [], occurrence: -201, quote: '', about: 'boiler service',
    carried: { recording: 2, advisor: 'Tom Reid', date: '16 Oct', time: '14:24', held: true } };
  S['case-callback'] = { size: [360, 900], steps: [live({ elapsed: 34 }), caseStage(), ieCarried()] };
  S['case-carried-card'] = { size: [360, 900], steps: [live({ elapsed: 40 }), caseStage({ trigger_actions: [CARD_CARRIED] })] };
  S['case-carried-held'] = { size: [360, 900], steps: [live({ elapsed: 1150 }), stage({ case: caseInfo(), trigger_actions: [CARD_CARRIED_HELD] })] };
  S['case-carried-two'] = { size: [360, 900], steps: [live({ elapsed: 1150 }), stage({ case: caseInfo(), trigger_actions: [CARD_CARRIED, CARD_CARRIED_HELD, CARD_AFFORD] })] };
  S['case-callback-name'] = { size: [360, 900], steps: [live({ elapsed: 34 }), caseStage({ case: caseInfo({ name_check: { mismatch: true, case_name: 'Sam Taylor', call_name: 'Jordan Blake' } }) })] };
  S['case-later'] = { size: [360, 900], steps: [live({ elapsed: 620 }), stage({ case: caseInfo() }), ieCarried()] };
  S['case-checklist'] = { size: [360, 900], steps: [live({ elapsed: 34 }), caseStage()], clicks: ['[data-v="list"]'] };
  S['case-ie'] = { size: [360, 900], steps: [live({ elapsed: 620 }), stage({ case: caseInfo() }), ieCarried()], clicks: ['[data-v="ie"]', '[data-k="exp.home"]', '[data-k="exp.utilities"]'] };
  S['case-parts'] = { size: [360, 900], steps: [live({ elapsed: 620 }), stage({ case: caseInfo(), section_checks: INCOME_CHECKS.map(function (c) {
      if (c.id !== 'inc.all') return c;
      return Object.assign({}, c, { parts: c.parts.map(function (p, i) { return i === 1 ? Object.assign({}, p, { carried_from: EARLIER }) : p; }) });
    }) })] };
  S['legacy'] = { size: [360, 900], steps: [live({ elapsed: 200 }), { kind: 'msg', data: { type: 'compliance_alert', missing_items: [{ id: 'r1', label: 'Explain the fees', level: 'red', suggestion_text: 'Tell the client what the fees are and when they are paid.' }, { id: 'a1', label: 'Confirm the address', level: 'amber', suggestion_text: null }], covered_ids: [] } },
      { kind: 'msg', data: { type: 'compliance_alert', forbidden_hits: [{ id: 'f1', label: 'guaranteed write-off', level: 'red', suggestion_text: null }], missing_items: [], covered_ids: [] } }] };
  S['summary-pending'] = { size: [360, 900], steps: [st({ phase: 'summary' }), { kind: 'summary', data: { mode: 'pending', duration: 1456 } }] };
  S['summary-score'] = { size: [360, 900], steps: [st({ phase: 'summary' }), { kind: 'summary', data: { mode: 'score', duration: 1456, score: 0.82, saved: true,
      covered: new Array(41).fill(0).map(function (_, i) { return { label: 'Check ' + (i + 1), section: 'Onboarding' }; }),
      missed: [{ label: 'Ask for evidence of benefits', section: 'Income' }, { label: 'Confirm how often each amount is paid', section: 'Income' },
               { label: 'Debt Relief Order explained', section: 'Solutions' }, { label: 'Bankruptcy explained', section: 'Solutions' },
               { label: 'Fees explained', section: 'Fees' }, { label: 'Next steps agreed', section: 'Next Steps' }, { label: 'Summary given', section: 'Summary' },
               { label: 'Call closed properly', section: 'Close' }, { label: 'Recent life events', section: 'Fact Find' }] } }] };
  S['summary-all'] = { size: [360, 900], steps: S['summary-score'].steps, clicks: ['[data-act="sumAll"]'] };
  S['summary-saved'] = { size: [360, 900], steps: [st({ phase: 'summary' }), { kind: 'summary', data: { mode: 'saved_only', duration: 312, saved: true } }] };
  S['summary-saving'] = { size: [360, 900], steps: [st({ phase: 'summary' }), { kind: 'summary', data: { mode: 'score', duration: 1456, score: 0.64, saved: false, covered: [{ label: 'a', section: 'x' }], missed: [{ label: 'Fees explained', section: 'Fees' }] } }] };
  // A manager marks the front card a false positive on the live dashboard: the
  // server's next state simply no longer carries it.
  S['false-positive'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_AFFORD] }),
      stage({ trigger_actions: [CARD_AFFORD, CARD_CTAX] })],
      later: [stage({ trigger_actions: [CARD_AFFORD] })], laterDelay: 2300 };
  S['dock-left'] = { size: [360, 900], steps: [live({ dock: 'left' }), stage({ trigger_actions: [CARD_AFFORD] })] };

  // 26 Oct: "-" folds to the bar between calls and after a call, "x" hides to
  // the tray, and folded stays folded when a call starts or ends.
  var FOLD = '.hd [data-act="collapse"]';
  var SUM_SCORE = S['summary-score'].steps;
  function sumScore(score) { return [st({ phase: 'summary' }), { kind: 'summary', data: { mode: 'score', duration: 1456, score: score, saved: true, covered: [{ label: 'a', section: 'x' }], missed: [{ label: 'Fees explained', section: 'Fees' }] } }]; }
  S['bar-idle'] = { size: [64, 900], steps: [st({})], clicks: [FOLD] };
  S['bar-open'] = { size: [360, 900], steps: [st({})], clicks: [FOLD, '.strip [data-act="expand"]'] };
  S['bar-starting'] = { size: [64, 900], steps: [st({})], clicks: [FOLD], later: [st({ phase: 'starting', hideLocked: true })] };
  S['bar-call-starts'] = { size: [64, 900], steps: [st({})], clicks: [FOLD], later: [live({ elapsed: 12 }), stage()] };
  S['bar-call-ends'] = { size: [64, 900], steps: [live({}), stage()], clicks: ['[data-act="collapse"]'],
    later: [st({ phase: 'summary' }), { kind: 'summary', data: { mode: 'pending', duration: 1456 } }] };
  S['bar-summary-score'] = { size: [64, 900], steps: SUM_SCORE, clicks: [FOLD] };
  S['bar-summary-high'] = { size: [64, 900], steps: sumScore(0.93), clicks: [FOLD] };
  S['bar-summary-low'] = { size: [64, 900], steps: sumScore(0.55), clicks: [FOLD] };
  S['bar-summary-saved'] = { size: [64, 900], steps: S['summary-saved'].steps, clicks: [FOLD] };
  S['bar-safety'] = { size: [360, 900], steps: [live({ elapsed: 815 }), stage()], clicks: ['[data-act="collapse"]'], later: [{ kind: 'msg', data: CRISIS }] };
  S['bar-signed-out'] = { size: [360, 900], steps: [st({})], clicks: [FOLD], later: [st({ phase: 'login', signedOut: true })] };
  S['bar-mic-gate'] = { size: [360, 900], steps: [st({})], clicks: [FOLD], later: [st({ micGate: true })] };
  S['bar-settings-closes'] = { size: [360, 900], steps: [st({})], clicks: ['[data-act="settings"]', FOLD, '.strip [data-act="expand"]'] };
  S['bar-signed-in-again'] = { size: [360, 900], steps: [st({})], clicks: [FOLD], later: [st({ phase: 'login', signedOut: true }), st({})] };
  S['bar-dock-left'] = { size: [64, 900], steps: [st({ dock: 'left' })], clicks: [FOLD] };

  // 30 Oct (2.9.64, W2): a call whose live AI is on keeps the panel open. It
  // opens when the call connects, the fold is greyed out, and the agent's own
  // fold comes back when the call ends. A call with live AI off is unchanged
  // (bar-call-starts, bar-call-ends).
  var COACHED = { kind: 'summary', data: { mode: 'pending', duration: 1456 } };
  S['coached-call'] = { size: [360, 900], steps: [live({ keepOpen: true }), stage()] };
  S['coached-fold-refused'] = { size: [360, 900], steps: [live({ keepOpen: true }), stage()],
    clicks: ['[aria-label="Stays open during coached calls"]'] };
  S['coached-call-opens-the-bar'] = { size: [360, 900], steps: [st({})], clicks: [FOLD],
    later: [live({ keepOpen: true, elapsed: 12 }), stage()] };
  S['coached-call-ends-folds-back'] = { size: [64, 900], steps: [st({})], clicks: [FOLD],
    later: [live({ keepOpen: true }), stage(), st({ phase: 'summary' }), COACHED] };
  S['coached-call-ends-open'] = { size: [360, 900], steps: [live({ keepOpen: true }), stage()],
    later: [st({ phase: 'summary' }), COACHED] };

  // 3 Nov (2.9.65, MD2): "which department was this call for?" on the summary of a
  // call of 30 seconds or more, for an agent of two or more departments. The widget
  // decides when to ask and sends deptQuestion; until it is answered the panel
  // stays open (keepOpen) and "Ready for the next call" waits.
  var DQ = [{ id: 'd-cs', name: 'Customer Service DMP', main: true }, { id: 'd-ar', name: 'Annual Review', main: false },
            { id: 'd-ca', name: 'Case Assessment', main: false }];
  function dq(extra) { return Object.assign({ choices: DQ, answer: null, busy: null, error: '', kept: false }, extra || {}); }
  function asked(extra, open) { return st({ phase: 'summary', keepOpen: open !== false, deptQuestion: dq(extra) }); }
  var SAVED = S['summary-saved'].steps[1];
  S['dept-question'] = { size: [360, 900], steps: [asked(), SAVED] };
  S['dept-question-score'] = { size: [360, 900], steps: [asked(), SUM_SCORE[1]] };
  S['dept-question-pending'] = { size: [360, 900], steps: [asked(), COACHED] };
  S['dept-question-tap'] = { size: [360, 900], steps: [asked(), SAVED], clicks: ['[data-act="deptAnswer"][data-v="d-ar"]'] };
  S['dept-next-refused'] = { size: [360, 900], steps: [asked(), SAVED], clicks: ['.cta[data-act="newcall"]', '.hd [data-act="collapse"]'] };
  S['dept-saving'] = { size: [360, 900], steps: [asked({ busy: 'd-ar' }), SAVED] };
  S['dept-answered'] = { size: [360, 900], steps: [asked({ answer: 'd-ar' }, false), SAVED] };
  S['dept-change'] = { size: [360, 900], steps: [asked({ answer: 'd-ar' }, false), SAVED], clicks: ['[data-act="deptChange"]'] };
  S['dept-change-same'] = { size: [360, 900], steps: [asked({ answer: 'd-ar' }, false), SAVED],
    clicks: ['[data-act="deptChange"]', '[data-act="deptAnswer"][data-v="d-ar"]'] };
  S['dept-changed'] = { size: [360, 900], steps: [asked({ answer: 'd-ar' }, false), SAVED], clicks: ['[data-act="deptChange"]'],
    later: [asked({ answer: 'd-cs' }, false)] };
  S['dept-failed'] = { size: [360, 900], steps: [asked({ error: 'Could not reach the server. Check your connection.' }, false), SAVED] };
  S['dept-kept'] = { size: [360, 900], steps: [asked({ answer: 'd-cs', kept: true }, false), SAVED] };
  S['dept-long-name'] = { size: [360, 900], steps: [asked({ choices: [DQ[0], { id: 'd-x', name: 'Customer Service Debt Management Plan Arrears and Variations', main: false }] }), SAVED] };
  // The agent's bar: the question opens the panel, the answer gives the bar back;
  // an answer that did not save leaves the panel open with its error.
  S['dept-opens-the-bar'] = { size: [360, 900], steps: [st({})], clicks: [FOLD],
    later: [live({ elapsed: 50 }), stage(), asked(), SAVED] };
  S['dept-answered-folds-back'] = { size: [64, 900], steps: [st({})], clicks: [FOLD],
    later: [live({ elapsed: 50 }), stage(), asked(), SAVED, asked({ answer: 'd-ar' }, false)] };
  S['dept-failed-stays-open'] = { size: [360, 900], steps: [st({})], clicks: [FOLD],
    later: [live({ elapsed: 50 }), stage(), asked(), SAVED, asked({ error: 'Could not reach the server. Check your connection.' }, false)] };

  // 2.9.66: the CAT flags section - the server's `cat_section` on the full state.
  // Wording from the approved mockup (4 Nov); every name, payee, figure and quote
  // is made up. A first arrival pops for 6 s, longer than a shot's 3 s, so a
  // scenario that wants the flags already in the bar sends them while paused
  // (no pop then) and resumes.
  function catItem(id, kind, extra) {
    return Object.assign({ id: 'cat.flag.' + id, occurrence: 1, kind: kind, pill: 'CAT needs an answer', title: '', section: 'I&E', text: '',
      why: null, sent_text: null, back: null, payments_label: null, payments: [], quote: null, candidates_label: null, candidates: [], status: null,
      listen: kind === 'check' ? 'Clears itself when the customer backs it' : kind === 'unsure' ? 'Nothing goes to CAT until the customer confirms'
        : kind === 'waiting' ? null : 'Listening — clears when the customer answers' }, extra || {});
  }
  var CAT_POA = catItem('poa', 'ask', { title: 'Proof of Address', section: 'Personal Details',
    text: 'Proof of Address: Can the customer send proof of their current address, dated in the last three months?',
    why: 'Why CAT raised it: the address on the credit file is not the one on the case.' });
  var CAT_POA_SENT = Object.assign({}, CAT_POA, { kind: 'waiting', pill: 'Sent to CAT', why: null, listen: null,
    quote: 'I can send you my council tax bill tonight, it has this address on it', status: 'Answer sent to CAT · waiting for CAT’s reply' });
  var CAT_RTR = catItem('rtr', 'check', { pill: 'Check your action', title: 'Right to remain', section: 'Personal Details',
    text: 'You dismissed ‘Right to remain’, but it hasn’t been discussed on the call. Please check with the customer.',
    listen: 'Clears itself if it comes up on the call' });
  var CAT_UC = catItem('bank.uc', 'ask', { pill: 'Ask why it differs from the bank', title: 'Universal Credit differs from the bank', section: 'Income',
    text: 'Universal Credit: the bank shows £318 a month, but £218 is entered and the customer confirmed it. Ask the customer why.',
    quote: 'it’s two hundred and eighteen a month, yeah' });
  var CAT_FF = catItem('ff', 'ask', { title: 'Family & Friends', section: 'I&E',
    text: 'Family & Friends: Who are these payments to, and what are they for?',
    why: 'Why CAT raised it: payments to one person add up to more than £100.', payments_label: '3 payments · £115.00',
    payments: [{ date: '03 Oct', payee: 'A JONES', amount: '−£40.00' }, { date: '17 Oct', payee: 'A JONES', amount: '−£35.00' },
               { date: '31 Oct', payee: 'A JONES', amount: '−£40.00' }] });
  var CAT_INFLOW = catItem('inflow', 'ask', { title: 'Unexplained Inflow', section: 'I&E',
    text: 'Unexplained Inflow: What was this payment into the account for?',
    why: 'Why CAT raised it: a large payment in with no reference.', payments_label: 'The payment',
    payments: [{ date: '14 Oct', payee: 'J SMITH', amount: '+£250.00' }] });
  var CAT_INFLOW_BACK = Object.assign({}, CAT_INFLOW, { occurrence: 2, pill: 'Back from CAT', back: 'CAT didn’t accept the answer · ask again',
    sent_text: 'Sent: Customer says the £250 was a birthday present from their brother.' });
  var CAT_PARTNER = catItem('partner', 'check', { pill: 'Check your action', title: 'Partner awareness', section: 'I&E',
    text: 'You closed ‘Partner awareness’ with ‘Doesn’t apply’, but the customer said something different. Please check with the customer.',
    quote: 'my partner knows about all of this, we go through the bills together' });
  var CAT_AVIVA = catItem('aviva', 'unsure', { pill: 'Not sure which one', title: 'Which Aviva payment?', section: 'I&E',
    text: 'We’re not sure which transaction the customer meant. Can you confirm it with them?',
    quote: 'the Aviva one, that’s my life insurance, not the car', candidates_label: 'Which one?',
    candidates: [{ date: '02 Oct', payee: 'AVIVA', amount: '£60.00', note: 'In CAT as Car insurance' },
                 { date: '09 Oct', payee: 'AVIVA', amount: '£18.40', note: 'In CAT as Pet insurance' }] });
  var CAT_DONE = [{ title: 'Proof of Address', note: 'Answered · CAT accepted' },
    { title: 'Right to remain', note: 'Came up on the call · warning cleared' },
    { title: 'Proof of Income: Universal Credit', note: 'You asked for the statement · CAT accepted' },
    { title: 'Family & Friends', note: 'The customer backed your reason · warning cleared' }];
  // Today's CAT card in trigger_actions, as the server keeps sending it for older
  // widgets - marked as one the CAT section draws instead.
  var CARD_CAT_OLD = { id: 'cat.flag.poa', title: 'CAT needs an answer', label: 'CAT needs an answer', severity: 'high',
    message: 'Ask the customer for proof of their current address.', action: null, script: null, coaching_only: false,
    occurrence: 1, about: 'Proof of Address', source: 'cat', in_cat_section: true };
  function catStage(items, done, extra) { return stage(Object.assign({ cat_section: { items: items, done: done || [] } }, extra || {})); }
  var CAT_ALL = [CAT_PARTNER, CAT_RTR, CAT_FF, CAT_UC, CAT_INFLOW_BACK, CAT_AVIVA, CAT_POA_SENT];
  function quietly(items, done, extra) {
    return [live(Object.assign({ paused: true, elapsed: 1500 }, extra || {})), catStage(items, done), live(Object.assign({ elapsed: 1510 }, extra || {})), ieMsg('expenditure')];
  }
  S['cat-bar-zero'] = { size: [360, 900], steps: [live({ elapsed: 300 }), catStage([])] };
  S['cat-bar-waiting'] = { size: [360, 900], steps: quietly([CAT_POA_SENT]) };
  S['cat-bar-count'] = { size: [360, 900], steps: quietly([CAT_FF, CAT_UC, CAT_PARTNER, CAT_POA_SENT]) };
  S['cat-bar-all-kinds'] = { size: [360, 900], steps: quietly([CAT_FF, CAT_PARTNER, CAT_AVIVA]) };
  S['cat-paused'] = { size: [360, 900], steps: [live({ paused: true, elapsed: 1500 }), catStage([CAT_POA])] };
  S['cat-pop-one'] = { size: [360, 900], steps: [live({ elapsed: 580 }), catStage([CAT_POA])] };
  S['cat-pop-check'] = { size: [360, 900], steps: [live({ elapsed: 625 }), catStage([CAT_RTR])] };
  S['cat-pop-unsure'] = { size: [360, 900], steps: [live({ elapsed: 1600 }), catStage([CAT_AVIVA]), ieMsg('expenditure')] };
  S['cat-pop-many'] = { size: [360, 900], steps: [live({ elapsed: 1270 }), catStage([CAT_INFLOW, CAT_FF]), ieMsg('expenditure')] };
  S['cat-pop-restart'] = { size: [360, 900], steps: [live({ elapsed: 1270 }), catStage([CAT_INFLOW]), ieMsg('expenditure')],
    later: [catStage([CAT_INFLOW, CAT_FF])] };
  S['cat-pop-leaves'] = { size: [360, 900], steps: [live({ elapsed: 1270 }), catStage([CAT_INFLOW, CAT_FF]), ieMsg('expenditure')],
    later: [catStage([CAT_FF])], laterDelay: 600 };
  S['cat-pop-empties'] = { size: [360, 900], steps: [live({ elapsed: 1270 }), catStage([CAT_INFLOW, CAT_FF])], later: [catStage([])] };
  S['cat-pop-lands'] = { size: [360, 900], steps: [live({ elapsed: 1270 }), catStage([CAT_INFLOW, CAT_FF]), ieMsg('expenditure')],
    clicks: ['[data-act="catNow"]'] };
  S['cat-pop-open'] = { size: [360, 900], steps: [live({ elapsed: 580 }), catStage([CAT_POA])], clicks: ['.catpop [data-act="sheet"][data-v="cat"]'] };
  S['cat-pop-other-sheet'] = { size: [360, 900], steps: [live({ elapsed: 580 }), catStage([CAT_POA])], clicks: ['[data-act="sheet"][data-v="list"]'] };
  S['cat-pop-over-checklist'] = { size: [360, 900], steps: [live({ elapsed: 580 }), catStage([])], clicks: ['[data-act="sheet"][data-v="list"]'],
    later: [catStage([CAT_POA])] };
  S['cat-sheet'] = { size: [360, 900], steps: quietly(CAT_ALL, CAT_DONE), clicks: ['.catbar', '[data-act="catDone"]'] };
  S['cat-sheet-tall'] = { size: [360, 3400], steps: quietly(CAT_ALL, CAT_DONE), clicks: ['.catbar', '[data-act="catDone"]'] };
  S['cat-sheet-done-closed'] = { size: [360, 3400], steps: quietly(CAT_ALL, CAT_DONE), clicks: ['.catbar'] };
  S['cat-sheet-empty'] = { size: [360, 900], steps: [live({ elapsed: 300 }), catStage([])], clicks: ['.catbar'] };
  S['cat-sheet-new'] = { size: [360, 900], steps: [live({ elapsed: 600 }), catStage([CAT_POA])], clicks: ['.catpop [data-act="sheet"][data-v="cat"]'],
    later: [catStage([CAT_POA, CAT_RTR])] };
  S['cat-sheet-closed-not-new'] = { size: [360, 900], steps: [live({ elapsed: 600 }), catStage([CAT_POA])],
    clicks: ['.catpop [data-act="sheet"][data-v="cat"]', '[data-act="closeSheet"].sh-x', '.catbar'] };
  S['cat-collapsed'] = { size: [64, 900], steps: [live({ elapsed: 600 }), catStage([])], clicks: ['[data-act="collapse"]'], later: [catStage([CAT_POA])] };
  S['cat-fold-drops-pop'] = { size: [360, 900], steps: [live({ elapsed: 600 }), catStage([CAT_POA])], clicks: ['[data-act="collapse"]', '.strip [data-act="expand"]'] };
  S['cat-recording-only'] = { size: [360, 900], steps: [live({ livePipeline: false, elapsed: 600 }), catStage([CAT_POA])] };
  S['cat-new-call'] = { size: [360, 900], steps: [live({ elapsed: 600 }), catStage([CAT_POA])], later: [live({ callSeq: 2, elapsed: 5 }), catStage([])] };
  // Call 1's pop is still up when call 2 starts with the same flag: one pop, never the flag twice.
  S['cat-new-call-pops-again'] = { size: [360, 900], steps: [live({ elapsed: 600 }), catStage([CAT_POA])],
    later: [live({ callSeq: 2, elapsed: 5 }), catStage([CAT_POA])] };
  // Left alone, the pop drops into the bar after 6 s and the count bumps.
  S['cat-pop-times-out'] = { size: [360, 900], budget: 8000, steps: [live({ elapsed: 580 }), catStage([CAT_POA])] };
  // A pop whose flags all went is gone for good: it never lands later and bumps the count.
  S['cat-pop-empties-no-bump'] = { size: [360, 900], budget: 8000, steps: [live({ paused: true, elapsed: 600 }), catStage([CAT_FF]),
    live({ elapsed: 600 }), catStage([CAT_FF, CAT_POA])], later: [catStage([CAT_FF])] };
  // Paused while a pop is up: it goes, and does not come back when the call resumes.
  S['cat-pause-drops-pop'] = { size: [360, 900], steps: [live({ elapsed: 600 }), catStage([CAT_POA]), live({ elapsed: 600, paused: true })],
    later: [live({ elapsed: 610 })] };
  // A flag that arrived while folded does not pop when a coached call opens the panel.
  S['cat-folded-no-pop'] = { size: [360, 900], steps: [live({ elapsed: 600 }), catStage([])], clicks: ['[data-act="collapse"]'],
    later: [catStage([CAT_POA]), live({ elapsed: 600, keepOpen: true })] };
  // The server stops sending the section: the bar goes, and an open CAT sheet closes.
  S['cat-section-goes'] = { size: [360, 900], steps: [live({ elapsed: 600 }), catStage([])], clicks: ['.catbar'], later: [stage()] };
  S['cat-hides-its-cards'] = { size: [360, 900], steps: [live({ paused: true, elapsed: 790 }),
    catStage([CAT_POA], [], { trigger_actions: [CARD_CAT_OLD, CARD_AFFORD] }), live({ elapsed: 790 })] };
  S['cat-old-card-without-section'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_CAT_OLD, CARD_AFFORD] })] };
  S['cat-hides-its-cards-strip'] = { size: [64, 900], steps: [live({ elapsed: 790 }), catStage([CAT_POA], [], { trigger_actions: [CARD_CAT_OLD, CARD_CTAX] })],
    clicks: ['[data-act="collapse"]'] };
  S['cat-old-card-strip'] = { size: [64, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_CAT_OLD, CARD_CTAX] })],
    clicks: ['[data-act="collapse"]'] };

  // TG1 (2.9.67): the server's silent_side - the client's side silent 3 minutes.
  var SILENT = { kind: 'msg', data: { type: 'silent_side', side: 'customer', window_seconds: 180 } };
  var HEARD = { kind: 'msg', data: { type: 'silent_side', side: null, window_seconds: 180 } };
  S['live-silent-client'] = { size: [360, 900], steps: [live({ elapsed: 610 }), stage(), SILENT] };
  S['live-silent-cleared'] = { size: [360, 900], steps: [live({ elapsed: 640 }), stage(), SILENT, HEARD] };
  S['live-silent-paused'] = { size: [360, 900], steps: [live({ elapsed: 610 }), stage(), SILENT, live({ paused: true, elapsed: 615 })] };
  S['live-silent-recording-only'] = { size: [360, 900], steps: [live({ livePipeline: false, elapsed: 610 }), SILENT] };
  S['live-silent-strip'] = { size: [64, 900], steps: [live({ elapsed: 610 }), stage(), SILENT], clicks: ['[data-act="collapse"]'] };
  S['live-silent-strip-paused'] = { size: [64, 900], steps: [live({ elapsed: 610 }), stage(), SILENT, live({ paused: true, elapsed: 615 })],
    clicks: ['[data-act="collapse"]'] };

  // CR3 (Bilal, 14 Dec 2026): the why lines, as the server sends them with
  // WHY_LINES_DEPARTMENTS on (live_rulebook_call._cr3_live). Sample words only.
  var CARD_AFFORD_WHY = Object.assign({}, CARD_AFFORD, { why_line: 'Fired: the advisor put a food figure in before the client gave their own.',
    heard: { at: 742, who: 'agent', words: 'shall we put 320 for food' } });
  var CARD_CTAX_WHY = Object.assign({}, CARD_CTAX, { why_line: 'Fired: the client gave two council tax figures and neither was settled.',
    heard: { at: 701, who: 'customer', words: 'it’s 120, or maybe 135 now' } });
  var DR_SECTIONS = [{ key: 'DR_VULN', label: 'Vulnerability', done: 6, total: 6, current: false },
    { key: 'DR_INCOME', label: 'Income', done: 4, total: 5, current: false },
    { key: 'DR_SPENDING', label: 'Spending', done: 9, total: 10, current: false },
    { key: 'DR_AFF', label: 'Affordability', done: 1, total: 3, current: true },
    { key: 'DR_SOL', label: 'Solutions', done: 0, total: 8, current: false }];
  var DR_CHECK = { id: 'dr.inc_other_income', label: 'Other income asked, benefits included', section_label: 'Income',
    prompt: 'Ask about any other income, naming benefits such as Universal Credit, child benefit or PIP.', missing_parts: [],
    why_line: 'Showing because: the drafter asked about other money but did not mention benefits.',
    heard: { at: 485, who: 'agent', words: 'Anything else coming in at all?' } };
  var DR_REOPEN = { id: 'dr.aff_confirmed', label: 'DI given and affordability asked', section: 'DR_AFF', section_label: 'Affordability',
    at: 1430, ticked_at: 1380, why: 'Re-opened: the DI changed from £205 to £185.', quote: 'Oh, the gas has gone up, it’s more like a hundred and eighty now.',
    who: 'customer', when: 'the DI changes', done: false, needed: 'Give them the disposable income and ask if it’s affordable.' };
  var DR_AFF_CHECKS = [
    { id: 'dr.aff_confirmed', label: 'DI given and affordability asked', done: false, severity: 'critical', evidence: null, prompt: 'Give them the disposable income and ask if it’s affordable.', missing_parts: [], parts: [], urgent: false, section_label: 'Affordability' },
    { id: 'dr.aff_change_anything', label: 'Want to change anything / happy with everything', done: true, severity: 'critical', evidence: 'Is there anything you’d like to change, or are you happy with it all?', prompt: null, missing_parts: [], parts: [], urgent: false, section_label: 'Affordability',
      why_line: 'Ticked: the drafter asked if the client wanted to change anything and the client was happy.' },
    { id: 'dr.aff_payment', label: 'Payment date agreed', done: false, severity: 'critical', evidence: null, prompt: 'Agree the date the first payment goes out.', missing_parts: [], parts: [], urgent: false, section_label: 'Affordability' }];
  function drStage(extra) {
    return stage(Object.assign({ stage: 'DR_AFF', sections: DR_SECTIONS, section_checks: DR_AFF_CHECKS, still_to_do: [], warnings: [],
      open_criticals: [DR_CHECK], reopened: [DR_REOPEN], counts_checks: true, trigger_actions: [CARD_AFFORD_WHY] }, extra || {}));
  }
  // SFM: the why on cards only.
  S['cr3-sfm-card'] = { size: [360, 900], steps: [live({ elapsed: 760 }), stage({ trigger_actions: [CARD_AFFORD_WHY] }), ieMsg('income')] };
  S['cr3-sfm-card-off'] = { size: [360, 900], steps: [live({ elapsed: 760 }), stage({ trigger_actions: [CARD_AFFORD] }), ieMsg('income')] };
  S['cr3-sfm-two'] = { size: [360, 900], steps: [live({ elapsed: 790 }), stage({ trigger_actions: [CARD_AFFORD_WHY] }), stage({ trigger_actions: [CARD_AFFORD_WHY, CARD_CTAX_WHY] }), ieMsg('expenditure')] };
  // Drafters: the card first, then the re-opened check, then the check card.
  S['cr3-dr-live'] = { size: [360, 900], steps: [live({ elapsed: 1450 }), drStage(), ieMsg('expenditure')] };
  S['cr3-dr-reopened'] = { size: [360, 900], steps: [live({ elapsed: 1450 }), drStage(), ieMsg('expenditure')], clicks: ['[data-k="re:dr.aff_confirmed"]'] };
  S['cr3-dr-check'] = { size: [360, 900], steps: [live({ elapsed: 1450 }), drStage(), ieMsg('expenditure')], clicks: ['[data-k="missed:dr.inc_other_income"]'] };
  S['cr3-dr-check-only'] = { size: [360, 900], steps: [live({ elapsed: 1450 }), drStage({ trigger_actions: [], reopened: [] }), ieMsg('expenditure')] };
  S['cr3-dr-check-off'] = { size: [360, 900], steps: [live({ elapsed: 1450 }), stage({ stage: 'DR_AFF', sections: DR_SECTIONS, section_checks: DR_AFF_CHECKS.map(function (c) { var x = Object.assign({}, c); delete x.why_line; return x; }), still_to_do: [], warnings: [],
      open_criticals: [{ id: DR_CHECK.id, label: DR_CHECK.label, section_label: DR_CHECK.section_label, prompt: DR_CHECK.prompt, missing_parts: [] }] }), ieMsg('expenditure')] };
  S['cr3-dr-checklist'] = { size: [360, 900], steps: [live({ elapsed: 1450 }), drStage({ section_checks: DR_AFF_CHECKS.concat([Object.assign({}, DR_CHECK, { done: false, severity: 'critical', parts: [], urgent: false })]) }), ieMsg('expenditure')], clicks: ['[data-v="list"]'] };
  S['cr3-dr-strip'] = { size: [64, 900], steps: [live({ elapsed: 1450 }), drStage({ trigger_actions: [] }), ieMsg('expenditure')], clicks: ['[data-act="collapse"]'] };
  S['cr3-summary-why'] = { size: [360, 900], steps: [st({ phase: 'summary' }), { kind: 'summary', data: { mode: 'score', duration: 1456, score: 0.82, saved: true,
      covered: new Array(41).fill(0).map(function (_, i) { return { label: 'Check ' + (i + 1), section: 'Onboarding' }; }),
      missed: [{ label: 'DI given and affordability asked', section: 'Affordability', why: 'Re-opened: the DI changed from £205 to £185.' },
               { label: 'Other income asked, benefits included', section: 'Income', why: 'Showing because: the drafter asked about other money but did not mention benefits.' },
               { label: 'Payment date agreed', section: 'Affordability' }] } }] };

  root.FocusScenarios = S;
}(typeof self !== 'undefined' ? self : this));
