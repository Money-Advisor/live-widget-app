/* Spark Flow Focus - the model.
 *
 * Pure functions, no DOM. Turns the recording server's messages into what the
 * Focus panel shows. Loaded by the panel (window.FocusModel) and by the Node
 * tests (module.exports), so every rule below is tested without a browser.
 *
 * The rules are the classic widget's rules, ported - not reinvented. Each one
 * names the classic code it mirrors, because the classic widget learned them
 * from real calls (see main.py), and a second copy that drifts would show an
 * advisor something different from what the classic screen would have shown.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FocusModel = factory();
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  function newCall() {
    return {
      stage: '', sections: [], checks: [], still: [], openCrit: [], warnings: [],
      actions: [], cards: {}, batch: 0, expired: {},
      crisis: null, crisisShown: false,
      forbidden: [], cues: [], missing: [],
      ie: null, ieVersion: 0,
      // Case continuity (server 25 Oct): the "Continuing case" banner, or null on
      // a call that is not a case's second or later call.
      caseInfo: null,
      // CAT flags (2.9.66): the server's `cat_section`, or null when it sends
      // none - and then the panel is exactly as 2.9.65. catSeen: every flag
      // (id + occurrence) this call has already announced, so each pops once.
      cat: null, catSeen: {},
      // TG1 (2.9.67): the side the server says has been silent for 3 minutes while
      // the advisor talks ("customer"), or null - and then the panel is as 2.9.66.
      silent: null,
      // CR3 (Bilal, 14 Dec): checks the server re-opened and not yet ticked again (only
      // a rulebook with re-open rules sends them), and whether check cards count as
      // things to put right (the server says so for Drafters). Empty / false: as before.
      reopened: [], countsChecks: false,
      conn: 'ok', transcription: 'ok',
      hasStage: false
    };
  }

  // A card is one trigger AND one occurrence. On the id alone, an advisor who
  // made the same mistake twice would see the warning once: the first card
  // times out, its id is remembered as expired, and the second finding is
  // filtered straight back out (AdvisorAlertsPanel._card_key).
  function cardKey(row) {
    return String(row.id || row.message || '') + '#' + (row.occurrence == null ? '' : row.occurrence);
  }

  function setActions(m, rows, nowMs, elapsed) {
    var items = (rows || []).filter(function (r) {
      return r && typeof r === 'object' && String(r.message || '').trim() && !m.expired[cardKey(r)];
    });
    var fresh = items.filter(function (r) { return !m.cards[cardKey(r)]; });
    if (fresh.length) {
      m.batch += 1;
      fresh.forEach(function (r) {
        m.cards[cardKey(r)] = { batch: m.batch, bornMs: nowMs, at: elapsed };
      });
    }
    // NEWEST FIRST. Bilal, 1 Oct (ref444): "the latest card should always
    // appear at the top". Cards that arrived together keep the server's order
    // (AdvisorAlertsPanel.set_trigger_actions).
    var sent = {};
    items.forEach(function (r, i) { sent[cardKey(r)] = i; });
    items.sort(function (a, b) {
      var A = m.cards[cardKey(a)], B = m.cards[cardKey(b)];
      return (B.batch - A.batch) || (sent[cardKey(a)] - sent[cardKey(b)]);
    });
    m.actions = items;
    return fresh.length > 0;
  }

  /* Apply one server message. Returns what changed, so the panel can react
   * (a NEW card, for instance, is the only thing allowed to move the view). */
  function applyMessage(m, msg, nowMs, elapsed) {
    var out = { changed: false, newCard: false, newCat: [] };
    if (!msg || typeof msg !== 'object') return out;
    var t = msg.type;
    if (t === 'crisis_alert') {
      // Shown once and latched for the call (show_crisis). A second alert
      // for the same disclosure must not raise it again.
      if (!m.crisisShown) { m.crisis = msg; m.crisisShown = true; out.changed = true; out.newCard = true; }
      return out;
    }
    if (t === 'compliance_alert') {
      var forb = msg.forbidden_hits || [];
      if (forb.length) {
        forb.forEach(function (f) {
          if (!m.forbidden.some(function (x) { return x.id === f.id; })) {
            m.forbidden.unshift({ id: f.id, label: f.label || 'Forbidden phrase used', at: elapsed });
            out.newCard = true;
          }
        });
        out.changed = true;
        return out;            // a forbidden-only message never touches the checklist
      }
      var cues = msg.cue_hits || [];
      if (cues.length) {
        cues.forEach(function (c) {
          if (!m.cues.some(function (x) { return x.id === c.id; })) {
            m.cues.unshift({ id: c.id, label: c.label || 'Customer cue', suggestion: c.suggestion_text || '' });
          }
        });
        out.changed = true;
        return out;
      }
      m.missing = msg.missing_items || [];
      // Only a message that CARRIES stage fields may change the stage, the
      // warnings or the cards. The server's "good job" message has none of
      // them, and passing it through blanked the panel every time a check
      // went green (_handle_server_message).
      var hasStage = !!(msg.sections || msg.section_checks || msg.stage);
      if (hasStage) {
        m.hasStage = true;
        m.stage = msg.stage || '';
        m.sections = msg.sections || [];
        m.checks = msg.section_checks || [];
        m.still = (msg.still_to_do || []).filter(function (r) { return r && String(r.label || '').trim(); });
        m.openCrit = (msg.open_criticals || []).filter(function (r) { return r && String(r.label || '').trim(); });
        m.warnings = (msg.warnings || []).filter(function (w) { return w && String(w.text || '').trim(); });
        m.reopened = (msg.reopened || []).filter(function (r) { return r && r.id && !r.done && String(r.label || '').trim(); });
        m.countsChecks = msg.counts_checks === true;
        // 2.9.66: the server keeps sending today's CAT bank and flag cards in
        // trigger_actions, so a widget without the CAT section still draws them,
        // and marks them `in_cat_section`. Beside a cat_section they ARE its
        // cards: drawn there, never a second time as corrections - nor counted
        // in the strip, the state line or the queue. Without one, as before.
        var cat = catSection(msg.cat_section);
        var rows = msg.trigger_actions;
        if (cat) rows = (rows || []).filter(function (r) { return !(r && r.in_cat_section === true); });
        out.newCard = setActions(m, rows, nowMs, elapsed) || out.newCard;
        if (msg.crisis_resolved && m.crisis) m.crisis = null;   // latch stays: never re-raised
        if (msg.case && typeof msg.case === 'object') m.caseInfo = msg.case;
        // The whole section comes with every full state, like the cards: one
        // without it is a server (or a switch) with no CAT section, so the bar goes.
        m.cat = cat;
        out.newCat = announceCat(m);
      }
      out.changed = true;
      return out;
    }
    if (t === 'ie_panel') {
      m.ie = msg; m.ieVersion += 1; out.changed = true;
      return out;
    }
    if (t === 'transcription_status') {
      m.transcription = msg.state === 'recovered' ? 'ok' : (msg.state || 'ok');
      out.changed = true;
      return out;
    }
    if (t === 'connection_status') {
      m.conn = msg.state === 'resumed' ? 'ok' : (msg.state || 'ok');
      out.changed = true;
      return out;
    }
    if (t === 'silent_side') {
      // TG1: the server raises it once the client's side has been silent 3 minutes
      // and clears it (side null) when sound is back or a hold begins.
      var side = msg.side === 'customer' ? 'customer' : null;
      out.changed = side !== m.silent;
      m.silent = side;
      return out;
    }
    return out;
  }

  /* Cards that clear themselves (auto_clear_seconds) - off the screen when
   * their time is up, and never back: the server keeps sending the row
   * (_expire_action). `is null` and not a truth test - 0 means immediately. */
  function expire(m, nowMs) {
    var changed = false;
    m.actions = m.actions.filter(function (r) {
      var secs = r.auto_clear_seconds;
      if (secs === null || secs === undefined) return true;
      var info = m.cards[cardKey(r)];
      if (info && nowMs - info.bornMs >= Number(secs) * 1000) {
        m.expired[cardKey(r)] = true; changed = true; return false;
      }
      return true;
    });
    return changed;
  }

  function secondsLeft(m, row, nowMs) {
    var info = m.cards[cardKey(row)];
    if (!info || row.auto_clear_seconds == null) return null;
    return Math.max(0, Number(row.auto_clear_seconds) - (nowMs - info.bornMs) / 1000);
  }

  function isCritical(sev) { return sev === 'critical'; }

  /* Everything that needs the advisor, most urgent first. The panel shows the
   * first in full and queues the rest. Order:
   *   1 customer safety - nothing outranks it
   *   2 corrections (put right), newest first, as Bilal ruled
   *   3 questions a vulnerability disclosure made due now
   *   4 critical checks left behind in an earlier stage
   *   5 the next thing to say in this stage
   *   6 customer cues (old matcher only)
   */
  function attention(m) {
    var items = [];
    if (m.crisis) items.push({ key: 'crisis', kind: 'safety', crisis: m.crisis });
    m.forbidden.forEach(function (f) {
      items.push({ key: 'forbidden:' + f.id, kind: 'critical', forbidden: true,
                   label: 'Forbidden phrase', message: 'You said: ' + f.label, at: f.at });
    });
    m.actions.forEach(function (r) {
      var info = m.cards[cardKey(r)] || {};
      // A card may carry its own title (2.9.58: the I&E panel's clarification
      // popups - "Income clarification required"). Not a breach, so it is
      // shown under that title instead of "Put right".
      items.push({ key: 'card:' + cardKey(r), kind: isCritical(r.severity) ? 'critical' : 'high',
                   row: r, label: r.label || r.message, message: r.message, at: info.at,
                   title: String(r.title || '').trim() });
    });
    // A check re-opened by its own event (CR3): its own card, straight after the
    // corrections, newest first - and never a second time below as a check left
    // behind or the next thing to say.
    var re = {};
    m.reopened.slice().sort(function (a, b) { return (Number(b.at) || 0) - (Number(a.at) || 0); }).forEach(function (r) {
      re[r.id] = true;
      items.push({ key: 're:' + r.id, kind: 'reopened', row: r, label: r.label });
    });
    var urgent = m.checks.filter(function (c) { return c && c.urgent && !c.done; });
    if (urgent.length) {
      items.push({ key: 'urgent', kind: 'urgent', rows: urgent,
                   reason: urgent[0].urgent_reason || 'Ask these now' });
    }
    m.openCrit.forEach(function (r) {
      if (re[r.id]) return;
      items.push({ key: 'missed:' + (r.id || r.label), kind: 'missed', row: r, label: r.label });
    });
    var next = m.checks.filter(function (c) { return c && !c.done && !c.urgent && !re[c.id]; })[0];
    if (next) {
      items.push({ key: 'next:' + next.id, kind: 'next', row: next, label: next.label });
    } else if (!m.checks.length && m.missing.length) {
      // The old matcher sends no stages - only a list of what is missing.
      var red = m.missing.filter(function (i) { return String(i.level || '').toLowerCase() === 'red'; })[0];
      var first = red || m.missing[0];
      items.push({ key: 'next:' + first.id, kind: 'next', legacy: true,
                   row: { id: first.id, label: first.label, prompt: first.suggestion_text, parts: [] },
                   label: first.label });
    }
    m.cues.forEach(function (c) {
      items.push({ key: 'cue:' + c.id, kind: 'cue', label: c.label, suggestion: c.suggestion });
    });
    return items;
  }

  /* What "N things to put right" counts. A re-opened check always (only a rulebook with
   * re-open rules sends one); a check card too when the server says check cards count
   * (CR3, Bilal 14 Dec (n): Drafters). Without either, as before. */
  function fixCount(items, countsChecks) {
    return items.filter(function (i) {
      return i.kind === 'critical' || i.kind === 'high' || i.kind === 'safety' || i.kind === 'reopened' ||
        (countsChecks === true && i.kind === 'missed');
    }).length;
  }

  function titleCase(s) {
    return String(s || '').replace(/_/g, ' ').toLowerCase().replace(/\b\w/g, function (c) { return c.toUpperCase(); });
  }

  /* Where the call has got to. The rulebook sends every section with one
   * marked current (StageTracker.update_stage). */
  function stageInfo(m) {
    var secs = m.sections || [];
    var idx = -1;
    for (var i = 0; i < secs.length; i++) { if (secs[i] && secs[i].current) { idx = i; break; } }
    var label = idx >= 0 ? (secs[idx].label || secs[idx].key || '') : titleCase(m.stage);
    return {
      label: label, index: idx, total: secs.length,
      segments: secs.map(function (s, i) {
        if (idx >= 0 && i === idx) return 'here';
        if (idx >= 0 && i < idx) return 'done';
        if (s && s.total && s.done === s.total) return 'done';
        return 'todo';
      })
    };
  }

  /* A check's parts, minus the ones the customer's answer ruled out - "no
   * partner" retires four questions about a partner, and counting them made
   * a check the advisor could never finish (SectionAccordion._caret). */
  function liveParts(row) {
    return (row && row.parts || []).filter(function (p) { return !p.na || p.done; });
  }

  function checklist(m) {
    var rows = m.checks.slice();
    var re = {};
    (m.reopened || []).forEach(function (r) { re[r.id] = r; });
    var next = rows.filter(function (c) { return !c.done && !c.urgent && !re[c.id]; })[0];
    var groups = [];
    m.still.forEach(function (r) {
      var sec = r.section_label || '';
      var g = groups.filter(function (x) { return x.section === sec; })[0];
      if (!g) { g = { section: sec, rows: [] }; groups.push(g); }
      g.rows.push(r);
    });
    return {
      stage: stageInfo(m).label,
      done: rows.filter(function (c) { return c.done; }).length,
      total: rows.length,
      rows: rows.map(function (c) { return { row: c, now: c === next, reopened: re[c.id] || null }; }),
      earlier: groups,
      earlierCount: m.still.length,
      legacy: !rows.length ? m.missing : []
    };
  }

  function mmss(t) {
    t = Math.max(0, Math.floor(Number(t) || 0));
    var mm = Math.floor(t / 60), ss = t % 60;
    return (mm < 10 ? '0' : '') + mm + ':' + (ss < 10 ? '0' : '') + ss;
  }

  function ago(sec) {
    if (sec == null || isNaN(sec)) return '';
    sec = Math.max(0, Math.floor(sec));
    return sec < 60 ? 'just now' : Math.floor(sec / 60) + ' min ago';
  }

  /* Case continuity (Bilal, 25 Oct): where something was done on an earlier call
   * of the same case - "Call 1 \u00b7 Priya Shah \u00b7 14 Oct". The server says recording;
   * an advisor says call. */
  function carriedText(c) {
    if (!c || typeof c !== 'object') return '';
    return [c.recording != null ? 'Call ' + c.recording : 'An earlier call', c.advisor || '', c.date || '']
      .filter(Boolean).join(' \u00b7 ');
  }

  /* The banner for a call that continues a case. Full while the advisor is still
   * on the first stage (DPA, asked on every call); one line once they move on, so
   * it never pushes the checklist down for the whole call. Null otherwise. */
  function caseBanner(m) {
    var c = m.caseInfo;
    if (!c || !c.continuing) return null;
    var last = c.last_call || {};
    var how = { dropped: 'dropped', reached_solutions: 'reached Solutions' }[last.how] || '';
    var when = [last.date, last.time].filter(Boolean).join(' ');
    var carried = c.carried || {};
    var nc = c.name_check;
    return {
      reference: c.reference || '',
      call: c.recording,
      last: [when ? 'Last call ' + when : 'Last call', last.advisor || '', how].filter(Boolean).join(' \u00b7 '),
      here: (c.continue_here && c.continue_here.label) || '',
      done: Number(carried.checks || 0),
      cards: Number(carried.cards || 0),
      mismatch: nc && nc.mismatch ? { callName: nc.call_name || '', caseName: nc.case_name || '' } : null,
      compact: stageInfo(m).index > 0
    };
  }

  /* ---------- CAT flags (2.9.66; Bilal's CAT requirement §8, 3 Nov) ----------
   * The recording server sends the CAT section whole on every full state:
   * `cat_section: {items: [...], done: [...]}`. Each item is one card the
   * server has worded - the panel draws it, it does not decide what it says. */

  // The four kinds of card the section draws. An item of any other kind is
  // left out rather than drawn as something it is not.
  var CAT_KINDS = { ask: 1, check: 1, unsure: 1, waiting: 1 };

  // Sheet order and headings (the approved mockup, 4 Nov): the advisor's own
  // action first, then what to ask, then what to confirm, then what CAT has.
  var CAT_GROUPS = [
    { kind: 'check', title: 'Check your action', color: 'var(--red)' },
    { kind: 'ask', title: 'To ask', color: 'var(--amb)' },
    { kind: 'unsure', title: 'Not sure which one', color: 'var(--brand)' },
    { kind: 'waiting', title: 'Waiting for CAT', color: 'var(--mute)' }
  ];

  // A flag is one item AND one occurrence, as a correction card is (cardKey):
  // the occurrence goes up when it comes back - CAT turned the answer down -
  // and then it is new again and pops again.
  function catKey(it) {
    return String(it.id) + '#' + (it.occurrence == null ? '' : it.occurrence);
  }

  // Card colour by kind: to ask is amber, the advisor's own action red, not
  // sure which one violet, waiting for CAT plain white.
  function catFamily(kind) {
    return { ask: 'high', check: 'critical', unsure: 'next', waiting: 'sent' }[kind] || 'high';
  }

  function catSection(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    var items = (Array.isArray(raw.items) ? raw.items : []).filter(function (it) {
      return it && typeof it === 'object' && String(it.id == null ? '' : it.id).trim() && CAT_KINDS[it.kind] === 1;
    });
    var done = (Array.isArray(raw.done) ? raw.done : []).filter(function (d) {
      return d && typeof d === 'object' && String(d.title || '').trim();
    });
    return { items: items, done: done };
  }

  // The flags this message brought that the call has not announced before.
  // Waiting-for-CAT items never announce themselves: there is nothing to do.
  function announceCat(m) {
    var fresh = [];
    (m.cat ? m.cat.items : []).forEach(function (it) {
      if (it.kind === 'waiting') return;
      var k = catKey(it);
      if (!m.catSeen[k]) { m.catSeen[k] = true; fresh.push(k); }
    });
    return fresh;
  }

  // Of these keys, the ones whose item is still in the section, in order.
  function catLive(m, keys) {
    var have = {};
    (m.cat ? m.cat.items : []).forEach(function (it) { have[catKey(it)] = it; });
    return (keys || []).filter(function (k) { return !!have[k]; });
  }

  /* What the bar and the sheet show. `hidden`: keys still in a pop that has
   * not landed - they are neither counted nor listed until they drop in.
   * Null on a call whose server sends no CAT section (no bar at all). */
  function catView(m, hidden) {
    if (!m.cat) return null;
    hidden = hidden || {};
    var by = { check: [], ask: [], unsure: [], waiting: [] };
    m.cat.items.forEach(function (it) { if (!hidden[catKey(it)]) by[it.kind].push(it); });
    // An answer CAT turned down comes first in its group: it was already asked
    // once, and the customer is waiting to be asked again.
    Object.keys(by).forEach(function (k) {
      by[k] = by[k].filter(function (it) { return !!it.back; }).concat(by[k].filter(function (it) { return !it.back; }));
    });
    var count = by.ask.length + by.check.length + by.unsure.length;
    var bits = [];
    if (by.ask.length) bits.push(by.ask.length + ' to ask');
    if (by.check.length) bits.push(by.check.length + ' to check');
    if (by.unsure.length) bits.push(by.unsure.length + ' to confirm');
    var summary = count ? (bits.length > 2 ? count + ' to act on' : bits.join(' · '))
      : (by.waiting.length ? by.waiting.length + ' waiting for CAT' : 'Nothing to act on');
    return {
      count: count, summary: summary, done: m.cat.done,
      groups: CAT_GROUPS.filter(function (g) { return by[g.kind].length; }).map(function (g) {
        return { kind: g.kind, title: g.title, color: g.color, items: by[g.kind] };
      })
    };
  }

  /* The pop for these keys: one flag shows its own pill and sentence; several
   * at once are ONE pop listing each by title and section (a card each would
   * cover the panel). Null when none of them is still there. */
  function catPop(m, keys) {
    var have = {};
    (m.cat ? m.cat.items : []).forEach(function (it) { have[catKey(it)] = it; });
    var items = (keys || []).map(function (k) { return have[k]; }).filter(Boolean);
    if (!items.length) return null;
    if (items.length === 1) {
      var fam = catFamily(items[0].kind);
      return { count: 1, cls: fam === 'sent' ? 'high' : fam, pill: 'New · ' + (items[0].pill || ''), text: items[0].text || '' };
    }
    return { count: items.length, cls: 'high', pill: items.length + ' new CAT flags',
             list: items.map(function (it) { return { title: it.title || '', section: it.section || '' }; }) };
  }

  return {
    catKey: catKey, catFamily: catFamily, catLive: catLive, catView: catView, catPop: catPop,
    carriedText: carriedText, caseBanner: caseBanner,
    newCall: newCall, applyMessage: applyMessage, expire: expire, secondsLeft: secondsLeft,
    attention: attention, fixCount: fixCount, stageInfo: stageInfo, checklist: checklist,
    liveParts: liveParts, cardKey: cardKey, mmss: mmss, ago: ago, titleCase: titleCase
  };
}));
