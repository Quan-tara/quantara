"""
Test readiness (29 Nov 2026): will each test have enough cases, and when?
==========================================================================
A test that waits two weeks and then turns out to have 3 cases is wasted time. This page lists every test with
how many cases it has now, how many it needs, the pace of the last 7 days and the date it will get there at that
pace — so a test that cannot finish in time is seen on day one, not on review day. Read only.
"""
import time
from datetime import datetime, timedelta, timezone

NEEDED = 40          # cases for a first, rough answer (about ±15 points on a rate) — see engine/reality.needed


def _eta(have, need, per_day, now):
    if have >= need:
        return "ready"
    if per_day is None:
        return "see note"
    if not per_day:
        return "no new cases in the last 7 days"
    return (datetime.fromtimestamp(now, timezone.utc) + timedelta(days=(need - have) / per_day)).strftime("%d %b %Y")


def _row(name, question, have, need, per_day, now, note=""):
    return {"test": name, "question": question, "cases": have, "needed": need,
            "per_day": round(per_day, 2) if per_day is not None else None,
            "ready_by": _eta(have, need, per_day, now), "note": note}


def status(session, now=None):
    now = now or time.time()
    out = []
    # 1) warnings → real damage (attention spike within 7 days; share price 5 days on)
    try:
        from engine.reality import report
        r = report(session)
        bk = (r.get("forward") or {}).get("by_kind") or {}
        warn = ("signal", "spread", "listed", "narrative")
        checked = sum((bk.get(k) or {}).get("checked") or 0 for k in warn)
        ab5 = sum((bk.get(k) or {}).get("n_abnormal_5d") or 0 for k in warn)
        lat = (r.get("forward") or {}).get("latest") or []
        recent = [f for f in lat if f.get("kind") in warn and f.get("brand") and f["ts"] >= now - 7 * 86400 and not f.get("previous")]
        pace = len(recent) / 7.0
        need = (r.get("forward") or {}).get("needed") or NEEDED
        out.append(_row("Warnings → attention", "After our warning, does the brand's public attention spike more often than on ordinary days?",
                        checked, need, pace, now, "Each warning can be checked 8 days after it was made."))
        out.append(_row("Warnings → share price (5 days)", "Does the share fall more than the market explains in the 5 days after a warning?",
                        ab5, need, pace * 0.5, now, "Only brands with a listed share (about half)."))
    except Exception as e:
        out.append(_row("Warnings → damage", "", 0, NEEDED, None, now, f"error: {e}"[:200]))
    # 2) tip chances → outcomes (finished 5-day windows of stories that started spreading)
    try:
        from engine import tipping as T
        cases, _ = T.replay(session, since=T.MEASURE_SINCE)
        started, _ = T.replay(session, since=T.MEASURE_SINCE, include_open=True)
        pace = sum(1 for c in started if c["ts"] >= now - 7 * 86400) / 7.0
        out.append(_row("Tip rule", "Do stories that start spreading tip about as often as we say?",
                        len(cases), NEEDED, pace, now,
                        "Food & drink and brand-scandal stories that start spreading; each needs 5 days to finish."))
    except Exception as e:
        out.append(_row("Tip rule", "", 0, NEEDED, None, now, f"error: {e}"[:200]))
    try:                                      # the same question on 3 years of past stories (engine/news_history)
        from engine.news_history import results as nh, progress as nhp
        h = nh(session)
        p = nhp()
        out.append(_row("Tip rule (3 years of history)", "Same question on past stories: how often do they tip, and do tipped ones hurt the share?",
                        h.get("cases") or 0, NEEDED, None, now,
                        ("running: " + p["msg"]) if p["running"] else "starts by itself at the next collector run"))
    except Exception as e:
        out.append(_row("Tip rule (3 years of history)", "", 0, NEEDED, None, now, f"error: {e}"[:200]))
    # 3) recorded-only layers
    try:
        from engine.transitions import report as tr
        t = tr(session)
        out.append(_row("Tipping-point detector", "Does the detector fire before a story tips?", t.get("stories") or 0, 20, None, now,
                        "Settled listed stories only."))
    except Exception:
        pass
    try:
        from engine.storydna import report as sd
        d = sd(session)
        out.append(_row("Story make-up", "Which story features (face, villain, identity, stage…) come before a tip?",
                        d.get("stories") or 0, 40, None, now, "Finished listed stories that were read."))
    except Exception:
        pass
    try:
        from engine.miss_audit import report as ma
        m = ma(session)
        c = sum((v or {}).get("counted") or 0 for v in (m.get("by_kind") or {}).values())
        out.append(_row("Miss check", "Of real reputational shocks, how many did we see ahead?", c, 30, None, now,
                        "Shocks since the current collection rules; business news not counted."))
    except Exception:
        pass
    try:
        from engine.beliefs import report as br
        b = br(session)
        out.append(_row("Exposed brands", "Do narratives hit the brands we named as exposed?", b.get("snapshots") or 0, 40, None, now,
                        "Narrative snapshots count once they are 7 days old (first ones about 6 Dec)."))
    except Exception:
        pass
    return {"as_of": now, "tests": out,
            "note": "needed = cases for a first, rough answer. ready_by assumes the pace of the last 7 days continues."}
