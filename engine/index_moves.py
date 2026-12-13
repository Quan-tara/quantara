"""
Why did the index move? (13 Dec 2026)
=====================================
Every Food Reputation Index reading already stores its safety part, its social part and the stories behind the social
part. This module reads them back and, for each big move of the last days, says what moved it:

  move      the biggest rises and falls (≥ MOVE_PTS index points within MOVE_WINDOW_H hours), at most one per half day
  halves    how much of the move came from safety and how much from social (each counts half)
  stories   for the social half: the stories whose weight changed the most between the low and the high, in index points
            (a story among the top TOP_N adds weighted / TOP_N to social, half of that to the index)
  narratives  when the narrative index has taken over the social half, the narratives whose share changed the most
  safety    the safety half's lead story at the high, when safety moved
  missing   readings where the social half was missing (its data older than 2 h, e.g. a stalled collector): the index
            then shows safety alone, so it drops by about half without anything happening in the world

Read-only: nothing here changes the index.
"""

import json
import time

from engine.reputation import TOP_N

DAY = 86400
MOVE_PTS = 8.0
MOVE_WINDOW_H = 12
SPACING_H = 12
MAX_MOVES = 6
HALF = 0.5


def _ticks(session, since, until):
    from db.models import ReputationTick
    return [{"id": i, "ts": ts, "v": v, "sa": sa, "so": so} for i, ts, v, sa, so in
            session.query(ReputationTick.id, ReputationTick.ts, ReputationTick.value, ReputationTick.safety,
                          ReputationTick.social).filter(ReputationTick.ts >= since, ReputationTick.ts <= until).order_by(ReputationTick.ts).all()]


def find_moves(ticks):
    """[(low tick, high tick, change)] — for each reading, the biggest change from a reading in the hours before it;
    the largest first, never two within SPACING_H of each other. Readings without a social half are skipped, so a gap
    is reported as missing data, not as a move."""
    full = [t for t in ticks if t["so"] is not None and t["sa"] is not None]
    cand = []
    j = 0
    for i, t in enumerate(full):
        while full[j]["ts"] < t["ts"] - MOVE_WINDOW_H * 3600:
            j += 1
        best = None
        for a in full[j:i]:
            d = t["v"] - a["v"]
            if best is None or abs(d) > abs(best[2]):
                best = (a, t, d)
        if best and abs(best[2]) >= MOVE_PTS:
            cand.append(best)
    cand.sort(key=lambda x: -abs(x[2]))
    out = []
    for a, b, d in cand:
        if all(abs(b["ts"] - o[1]["ts"]) >= SPACING_H * 3600 for o in out):
            out.append((a, b, d))
        if len(out) >= MAX_MOVES:
            break
    return sorted(out, key=lambda x: x[1]["ts"])


def gaps(ticks):
    """Stretches of readings with no social half: [{from, to, readings}]."""
    out, cur = [], None
    for t in ticks:
        if t["so"] is None:
            if cur is None:
                cur = {"from": t["ts"], "to": t["ts"], "readings": 0}
            cur["to"] = t["ts"]
            cur["readings"] += 1
        elif cur is not None:
            out.append(cur)
            cur = None
    if cur is not None:
        out.append(cur)
    return out


def _top(session, tid):
    from db.models import ReputationTick
    r = session.query(ReputationTick.top).filter(ReputationTick.id == tid).first()
    try:
        return json.loads(r[0] or "[]") if r else []
    except Exception:
        return []


def story_drivers(top_a, top_b, n=5):
    """The stories whose share of the index changed most from reading a to reading b, in index points."""
    def share(top):
        rows = sorted(top, key=lambda x: -(x.get("weighted") or 0))[:TOP_N]
        return {x["sid"]: (HALF * (x.get("weighted") or 0) / TOP_N, x) for x in rows if (x.get("weighted") or 0) > 0}
    a, b = share(top_a), share(top_b)
    rows = []
    for sid in set(a) | set(b):
        pa, xa = a.get(sid, (0.0, None))
        pb, xb = b.get(sid, (0.0, None))
        x = xb or xa
        rows.append({"title": x.get("title"), "company": x.get("company"), "sid": sid, "index_points": round(pb - pa, 2),
                     "how": f"new in the top {TOP_N}" if sid not in a else f"left the top {TOP_N}" if sid not in b else
                            "grew" if pb > pa else "shrank",
                     "outlets": x.get("outlets"), "posts": x.get("posts"), "checked_by": x.get("check")})
    rows = [r for r in rows if abs(r["index_points"]) >= 0.05]          # unchanged stories explain nothing
    rows.sort(key=lambda r: -abs(r["index_points"]))
    return rows[:n]


def narrative_drivers(session, ts_a, ts_b, n=5):
    """When the narrative index runs the social half: the narratives whose share moved most (in shares of its total)."""
    from engine.impact import NarrativeIndexTick
    def near(ts):
        return (session.query(NarrativeIndexTick).filter(NarrativeIndexTick.ts <= ts + 900)
                .order_by(NarrativeIndexTick.ts.desc()).first())
    ta, tb = near(ts_a), near(ts_b)
    if not ta or not tb:
        return []
    def shares(t):
        try:
            parts = json.loads(t.parts or "[]")
        except Exception:
            parts = []
        tot = sum(p.get("contribution") or 0 for p in parts) or 1.0
        return {p["id"]: ((p.get("contribution") or 0) / tot, p.get("name")) for p in parts}
    a, b = shares(ta), shares(tb)
    rows = [{"narrative": (b.get(k) or a.get(k))[1], "id": k,
             "share_change": round(100 * ((b.get(k) or (0, ""))[0] - (a.get(k) or (0, ""))[0]), 1)} for k in set(a) | set(b)]
    rows.sort(key=lambda r: -abs(r["share_change"]))
    return rows[:n]


def _safety_lead(session, ts):
    from db.models import IndexTick
    r = (session.query(IndexTick.headlines).filter(IndexTick.ts <= ts + 900, IndexTick.headlines.isnot(None))
         .order_by(IndexTick.ts.desc()).first())
    try:
        st = (json.loads(r[0]) or {}).get("stories") or [] if r else []
        return st[0].get("title") if st and isinstance(st[0], dict) else (st[0] if st else None)
    except Exception:
        return None


def _when(ts):
    return time.strftime("%a %d %b %H:%M UTC", time.gmtime(ts))


def explain(session, days=7, now=None):
    now = now or time.time()
    try:                                   # readings under today's index rules only: a change of rules is not a move
        from engine.reputation import index_start
        start = index_start(session)
    except Exception:
        session.rollback()
        start = 0.0
    ticks = _ticks(session, max(now - days * DAY, start), now)
    if len(ticks) < 2:
        return {"moves": [], "missing_social": [], "note": "not enough readings yet"}
    switched = False
    try:
        from engine.impact import IndexSwitch
        switched = session.get(IndexSwitch, 1) is not None
    except Exception:
        session.rollback()
    moves = []
    for a, b, d in find_moves(ticks):
        d_sa, d_so = HALF * (b["sa"] - a["sa"]), HALF * (b["so"] - a["so"])
        m = {"from": _when(a["ts"]), "to": _when(b["ts"]), "index": [round(a["v"], 1), round(b["v"], 1)],
             "change": round(d, 1), "from_safety": round(d_sa, 1), "from_social": round(d_so, 1),
             "mainly": "social" if abs(d_so) >= abs(d_sa) else "safety"}
        if switched:
            m["narratives"] = narrative_drivers(session, a["ts"], b["ts"])
        else:
            m["stories"] = story_drivers(_top(session, a["id"]), _top(session, b["id"]))
        if abs(d_sa) >= 2:
            m["safety_lead_story"] = _safety_lead(session, b["ts"])
        parts = [f"{'Rose' if d > 0 else 'Fell'} {abs(d):.1f} points ({m['index'][0]} → {m['index'][1]}), "
                 f"{abs(d_so):.1f} from social, {abs(d_sa):.1f} from safety."]
        top = [s for s in m.get("stories", []) if (s["index_points"] > 0) == (d > 0)][:3]
        if top:
            parts.append("Mostly: " + "; ".join(f"“{(s['title'] or '')[:90]}” ({s['index_points']:+.1f}, {s['how']})"
                                                 for s in top) + ".")
        nar = [x for x in m.get("narratives", []) if (x["share_change"] > 0) == (d > 0)][:3]
        if nar:
            parts.append("Mostly the narratives: " + "; ".join(f"“{x['narrative']}” ({x['share_change']:+.0f}% of the total)" for x in nar) + ".")
        m["in_short"] = " ".join(parts)
        moves.append(m)
    g = gaps(ticks)
    missing = [{"from": _when(x["from"]), "to": _when(x["to"]), "readings": x["readings"]} for x in g]
    n_missing = sum(x["readings"] for x in g)
    return {"days": days, "readings": len(ticks), "social_from": "narrative index" if switched else f"top {TOP_N} stories",
            "moves": moves, "missing_social": missing[-10:],
            "missing_social_share": round(100 * n_missing / len(ticks), 1),
            "note": (f"Moves of {MOVE_PTS:g}+ points within {MOVE_WINDOW_H} h. Story points = the story's share of the "
                     f"index (weighted / {TOP_N} in the social half, which counts half). When the social half is missing, the "
                     "index shows safety alone — those readings are listed, not explained as moves.")}
