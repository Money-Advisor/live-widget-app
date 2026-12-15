# -*- coding: utf-8 -*-
"""CR3 (Bilal, 14 Dec 2026): the end-of-call summary shows each missed check's why, where
the server had one written (session_summary's check_info). Whichever comes first - the
summary card or the server's message - the rows get their why; none from an earlier call.
The controller methods are called on a stand-in: no window, no registry."""
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import focus_ui                                              # noqa: E402

FC = focus_ui.FocusController


def controller(summary=None):
    c = SimpleNamespace(summary=summary, sent=[], _summary_why={})
    c._send = lambda x: c.sent.append(x)
    c._add_summary_whys = lambda: FC._add_summary_whys(c)
    return c


def score_summary():
    return {"mode": "score", "score": 0.8, "duration": 300, "saved": False, "covered": [],
            "missed": [{"label": "DI given and affordability asked", "section": "Affordability"},
                       {"label": "Payment date agreed", "section": "Affordability"}]}


MSG = {"type": "session_summary", "score": 0.8, "missing": ["dr.aff", "dr.pay"],
       "check_info": {"dr.aff": {"label": "DI given and affordability asked", "section": "Affordability",
                                 "why": "Re-opened: the DI changed from £205 to £185."},
                      "dr.pay": {"label": "Payment date agreed", "section": "Affordability"}}}


def test_the_message_after_the_card_adds_the_why_and_redraws():
    c = controller(score_summary())
    FC._on_server_message(c, MSG)
    assert c.summary["missed"][0]["why"] == "Re-opened: the DI changed from £205 to £185."
    assert "why" not in c.summary["missed"][1], "no why written for it: none shown"
    assert c.sent == [{"kind": "summary", "data": c.summary}], "the page is sent the summary again"


def test_the_message_before_the_card_is_used_when_the_card_comes():
    c = controller(None)
    FC._on_server_message(c, MSG)
    assert c.sent == [], "nothing to draw yet"
    c.summary = score_summary()
    assert FC._add_summary_whys(c) is True
    assert c.summary["missed"][0]["why"].startswith("Re-opened:")


def test_a_summary_message_is_never_forwarded_to_the_page_as_a_call_message():
    c = controller(None)
    FC._on_server_message(c, MSG)
    assert not any(x.get("kind") == "msg" for x in c.sent)


def test_without_whys_nothing_changes():
    c = controller(score_summary())
    FC._on_server_message(c, dict(MSG, check_info={"dr.aff": {"label": "DI given and affordability asked"}}))
    assert c.sent == [] and all("why" not in r for r in c.summary["missed"])
    assert FC._add_summary_whys(controller({"mode": "saved_only"})) is False
