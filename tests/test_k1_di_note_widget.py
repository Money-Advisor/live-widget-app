# -*- coding: utf-8 -*-
"""K1 / H7.3 on the widget (Bilal's v4, 17 Dec 2026): the note under the DI shows whenever
the server sends one - also with a figure.

"Don't hide the DI. Show it from the other lines, marked 'check: Relay share not known'"
(K1); "A line with a figure never hides the DI. Count it at its figure and mark the DI
'check [line]'" (H7.3). The server sends that DI WITH its value and the note
(ie_panel.shown_di / di_check, server 9d20ae5); until this change the widget drew the note
only while the DI was pending, so the advisor never saw "check: ...". The dashboard already
shows it whenever it is sent. A settled DI comes with no note, and draws exactly as before.

The classic panel (main.IEPanel) is tested here; the Focus page (focus/app.js) by its
screenshots (focus_dev scenarios k1-di-check, k1-di-check-long, k1-di-pending-note).
Sample wording only.
"""
import os
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1]
# The server's own code builds one message below; an older server checkout beside the
# widget has no K1, and that test is skipped. SPARKFLOW_SERVER points at another checkout.
SRV = Path(os.environ.get("SPARKFLOW_SERVER") or APP.parent / "live-widget-server")
sys.path.insert(0, str(APP))
sys.path.insert(0, str(SRV))

from PyQt6.QtCore import Qt                                    # noqa: E402
from PyQt6.QtWidgets import QApplication, QLabel               # noqa: E402

app = QApplication.instance() or QApplication([])

import main as m                                               # noqa: E402

NOTE = "check: Child Benefit share not known"


def msg(di):
    """An ie_panel message in the shape ie_panel.panel_payload sends."""
    return {"type": "ie_panel", "visible": True, "view": "expenditure", "solutions": False,
            "header": {"household": "2 adults, 1 child", "vehicles": "1", "affordability": "Pending"},
            "income": {"total": 1840, "text": "£1,840", "amber": False, "groups": []},
            "expenditure": {"total": 1428, "text": "£1,428", "amber": False, "groups": []},
            "di": di, "audio_ts": None}


def panel(di):
    p = m.IEPanel()
    p.apply(msg(di))
    p.resize(340, 900)
    p.show()
    for _ in range(8):
        app.processEvents()
    return p


def label(p, text):
    found = [lab for lab in p.findChildren(QLabel) if lab.text() == text]
    assert len(found) <= 1
    return found[0] if found else None


def summary_texts(p):
    """Every text in the totals-and-DI box, top to bottom."""
    from PyQt6.QtWidgets import QFrame
    box = p.findChild(QFrame, "ieSum")
    return [lab.text() for lab in box.findChildren(QLabel) if lab.text()]


def test_a_di_with_a_figure_and_a_check_note_shows_the_note_under_it():
    p = panel({"shown": True, "value": 412.0, "text": "£412", "note": NOTE})
    assert summary_texts(p)[-3:] == ["Disposable income", "£412", NOTE]
    note = label(p, NOTE)
    assert m.IEPanel.AMBER in note.styleSheet() and "font-size:11px" in note.styleSheet()
    assert note.alignment() & Qt.AlignmentFlag.AlignRight


def test_the_figure_itself_draws_as_a_settled_di_does():
    with_note = label(panel({"shown": True, "value": 412.0, "text": "£412", "note": NOTE}), "£412")
    without = label(panel({"shown": True, "value": 412.0, "text": "£412", "note": None}), "£412")
    assert with_note.styleSheet() == without.styleSheet()
    assert "font-size:14px" in with_note.styleSheet() and m.IEPanel.AMBER not in with_note.styleSheet()


def test_OPPOSITE_a_settled_di_has_no_note_and_nothing_under_it():
    from PyQt6.QtWidgets import QFrame
    p = panel({"shown": True, "value": 412.0, "text": "£412", "note": None})
    box = p.findChild(QFrame, "ieSum")
    # Every label, blank ones too: an empty line under the DI would still move the panel.
    assert [lab.text() for lab in box.findChildren(QLabel)] == [
        "Total income", "£1,840", "Total outgoings", "£1,428", "Disposable income", "£412"]


def test_a_pending_di_shows_its_note_as_before():
    p = panel({"shown": True, "value": None, "text": "Pending recalculation",
               "note": "Council tax not heard"})
    assert summary_texts(p)[-3:] == ["Disposable income", "Pending recalculation",
                                     "Council tax not heard"]
    assert m.IEPanel.AMBER in label(p, "Council tax not heard").styleSheet()


def test_OPPOSITE_a_note_never_shows_before_the_di_does():
    p = panel({"shown": False, "value": None, "text": "Pending recalculation", "note": NOTE})
    texts = [lab.text() for lab in p.findChildren(QLabel)]
    assert "Disposable income" not in texts and NOTE not in texts


def test_a_note_after_a_pending_one_replaces_it_and_one_without_takes_it_away():
    p = m.IEPanel()
    p.apply(msg({"shown": True, "value": None, "text": "Pending recalculation",
                 "note": "Council tax not heard"}))
    p.apply(msg({"shown": True, "value": 412.0, "text": "£412", "note": NOTE}))
    texts = [lab.text() for lab in p.findChildren(QLabel)]
    assert NOTE in texts and "Council tax not heard" not in texts
    p.apply(msg({"shown": True, "value": 412.0, "text": "£412", "note": None}))
    texts = [lab.text() for lab in p.findChildren(QLabel)]
    assert NOTE not in texts and "£412" in texts


def test_the_servers_own_k1_message_shows_its_note():
    """Built by the server's code: a shared income, its share not said (K1)."""
    P = pytest.importorskip("ie_panel")
    if not hasattr(P, "di_check"):
        pytest.skip("the server checkout beside the widget predates K1 (SPARKFLOW_SERVER)")
    L = P.Ledger()
    q = {"period": "monthly", "quote": "q"}
    L.apply([dict(q, kind="figure", side="income", group="earnings", item="wages", amount=1500),
             dict(q, kind="figure", side="expenditure", group="home_and_contents", item="rent",
                  amount=600)], 10.0)
    L.apply([dict(q, kind="figure", side="income", group="earnings", item="other_earnings",
                  amount=400, quote="Me and my mate split that £400.")], 20.0)
    L.apply([{"kind": "advisor_total", "which": "disposable", "amount": 900, "quote": "q"}], 30.0)
    sent = P.panel_payload(L, True, "expenditure", False)
    assert sent["di"]["value"] == 900 and sent["di"]["note"] == "check: Other earnings share not known"
    p = m.IEPanel()
    p.apply(dict(sent, audio_ts=None))
    texts = [lab.text() for lab in p.findChildren(QLabel)]
    assert sent["di"]["text"] in texts and "check: Other earnings share not known" in texts
