"""
Complexity science, tested on the history we have (13 Dec 2026). Recorded only: nothing here moves a score, a bet or
the index. Run with the daily prediction test (engine/predict_test) and shown in /api/predict-test.

  feedback loop      past episodes (engine/news_history): does an early share drop (abnormal return over the first ~5
                     trading days) come before MORE trouble articles about the brand in days 8–21, compared with episodes
                     that had the same coverage in days 0–7 and the same normal level? (the loop: share falls →
                     "stock plunges" stories → more people hear it)
  path dependence    a) brands: is a brand that had trouble in the 365 days before hit harder this time — more growth in
                        coverage over 5 days, a bigger 20-day share fall — than brands starting from the same size?
                     b) narratives: when a narrative comes back after a quiet week or more, does it reach its peak faster
                        than it did the first time?
  tipping detector   engine/transitions: did the "tipping point" signal fire before stories that tipped, and how often did
                     it fire on stories that did not?
  co-evolution       after a company response or correction, does the narrative change its wording — do its new stories
                     add a new twist (Shiller's mutation, engine/beliefs variant) more often than its other stories?
"""
import json
import math
import time
from datetime import date, timedelta

DAY = 86400
MIN_N = 40
MIN_SMALL = 15


def _sign_p(wins, n):
    """One-sided binomial p: at least `wins` of n by chance (coin)."""
    if n == 0:
        return 1.0
    return max(0.0001, round(sum(math.comb(n, k) for k in range(wins, n + 1)) / 2 ** n, 4))


# ───────────────────────────── feedback loop ─────────────────────────────
def _series(session):
    from engine.news_history import HistSeries
    out = {}
    for brand, ser in session.query(HistSeries.brand, HistSeries.series).filter(HistSeries.status == "OK").all():
        try:
            for d, v in (json.loads(ser or "{}") or {}).items():
                out.setdefault(brand, {})[d] = out.setdefault(brand, {}).get(d, 0) + int(v or 0)
        except Exception:
            continue
    return out


def _span(ser, day0, a, b):
    d = date.fromisoformat(day0)
    return sum(ser.get((d + timedelta(days=k)).isoformat(), 0) for k in range(a, b + 1))


def test_feedback_loop(session, now):
    from engine.news_history import HistEpisode
    from engine.predict_test import stratified
    ser = _series(session)
    rows = []
    for e in session.query(HistEpisode).filter(HistEpisode.status == "OK", HistEpisode.ab5.isnot(None)).all():
        s = ser.get(e.brand)
        if not s:
            continue
        try:
            if date.fromisoformat(e.day) + timedelta(days=21) > date.fromtimestamp(now):
                continue
        except ValueError:
            continue
        early, later = _span(s, e.day, 0, 7), _span(s, e.day, 8, 21)
        rows.append((-float(e.ab5), later, early, float(e.normal or 0)))
    out = {"what": "past episodes: an early share drop (first ~5 trading days) vs trouble articles in days 8–21, "
                   "among episodes with the same coverage in days 0–7 and the same normal level", "cases": len(rows)}
    if len(rows) < MIN_N:
        return out | {"verdict": f"collecting — {len(rows)} episodes with both share and daily articles, {MIN_N} needed"}
    drop, later, early, normal = zip(*rows)
    r, p, _ = stratified(drop, later, [early, normal])
    v = (f"supported: a bigger early share drop comes before more coverage later (extra {r:+.2f}, p {p}) — the loop "
         "share → news → narrative is there" if r >= 0.1 and p < 0.05 else
         f"not shown: an early share drop adds {r:+.2f} to later coverage beyond the early coverage (p {p})")
    return out | {"drop_beyond_early_coverage": r, "p": p, "verdict": v}


# ───────────────────────────── path dependence ─────────────────────────────
def test_path_brands(session, now):
    from engine.news_history import HistEpisode
    from engine.predict_test import stratified
    eps = [e for e in session.query(HistEpisode).filter(HistEpisode.status == "OK", HistEpisode.by_day.isnot(None)).all()
           if (e.start or 0) >= 1]
    by_brand = {}
    for e in eps:
        by_brand.setdefault(e.brand, []).append(e)
    rows = []
    for brand, es in by_brand.items():
        es.sort(key=lambda e: e.day)
        for i, e in enumerate(es):
            d = date.fromisoformat(e.day)
            prior = sum(1 for x in es[:i] if 14 < (d - date.fromisoformat(x.day)).days <= 365)
            try:
                final = json.loads(e.by_day)[-1]
            except Exception:
                continue
            rows.append((prior, e.start, final / max(e.start, 1), None if e.ab20 is None else -float(e.ab20)))
    out = {"what": "past episodes: a brand with trouble in the 365 days before vs how this episode went, among episodes "
                   "starting from the same size", "cases": len(rows), "with_past_trouble": sum(1 for r in rows if r[0])}
    if len(rows) < MIN_N or out["with_past_trouble"] < MIN_SMALL:
        return out | {"verdict": f"collecting — {len(rows)} episodes, {out['with_past_trouble']} with earlier trouble "
                                 f"({MIN_N} and {MIN_SMALL} needed)"}
    prior, start, growth, fall = zip(*rows)
    rg, pg, _ = stratified([1 if x else 0 for x in prior], growth, [start])
    pr = [(a, b, c) for a, b, c in zip(prior, start, fall) if c is not None]
    rf, pf = None, None
    if len(pr) >= MIN_N:
        a, b, c = zip(*pr)
        rf, pf, _ = stratified([1 if x else 0 for x in a], c, [b])
    parts = [(f"coverage grows more for brands with a past (extra {rg:+.2f}, p {pg})" if rg >= 0.1 and pg < 0.05 else
              f"coverage growth: no clear difference ({rg:+.2f}, p {pg})")]
    if rf is not None:
        parts.append(f"share falls more for brands with a past (extra {rf:+.2f}, p {pf})" if rf >= 0.1 and pf < 0.05 else
                     f"share: no clear difference ({rf:+.2f}, p {pf})")
    sup = any(s.startswith(("coverage grows", "share falls")) for s in parts)
    return out | {"growth_beyond_size": rg, "p_growth": pg, "share_fall_beyond_size": rf, "p_share": pf,
                  "verdict": ("supported: " if sup else "not shown: ") + "; ".join(parts)}


def _spells(daily):
    """Active stretches separated by 7+ quiet days → [(start index, end index)]."""
    out, start, quiet = [], None, 0
    for i, v in enumerate(daily):
        if v:
            if start is None or quiet >= 7:
                if start is not None:
                    out.append((start, last))
                start = i
            last, quiet = i, 0
        else:
            quiet += 1
    if start is not None:
        out.append((start, last))
    return out


def test_path_narratives(session, now):
    from engine.shiller_tests import _per_belief_ts
    by = _per_belief_ts(session, now - 365 * DAY)
    pairs = []
    for bid, tss in by.items():
        d0 = math.floor(min(tss) / DAY)
        n = math.floor(now / DAY) - d0 + 1
        daily = [0] * n
        for t in tss:
            daily[math.floor(t / DAY) - d0] += 1
        sp = [s for s in _spells(daily) if sum(daily[s[0]:s[1] + 1]) >= 2]
        if len(sp) < 2:
            continue

        def rise(s):
            seg = daily[s[0]:s[1] + 1]
            return seg.index(max(seg)), max(seg)
        r1, p1 = rise(sp[0])
        for s in sp[1:]:
            if s[1] >= n - 2:
                continue                                  # still running: its peak may be ahead
            r2, p2 = rise(s)
            pairs.append((r1, r2, p1, p2))
    out = {"what": "narratives that came back after a quiet week or more: days to reach the peak, first time vs return",
           "returns": len(pairs)}
    if len(pairs) < MIN_SMALL:
        return out | {"verdict": f"collecting — {len(pairs)} finished returns, {MIN_SMALL} needed"}
    faster = sum(1 for a, b, _, _ in pairs if b < a)
    slower = sum(1 for a, b, _, _ in pairs if b > a)
    higher = sum(1 for _, _, a, b in pairs if b > a)
    lower = sum(1 for _, _, a, b in pairs if b < a)
    p_fast = _sign_p(faster, faster + slower)
    out |= {"return_faster": faster, "return_slower": slower, "return_higher": higher, "return_lower": lower,
            "p_faster": p_fast}
    v = (f"supported: returns reached their peak faster than the first time in {faster} of {faster + slower} cases "
         f"(p {p_fast}) — the old narrative is remembered" if p_fast < 0.05 else
         f"not shown: returns were faster in {faster}, slower in {slower} (p {p_fast})")
    return out | {"verdict": v}


# ───────────────────────────── tipping detector ─────────────────────────────
def test_tipping_detector(session, now):
    from engine.transitions import report
    r = report(session)
    out = {"what": "finished 'Will it tip?' stories: did the tipping-point signal fire before the ones that tipped, and on "
                   "how many that did not?", "stories": r["stories"], "both": r["both"], "missed": r["rule_only"],
           "false_alarms": r["signal_only"], "neither": r["neither"], "median_lead_h": r["median_lead_h"]}
    tipped = r["both"] + r["rule_only"]
    calm = r["signal_only"] + r["neither"]
    if r["stories"] < 20 or not tipped or not calm:
        return out | {"verdict": f"collecting — {r['stories']} finished stories with readings, 20 needed (both kinds)"}
    caught, alarm = r["both"] / tipped, r["signal_only"] / calm
    out |= {"caught": round(caught, 3), "false_alarm_rate": round(alarm, 3)}
    if caught >= alarm + 0.25:
        v = (f"useful: it fired on {caught:.0%} of stories that tipped and {alarm:.0%} of those that did not"
             + (f", a median {r['median_lead_h']} h before the rule" if r["median_lead_h"] else ""))
    else:
        v = f"not useful yet: it fired on {caught:.0%} of tipped stories and {alarm:.0%} of the others"
    return out | {"verdict": v}


# ───────────────────────────── co-evolution ─────────────────────────────
def test_coevolution(session, now):
    from engine import beliefs as B
    from engine.impact import ResponseEvent
    evs = [e for e in session.query(ResponseEvent).filter(ResponseEvent.kind.in_(("company", "correction")),
                                                          ResponseEvent.belief_id.isnot(None)).all()
           if e.ts + 7 * DAY <= now]
    links = {}
    for bid, ts, var in (session.query(B.BeliefLink.belief_id, B.BeliefLink.ts, B.BeliefLink.variant)
                         .filter(B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= now - 120 * DAY).all()):
        r = B._resolve(session, bid)
        if r is not None:
            links.setdefault(r.id, []).append((ts, bool(var)))
    after_n = after_v = other_n = other_v = 0
    used = 0
    for e in evs:
        r = B._resolve(session, e.belief_id)
        ls = links.get(r.id if r else None) or []
        aft = [v for t, v in ls if e.ts < t <= e.ts + 7 * DAY]
        oth = [v for t, v in ls if not (e.ts - DAY < t <= e.ts + 7 * DAY)]
        if not aft or not oth:
            continue
        used += 1
        after_n += len(aft); after_v += sum(aft)
        other_n += len(oth); other_v += sum(oth)
    out = {"what": "after a company response or correction: share of the narrative's new stories that add a new twist, "
                   "vs its other stories", "responses": used}
    if used < MIN_SMALL:
        return out | {"verdict": f"collecting — {used} responses with stories before and after, {MIN_SMALL} needed"}
    a, o = after_v / after_n, other_v / other_n
    out |= {"new_twist_after": round(a, 3), "new_twist_otherwise": round(o, 3)}
    v = (f"supported: after a response {a:.0%} of its stories add a new twist, against {o:.0%} otherwise — the "
         "narrative adapts to the company" if a >= o + 0.1 else
         f"not shown: {a:.0%} new twists after a response, {o:.0%} otherwise")
    return out | {"verdict": v}
