"""
Meaning and transmission, tested on the history we have (13 Dec 2026). Recorded only: nothing here moves a score, a
bet or the index. Run with the daily prediction test (engine/predict_test) and shown in /api/predict-test.

  meaning → spreading   each meaning reading of a narrative (engine/meaning, the 7 dimensions): does a dimension come
                        before MORE stories in the next 3 days, among narratives just as big (same stories in the last 3
                        days, same number of posts read)? Ten dimensions are tested at once, so one can look "real" by
                        luck: a dimension counts only below p 0.005 (0.05 ÷ 10, the Bonferroni correction).
  meaning → damage      live brand hits (engine/impact.ImpactHit) with their 20 trading days behind them: the narrative's
                        meaning reading at the hit vs how far the share fell. Framework expectation: betrayal and the
                        will to act matter more than anger.
  crisis responses      past episodes whose headlines carry a response by the company (engine/loss.HistResponse) plus
                        live hits: do episodes after "rebuild" (apologise, fix) lose less than after "deny" or
                        "diminish"? (SCCT, Coombs 2007) p from shuffling the labels.
  switching costs       past episodes by the brand's switching cost (engine/loss.SwitchCost, read from facts): do brands
                        customers cannot easily leave lose less than brands with many close alternatives?
"""
import json
import random
import statistics
import time
from datetime import datetime, timezone

DAY = 86400
MIN_N = 40
MIN_GROUP = 8
DIMS = ("anger", "disgust", "fear", "amusement", "arousal", "betrayal", "mockery", "agree", "identity", "action")
BONFERRONI = 0.05 / len(DIMS)


def _perm_diff(a, b, perms=2000, seed=5):
    """Difference of means a − b and a one-sided p (a > b) from shuffling the labels."""
    diff = statistics.mean(a) - statistics.mean(b)
    rng = random.Random(seed)
    pool, na = list(a) + list(b), len(a)
    hit = 0
    for _ in range(perms):
        rng.shuffle(pool)
        if statistics.mean(pool[:na]) - statistics.mean(pool[na:]) >= diff:
            hit += 1
    return round(diff, 2), round((hit + 1) / (perms + 1), 4)


def _ticks(session):
    from engine import beliefs as B
    from engine.meaning import MeaningTick
    out = []
    for t in session.query(MeaningTick).filter(MeaningTick.dims.isnot(None)).all():
        try:
            d = json.loads(t.dims)
        except Exception:
            continue
        r = B._resolve(session, t.belief_id)
        if r is not None and isinstance(d, dict):
            out.append((r.id, t.ts, t.posts, d))
    return out


# ───────────────────────────── meaning → spreading ─────────────────────────────
def test_meaning_spread(session, now):
    from engine.predict_test import stratified
    from engine.shiller_tests import _per_belief_ts
    ticks = [t for t in _ticks(session) if t[1] + 3 * DAY <= now]
    st = _per_belief_ts(session, now - 90 * DAY)
    rows = []
    for bid, ts, posts, d in ticks:
        tss = st.get(bid) or []
        rows.append((d, sum(1 for x in tss if ts - 3 * DAY <= x < ts), sum(1 for x in tss if ts <= x < ts + 3 * DAY), posts))
    out = {"what": "meaning readings: each dimension vs the narrative's stories in the next 3 days, among narratives just "
                   "as big; a dimension counts below p 0.005 (ten tested at once)", "readings": len(rows)}
    if len(rows) < MIN_N:
        return out | {"verdict": f"collecting — {len(rows)} readings with 3 days behind them, {MIN_N} needed"}
    l3 = [r[1] for r in rows]
    nxt = [r[2] for r in rows]
    posts = [r[3] for r in rows]
    by = {}
    for k in DIMS:
        x = [float(r[0].get(k) or 0) for r in rows]
        if len(set(x)) < 3:
            continue
        r_, p, _ = stratified(x, nxt, [l3, posts])
        by[k] = {"beyond_size": r_, "p": p}
    out["by_dimension"] = by
    real = sorted((k for k, v in by.items() if v["beyond_size"] >= 0.1 and v["p"] < BONFERRONI),
                  key=lambda k: -by[k]["beyond_size"])
    if real:
        v = "supported: " + ", ".join(f"{k} (extra {by[k]['beyond_size']:+.2f}, p {by[k]['p']})" for k in real) + \
            " comes before more stories, beyond size"
    else:
        top = max(by, key=lambda k: by[k]["beyond_size"]) if by else None
        v = ("not shown: no dimension predicts spreading beyond size once ten are tested"
             + (f" (closest: {top} {by[top]['beyond_size']:+.2f}, p {by[top]['p']})" if top else ""))
    return out | {"verdict": v}


# ───────────────────────────── meaning → damage ─────────────────────────────
def test_meaning_damage(session, now):
    from engine.impact import ImpactHit
    from engine.predict_test import spearman
    ticks = _ticks(session)
    by_b = {}
    for bid, ts, _p, d in ticks:
        by_b.setdefault(bid, []).append((ts, d))
    rows = []
    for h in session.query(ImpactHit).filter(ImpactHit.done == 1, ImpactHit.ab20.isnot(None)).all():
        t0 = datetime.fromisoformat(h.day0).replace(tzinfo=timezone.utc).timestamp()
        before = [d for ts, d in sorted(by_b.get(h.belief_id, [])) if ts <= t0 + DAY]
        if before:
            rows.append((before[-1], -float(h.ab20)))
    out = {"what": "live brand hits with 20 trading days behind them: the narrative's meaning at the hit vs how far the "
                   "share fell (framework: betrayal and action matter more than anger)", "hits": len(rows)}
    if len(rows) < MIN_GROUP * 2:
        return out | {"verdict": f"collecting — {len(rows)} brand hits with a meaning reading and 20 days behind them, "
                                 f"{MIN_GROUP * 2} needed (the first come in late December)"}
    fall = [r[1] for r in rows]
    by = {k: spearman([float(r[0].get(k) or 0) for r in rows], fall) for k in ("betrayal", "action", "anger", "mockery", "identity")}
    out["link_to_share_fall"] = by
    lead = max(by, key=lambda k: by[k])
    v = (f"strongest link to the share fall: {lead} ({by[lead]:+.2f}); betrayal {by['betrayal']:+.2f}, action "
         f"{by['action']:+.2f}, anger {by['anger']:+.2f} — " +
         ("as the framework expects" if max(by["betrayal"], by["action"]) > by["anger"] + 0.1 else
          "not the order the framework expects") + f" ({len(rows)} hits, early)")
    return out | {"verdict": v}


# ───────────────────────────── crisis responses ─────────────────────────────
def test_crisis_responses(session, now):
    from engine.loss import HistResponse, TRADING_20
    from engine.news_history import HistEpisode
    from engine.impact import ImpactHit, ResponseEvent
    from engine.beliefs import bkey
    by = {}
    for st, ab in (session.query(HistResponse.strategy, HistEpisode.ab20)
                   .join(HistEpisode, HistEpisode.id == HistResponse.episode_id).filter(HistEpisode.ab20.isnot(None)).all()):
        by.setdefault(st, []).append(float(ab))
    evs = session.query(ResponseEvent).filter(ResponseEvent.kind == "company").all()
    for h in session.query(ImpactHit).filter(ImpactHit.done == 1, ImpactHit.ab20.isnot(None)).all():
        d0 = datetime.fromisoformat(h.day0).replace(tzinfo=timezone.utc).timestamp()
        st = next((e.strategy for e in evs if e.strategy and bkey(e.brand) == bkey(h.brand)
                   and d0 <= e.ts <= d0 + TRADING_20 * DAY), "none")
        by.setdefault(st, []).append(float(h.ab20))
    rebuild = by.get("rebuild", [])
    defend = by.get("deny", []) + by.get("diminish", [])
    out = {"what": "past and live episodes: 20-day share move after a 'rebuild' response (apologise, fix) vs after "
                   "'deny' or 'diminish' (SCCT)",
           "by_response": {k: {"cases": len(v), "mean_20d": round(statistics.mean(v), 2)} for k, v in sorted(by.items()) if v}}
    if len(rebuild) < MIN_GROUP or len(defend) < MIN_GROUP:
        return out | {"verdict": f"collecting — {len(rebuild)} rebuild and {len(defend)} deny/diminish episodes, "
                                 f"{MIN_GROUP} each needed"}
    diff, p = _perm_diff(rebuild, defend)
    out |= {"rebuild_minus_defend_points": diff, "p": p}
    v = (f"supported: after apologising or fixing, shares did {diff:+.1f} points better over 20 days than after denying "
         f"or playing it down (p {p})" if diff > 0 and p < 0.05 else
         f"not shown: rebuild vs deny/diminish {diff:+.1f} points (p {p})")
    return out | {"verdict": v}


# ───────────────────────────── switching costs ─────────────────────────────
def test_switching(session, now):
    from engine.loss import SwitchCost, SWITCH_V
    from engine.news_history import HistEpisode
    lv = {b: l for b, l, v in session.query(SwitchCost.brand, SwitchCost.level, SwitchCost.v).all() if v == SWITCH_V}
    by = {}
    for b, ab in (session.query(HistEpisode.brand, HistEpisode.ab20)
                  .filter(HistEpisode.status == "OK", HistEpisode.ab20.isnot(None)).all()):
        if lv.get(b):
            by.setdefault(lv[b], []).append(float(ab))
    out = {"what": "past episodes: 20-day share move for brands customers cannot easily leave (high switching cost) vs "
                   "brands with many close alternatives (low); levels read from facts",
           "brands_read": len(lv),
           "by_level": {k: {"episodes": len(v), "mean_20d": round(statistics.mean(v), 2)} for k, v in sorted(by.items()) if v}}
    hi, lo = by.get("high", []), by.get("low", [])
    if len(hi) < MIN_GROUP or len(lo) < MIN_GROUP:
        return out | {"verdict": f"collecting — {len(hi)} high and {len(lo)} low episodes with fact-based levels, "
                                 f"{MIN_GROUP} each needed"}
    diff, p = _perm_diff(hi, lo)
    out |= {"high_minus_low_points": diff, "p": p}
    v = (f"supported: brands customers cannot easily leave did {diff:+.1f} points better over 20 days than brands with "
         f"many alternatives (p {p})" if diff > 0 and p < 0.05 else
         f"not shown: high vs low switching cost {diff:+.1f} points (p {p})")
    return out | {"verdict": v}
