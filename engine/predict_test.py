"""
Does it predict? (12 Dec 2026) — do our numbers see attention BEFORE it comes, or only measure what already came?

Run once a day on the history the site already keeps. Every test freezes what we said at a moment, counts the outcome
strictly AFTER that moment, and compares against the plain baseline anyone could compute: a big story tends to stay big,
so a score built from "outlets now" always looks like it predicts "outlets later". The question is what it adds.

  1 stories   Each story, once a day while it is in the news (the readings of every arena, top stories of each reading):
              what we had then — its score, its outlets, its articles in the last 12 h — against the new outlets in the
              next 3 days. Rank correlation of each with the growth, and the score's PART BEYOND size and pace: among
              stories alike in size and pace right now, does the higher score grow more? (with a permutation p).
  2 tip       Every finished "Will it tip?" bet: the price players saw at listing (the site's chance in %) against
              whether it tipped. Brier score against always saying the average rate, ranking (AUC) and a calibration table.
              Also 24 h after listing, for the stories not decided by then.
  3 narratives Each narrative every 3 days: its growth per day (as shown: spreading / fading) against its stories in the
              next 3 days, beyond its stories in the last 3 days.
  4 narrative bets  The chance at opening of each "another brand within 3 days?" bet against its outcome. The opening
              chance is kept from 12 Dec 2026 on (before, it was overwritten as it moved), so this one starts empty.

Recorded only: nothing on the site changes because of it. Limits: only the top 40 stories of each reading are kept,
so a story that falls out of them counts as not growing; narratives are judged in today's grouping.
"""
import json
import math
import random
import threading
import time

from sqlalchemy import Column, Float, Integer, Text

from db.database import Base

EVERY_S = 86400
AHEAD_H = 72
SAMPLE_GAP_H = 24
READ_EVERY = 2               # every 2nd reading (30 min apart) is enough
MAX_DAYS = 45
MIN_N = 40
MIN_BETS = 20
PERMS = 2000


class PredictTest(Base):
    __tablename__ = "predict_tests"

    id     = Column(Integer, primary_key=True, autoincrement=True)
    ts     = Column(Float, nullable=False, index=True)
    report = Column(Text, nullable=False)


_state = {"running": False, "last_error": None}


# ───────────────────────────── small statistics ─────────────────────────────
def _ranks(x):
    import numpy as np
    x = np.asarray(x, dtype=float)
    order = x.argsort(kind="mergesort")
    r = np.empty(len(x))
    r[order] = np.arange(len(x), dtype=float)
    vals, inv, counts = np.unique(x, return_inverse=True, return_counts=True)
    sums = np.bincount(inv, weights=r)
    return (sums / counts)[inv]                            # ties get their average rank


def _corr(a, b):
    import numpy as np
    a, b = np.asarray(a, float), np.asarray(b, float)
    a, b = a - a.mean(), b - b.mean()
    d = math.sqrt(float((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / d) if d else 0.0


def spearman(x, y):
    return round(_corr(_ranks(x), _ranks(y)), 3)


def _resid(y, controls):
    import numpy as np
    X = np.column_stack([np.ones(len(y))] + list(controls))
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    return y - X @ beta


def partial(x, y, controls, perms=PERMS, seed=7):
    """Rank correlation of x and y once the controls are taken out of both; p from shuffling (one-sided: x helps)."""
    import numpy as np
    rx, ry = _ranks(x), _ranks(y)
    rc = [_ranks(c) for c in controls]
    ex, ey = _resid(rx, rc), _resid(ry, rc)
    r = _corr(ex, ey)
    rng = np.random.default_rng(seed)
    ey0 = ey - ey.mean()
    ex0 = ex - ex.mean()
    d = math.sqrt(float((ex0 * ex0).sum() * (ey0 * ey0).sum())) or 1.0
    hits = 0
    for _ in range(perms):
        if float((rng.permutation(ex0) * ey0).sum()) / d >= r:
            hits += 1
    return round(r, 3), round((hits + 1) / (perms + 1), 4)


def _cells(controls, bins):
    """Each case's cell: the bin (by rank, BINS equal groups) of every control — cases alike in size and pace share a cell."""
    import numpy as np
    keys = None
    for c in controls:
        r = _ranks(c)
        b = np.minimum((r * bins / len(r)).astype(int), bins - 1)
        keys = b if keys is None else keys * bins + b
    return keys


def _within(x, y, cells):
    """Rank correlation of x and y inside each cell, averaged (weighted by the cell's cases)."""
    import numpy as np
    tot, w = 0.0, 0
    for k in np.unique(cells):
        m = cells == k
        if m.sum() < 5:
            continue
        xs, ys = x[m], y[m]
        if xs.std() == 0 or ys.std() == 0:
            continue
        tot += _corr(_ranks(xs), _ranks(ys)) * int(m.sum())
        w += int(m.sum())
    return (tot / w if w else 0.0), w


def stratified(x, y, controls, bins=5, perms=PERMS, seed=7):
    """Among cases alike in every control (same cell), does a higher x go with a higher y? → (r, p, cases used).
    p from shuffling x inside the cells (one-sided). 12 Dec 2026: a straight-line correction for size and pace left
    curved leftovers that looked like foresight in a world where only pace mattered; comparing like with like does not."""
    import numpy as np
    x, y = np.asarray(x, float), np.asarray(y, float)
    cells = _cells(controls, bins)
    r, used = _within(x, y, cells)
    rng = np.random.default_rng(seed)
    idx = [np.where(cells == k)[0] for k in np.unique(cells)]
    hits = 0
    for _ in range(perms):
        xp = x.copy()
        for ii in idx:
            xp[ii] = x[rng.permutation(ii)]
        if _within(xp, y, cells)[0] >= r:
            hits += 1
    return round(r, 3), round((hits + 1) / (perms + 1), 4), used


def auc(p, y):
    """Chance that a random YES case got a higher number than a random NO case (0.5 = no better than a coin)."""
    pos = [a for a, b in zip(p, y) if b]
    neg = [a for a, b in zip(p, y) if not b]
    if not pos or not neg:
        return None
    s = sum(1.0 if a > c else 0.5 if a == c else 0.0 for a in pos for c in neg)
    return round(s / (len(pos) * len(neg)), 3)


def brier(p, y):
    return round(sum((a - b) ** 2 for a, b in zip(p, y)) / len(p), 4) if p else None


def calibration(p, y, edges=(0, 0.2, 0.4, 0.6, 0.8, 1.01)):
    out = []
    for lo, hi in zip(edges, edges[1:]):
        xs = [b for a, b in zip(p, y) if lo <= a < hi]
        if xs:
            out.append({"said": f"{int(lo * 100)}–{min(100, int(hi * 100))}%", "cases": len(xs),
                        "happened": f"{round(100 * sum(xs) / len(xs))}%"})
    return out


def _chance_verdict(n, b, b0, a):
    if n < MIN_BETS:
        return f"collecting — {n} finished, {MIN_BETS} needed"
    skill = 1 - b / b0 if b0 else 0
    if skill > 0.05 and (a or 0) >= 0.6:
        return f"predicts: better than always saying the average (skill {skill:+.0%}), ranks winners above losers (AUC {a})"
    if (a or 0) >= 0.6:
        return f"ranks well (AUC {a}) but the numbers are off (skill {skill:+.0%}) — the right order, the wrong level"
    return f"no better than always saying the average (skill {skill:+.0%}, AUC {a})"


# ───────────────────────────── 1: story score vs coming coverage ─────────────────────────────
def _readings(session, now):
    """{arena: [(ts, [(sid, outlets, recent_12h, score)])]} from the stored readings, oldest first."""
    import sqlalchemy as sa
    t0 = now - MAX_DAYS * 86400
    out = {}

    def keep(arena, ts, idx):
        rows = []
        for x in idx or []:
            if x.get("sid") is not None and x.get("score") is not None:
                rows.append((str(x["sid"]), int(x.get("outlets") or 0), int(x.get("recent_12h") or 0), float(x["score"])))
        if rows:
            out.setdefault(arena, []).append((float(ts), rows))
    try:
        for (arena,) in session.execute(sa.text("SELECT DISTINCT arena FROM arena_readings")).fetchall():
            ids = session.execute(sa.text("SELECT id, ts FROM arena_readings WHERE arena = :a AND ts >= :t ORDER BY ts"),
                                  {"a": arena, "t": t0}).fetchall()
            for i, ts in ids[::READ_EVERY]:
                h = (session.execute(sa.text("SELECT story_index FROM arena_readings WHERE id = :i"), {"i": i}).fetchone() or (None,))[0]
                keep(arena, ts, json.loads(h) if h else [])
        ids = session.execute(sa.text("SELECT id, ts FROM index_ticks WHERE ts >= :t AND headlines LIKE :p ORDER BY ts"),
                              {"t": t0, "p": '%"story_index"%'}).fetchall()
        for i, ts in ids[::READ_EVERY]:
            h = (session.execute(sa.text("SELECT headlines FROM index_ticks WHERE id = :i"), {"i": i}).fetchone() or (None,))[0]
            keep("food", ts, ((json.loads(h) or {}).get("story_index") or []) if h else [])
    except Exception as e:
        session.rollback()
        _state["last_error"] = f"readings: {e}"[:200]
    return out


def story_samples(readings):
    """[(score, outlets, recent_12h, growth)] — each story once a day, growth = new outlets in the next AHEAD_H hours."""
    out = []
    for arena, rs in readings.items():
        if not rs:
            continue
        last_ts = rs[-1][0]
        seen = {}
        for ts, rows in rs:
            for sid, o, r12, sc in rows:
                seen.setdefault(sid, []).append((ts, o, r12, sc))
        for sid, pts in seen.items():
            nxt = -1e18
            for k, (ts, o, r12, sc) in enumerate(pts):
                if ts < nxt or ts + AHEAD_H * 3600 > last_ts:
                    continue
                nxt = ts + SAMPLE_GAP_H * 3600
                later = [p[1] for p in pts[k + 1:] if p[0] <= ts + AHEAD_H * 3600]
                out.append((sc, o, r12, max(0, max(later) - o) if later else 0))
    return out


def test_stories(session, now, readings=None):
    readings = readings if readings is not None else _readings(session, now)
    s = story_samples(readings)
    days = 0
    for rs in readings.values():
        if rs:
            days = max(days, (rs[-1][0] - rs[0][0]) / 86400)
    base = {"what": "story score at a moment vs new outlets in the next 3 days", "cases": len(s), "days_of_history": round(days, 1)}
    if len(s) < MIN_N:
        return base | {"verdict": f"collecting — {len(s)} cases, {MIN_N} needed"}
    sc, o, r, g = zip(*s)
    grew = sum(1 for x in g if x > 0)
    pr, p, used = stratified(sc, g, [o, r])
    raw, by_size, by_pace = spearman(sc, g), spearman(o, g), spearman(r, g)
    if pr >= 0.1 and p < 0.05:
        v = (f"predicts: the score sees growth beyond what size and pace already show (extra {pr:+.2f}, p {p}) — "
             "something in it (severity, regions, freshness) points ahead")
    elif raw >= 0.15 and pr < 0.1:
        v = (f"measures, does not predict: the score follows coming growth ({raw:+.2f}) only as much as size and pace "
             f"already do (size {by_size:+.2f}, pace {by_pace:+.2f}); beyond them it adds {pr:+.2f} (p {p})")
    else:
        v = f"no sign it predicts: score vs coming growth {raw:+.2f}, beyond size and pace {pr:+.2f} (p {p})"
    return base | {"stories_that_grew": grew, "growth_median": sorted(g)[len(g) // 2],
                   "score_vs_growth": raw, "size_now_vs_growth": by_size, "pace_now_vs_growth": by_pace,
                   "score_beyond_size_and_pace": pr, "p": p, "cases_compared_like_with_like": used, "verdict": v}


# ───────────────────────────── 2: the tip chance ─────────────────────────────
def test_tip(session, now):
    from db.models import Narrative, StoryPricePoint
    rows = []
    for n in session.query(Narrative).filter(Narrative.status == "CLOSED", Narrative.listed_at.isnot(None)).all():
        try:
            b = (json.loads(n.snapshot or "{}") or {}).get("bet") or {}
        except Exception:
            continue
        if b.get("kind") != "tip" or b.get("viral"):
            continue
        pts = (session.query(StoryPricePoint.ts, StoryPricePoint.price).filter(StoryPricePoint.sid == n.sid)
               .order_by(StoryPricePoint.ts).all())
        if not pts:
            continue
        y = 1 if b.get("tipped") else 0
        at0 = pts[0][1] / 100.0
        later = [p for t, p in pts if t >= (n.listed_at or 0) + 86400]
        t_tip = b.get("tipped_at") or 1e18
        p24 = later[0] / 100.0 if later and (n.listed_at or 0) + 86400 < t_tip else None
        rows.append((at0, p24, y))
    out = {"what": "the price at listing (the site's chance) vs did it tip", "finished": len(rows)}
    if not rows:
        return out | {"verdict": f"collecting — 0 finished, {MIN_BETS} needed"}
    p0, _p24, y = zip(*rows)
    rate = sum(y) / len(y)
    b, b0 = brier(p0, y), brier([rate] * len(y), y)
    a = auc(p0, y)
    out |= {"tipped": sum(y), "tip_rate": round(rate, 3), "brier": b, "brier_always_average": b0, "auc": a,
            "calibration": calibration(p0, y), "verdict": _chance_verdict(len(y), b, b0, a)}
    r24 = [(p, yy) for _a, p, yy in rows if p is not None]
    if r24:
        q, yy = zip(*r24)
        rr = sum(yy) / len(yy)
        b1, b10, a1 = brier(q, yy), brier([rr] * len(yy), yy), auc(q, yy)
        out["after_24h"] = {"finished": len(yy), "brier": b1, "brier_always_average": b10, "auc": a1,
                            "verdict": _chance_verdict(len(yy), b1, b10, a1)}
    return out


# ───────────────────────────── 3: narrative growth ─────────────────────────────
def test_narratives(session, now):
    from engine import beliefs as B
    t0 = now - MAX_DAYS * 86400
    by = {}
    for bid, ts in (session.query(B.BeliefLink.belief_id, B.BeliefLink.ts)
                    .filter(B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= t0 - 14 * 86400).all()):
        r = B._resolve(session, bid)
        if r is not None:
            by.setdefault(r.id, []).append(ts)
    samples = []
    for bid, tss in by.items():
        first = min(tss)
        d = math.floor(max(first + 3 * 86400, t0) / 86400) * 86400
        while d + 3 * 86400 <= now:
            per = [0] * 14
            for t in tss:
                k = int((d - t) // 86400)
                if 0 <= k < 14 and t < d:
                    per[13 - k] += 1
            last3 = sum(per[-3:])
            nxt = sum(1 for t in tss if d <= t < d + 3 * 86400)
            if sum(per):
                ep = B.epidemic(per, (d - first) / 86400)
                samples.append((float(ep.get("growth_per_day") or 0.0), last3, nxt))
            d += 3 * 86400
    out = {"what": "narrative growth per day (spreading / fading) vs its stories in the next 3 days", "cases": len(samples)}
    if len(samples) < MIN_N:
        return out | {"verdict": f"collecting — {len(samples)} cases, {MIN_N} needed"}
    g, l3, n3 = zip(*samples)
    pr, p, _used = stratified(g, n3, [l3])
    raw, base = spearman(g, n3), spearman(l3, n3)
    if pr >= 0.1 and p < 0.05:
        v = f"predicts: 'spreading' sees more stories coming than the last 3 days alone (extra {pr:+.2f}, p {p})"
    else:
        v = (f"does not add to the plain count: last 3 days vs next 3 days {base:+.2f}; growth adds {pr:+.2f} (p {p})")
    return out | {"growth_vs_next3": raw, "last3_vs_next3": base, "growth_beyond_last3": pr, "p": p, "verdict": v}


# ───────────────────────────── 3b: constellations (12 Dec 2026) ─────────────────────────────
def test_constellations(session, now):
    """Built at past moments from data before them (engine/constellations.build; meaning uses today's centres):
    1. do partners' stories in the last 3 days come before a narrative's next 3 days, beyond its own last 3 days?
    2. are the brands a narrative reaches in the next 7 days the ones its partners already carried?"""
    from engine import constellations as K
    events, _names, vecs, join, merge = K._live_inputs(session, now, days=K.LIVE_DAYS, extra_days=MAX_DAYS)
    t0 = now - MAX_DAYS * 86400
    samples, b_around, h_around, b_other, h_other, grouped = [], 0, 0, 0, 0, 0
    d = math.floor(t0 / 86400) * 86400 + 86400
    while d + 3 * 86400 <= now:
        g = K.build(events, vecs, join, merge, d)
        partners = {}
        for grp in g["groups"]:
            for m in grp:
                partners[m] = [x for x in grp if x != m]
        seen_brands = set().union(*g["brands"].values()) if g["brands"] else set()
        for nid, per in g["daily"].items():
            if not sum(per[-14:]):
                continue
            nxt = sum(1 for ts, _ in events[nid] if d <= ts < d + 3 * 86400)
            pl3 = sum(sum(g["daily"][x][-3:]) for x in partners.get(nid, []))
            samples.append((pl3, sum(per[-3:]), nxt))
            if nid in partners and d + 7 * 86400 <= now:
                grouped += 1
                own = {b for ts, b in events[nid] if ts < d and b}
                new = {b for ts, b in events[nid] if d <= ts < d + 7 * 86400 and b} - own
                around = set().union(*[g["brands"].get(x, set()) for x in partners[nid]]) - own
                other = seen_brands - own - around
                b_around += len(around); h_around += len(new & around)
                b_other += len(other); h_other += len(new & other)
        d += 3 * 86400
    out = {"what": "constellations built at past moments: partners' stories vs a narrative's next 3 days; brands it reached "
                   "next vs brands its partners carried", "cases": len(samples), "grouped_cases": grouped}
    if len(samples) < MIN_N:
        return out | {"verdict": f"collecting — {len(samples)} cases, {MIN_N} needed"}
    pa, l3, n3 = zip(*samples)
    pr, p, _used = stratified(pa, n3, [l3])
    ra = h_around / b_around if b_around else None
    ro = h_other / b_other if b_other else None
    lift = round(ra / ro, 2) if ra and ro else None
    v1 = (f"partners' stories come before its own (extra {pr:+.2f}, p {p})" if pr >= 0.1 and p < 0.05 else
          f"partners' stories add little beyond its own last 3 days ({pr:+.2f}, p {p})")
    if h_around < 8:
        v2 = f"next brands: collecting — {h_around} hits among partners' brands, 8 needed"
    elif lift and lift >= 2:
        v2 = f"next brands: a partner's brand is {lift}× as likely to be hit next as any other brand in the news"
    else:
        v2 = f"next brands: partners' brands are not clearly more likely ({lift}×)"
    return out | {"partners_beyond_last3": pr, "p": p,
                  "next_brands": {"partners_brands": b_around, "hit": h_around, "rate": round(ra, 4) if ra is not None else None,
                                  "other_brands": b_other, "other_hit": h_other,
                                  "other_rate": round(ro, 4) if ro is not None else None, "lift": lift},
                  "verdict": v1 + "; " + v2}


# ───────────────────────────── 4: narrative bets ─────────────────────────────
def test_narrative_bets(session, now):
    from engine.narrative_bets import NarrativeBet
    rows = [(nb.chance_open, 1 if nb.outcome == "YES" else 0) for nb in
            session.query(NarrativeBet).filter(NarrativeBet.status == "SETTLED", NarrativeBet.kind.in_(["newbrand", "newbrands"])).all()
            if getattr(nb, "chance_open", None) is not None]
    out = {"what": "chance at opening of the narrative bets ('another brand' until 14 Dec, then 'N more brands') vs the outcome", "finished": len(rows)}
    if not rows:
        return out | {"verdict": f"collecting — opening chances kept from 12 Dec 2026; {MIN_BETS} finished needed"}
    p, y = zip(*rows)
    rate = sum(y) / len(y)
    b, b0, a = brier(p, y), brier([rate] * len(y), y), auc(p, y)
    return out | {"yes": sum(y), "brier": b, "brier_always_average": b0, "auc": a, "calibration": calibration(p, y),
                  "verdict": _chance_verdict(len(y), b, b0, a)}


# ───────────────────────────── run / report ─────────────────────────────
def _sh(name):
    """A test from engine/shiller_tests (Shiller's propositions 4–6, 13 Dec 2026)."""
    def fn(session, now):
        from engine import shiller_tests
        return getattr(shiller_tests, name)(session, now)
    return fn


def _cx(name):
    """A test from engine/complexity_tests (complexity science, 13 Dec 2026)."""
    def fn(session, now):
        from engine import complexity_tests
        return getattr(complexity_tests, name)(session, now)
    return fn


def _css(name):
    """A test from engine/css_tests (computational social science, 13 Dec 2026)."""
    def fn(session, now):
        from engine import css_tests
        return getattr(css_tests, name)(session, now)
    return fn


def _mn(name):
    """A test from engine/meaning_tests (meaning and transmission, 13 Dec 2026)."""
    def fn(session, now):
        from engine import meaning_tests
        return getattr(meaning_tests, name)(session, now)
    return fn


def _pr(name):
    """A test from engine/product_tests (the product layer, 13 Dec 2026)."""
    def fn(session, now):
        from engine import product_tests
        return getattr(product_tests, name)(session, now)
    return fn


def _tip_signal(session, now):
    """13 Dec 2026: the tipping signal learned on earlier days and judged on later ones (engine/tipping_signal); a fit
    that holds up on the later days becomes the live detector's rule."""
    from engine import tipping_signal as TS
    rep = TS.fit(_readings(session, now))
    rep["now_used_by_detector"] = TS.save(session, rep, now) or TS.current(session)
    return rep


def _sector(session, now):
    """17 Dec 2026: does trouble at restaurant brands show in the whole sector's sales (Census, small businesses included)?"""
    from engine.sector_cost import test
    return test(session, now)


def _acts(session, now):
    """17 Dec 2026: past episodes where people acted (boycott, lawsuit, officials, a forced change) vs those that stayed talk."""
    from engine.acts import test_backtest
    return test_backtest(session, now)


def _score_vs_outlets(session, now):
    """13 Dec 2026: does the index's story score add anything to the plain outlet count? (engine/history_test)"""
    from engine.history_test import score_vs_outlets
    return score_vs_outlets(session, now)


def build(session, now=None):
    now = now or time.time()
    out = {"ts": now, "note": ("Does it predict? Each test freezes what the site said at a moment and counts what happened "
                               "AFTER it, against the plain baseline (a big story stays big). Recorded only.")}
    for key, fn in (("stories", test_stories), ("tip_chance", test_tip), ("narratives", test_narratives),
                    ("constellations", test_constellations), ("narrative_bets", test_narrative_bets),
                    ("shiller_4_impact_over_time", _sh("test_impact_over_time")),
                    ("shiller_5_truth_not_enough", _sh("test_truth_not_enough")),
                    ("shiller_6_repetition", _sh("test_repetition")),
                    ("complexity_feedback_loop", _cx("test_feedback_loop")),
                    ("complexity_path_brands", _cx("test_path_brands")),
                    ("complexity_path_narratives", _cx("test_path_narratives")),
                    ("complexity_tipping_detector", _cx("test_tipping_detector")),
                    ("complexity_coevolution", _cx("test_coevolution")),
                    ("css_crossing", _css("test_crossing")),
                    ("css_complex_contagion", _css("test_complex_contagion")),
                    ("css_echo_chambers", _css("test_echo_chambers")),
                    ("complexity_tipping_signal", _tip_signal),
                    ("meaning_spreading", _mn("test_meaning_spread")),
                    ("meaning_damage", _mn("test_meaning_damage")),
                    ("transmission_crisis_responses", _mn("test_crisis_responses")),
                    ("transmission_switching_costs", _mn("test_switching")),
                    ("transmission_acts_vs_talk", _acts),
                    ("sector_cost", _sector),
                    ("product_basis_risk", _pr("test_basis_risk")),
                    ("product_protection_backtest", _pr("test_protection")),
                    ("product_bad_case", _pr("test_bad_case")),
                    ("product_credibility", _pr("test_credibility")),
                    ("index_score_vs_outlets", _score_vs_outlets)):
        try:
            out[key] = fn(session, now)
        except Exception as e:
            session.rollback()
            out[key] = {"error": str(e)[:200]}
    return out


def _table(session):
    try:
        PredictTest.__table__.create(bind=session.get_bind(), checkfirst=True)
    except Exception:
        session.rollback()


def run(session=None, now=None, force=False):
    """Once a day, in the background (reading two weeks of readings takes a while)."""
    from db.database import SessionLocal
    now = now or time.time()
    s = session or SessionLocal()
    try:
        _table(s)
        last = s.query(PredictTest.ts, PredictTest.report).order_by(PredictTest.ts.desc()).first()
        # a test added since the last run (12 Dec 2026: constellations) runs at once rather than the next day
        fresh = last and all(k in json.loads(last[1] or "{}") for k in ("constellations", "shiller_4_impact_over_time",
                                                                      "shiller_5_truth_not_enough", "shiller_6_repetition",
                                                                      "complexity_coevolution", "css_echo_chambers",
                                                                      "complexity_tipping_signal",
                                                                      "transmission_switching_costs",
                                                                      "product_credibility",
                                                                      "index_score_vs_outlets"))
        if not force and last and fresh and now - last[0] < EVERY_S:
            return None
    finally:
        if session is None:
            s.close()
    if _state["running"]:
        return None
    _state["running"] = True

    def work():
        s2 = SessionLocal()
        try:
            rep = build(s2, now)
            s2.add(PredictTest(ts=now, report=json.dumps(rep)))
            s2.commit()
            _state["last_error"] = None
            print("🔮 does it predict: " + " | ".join(f"{k}: {(rep.get(k) or {}).get('verdict', '')[:60]}"
                                                    for k in ("stories", "tip_chance", "narratives", "constellations")))
        except Exception as e:
            s2.rollback()
            _state["last_error"] = str(e)[:200]
            print(f"⚠️ does it predict: {e}")
        finally:
            s2.close()
            _state["running"] = False
    if session is not None:                      # tests: run here and now
        work()
    else:
        threading.Thread(target=work, name="predict-test", daemon=True).start()
    return True


def report(session):
    _table(session)
    r = session.query(PredictTest).order_by(PredictTest.ts.desc()).first()
    if not r:
        return {"verdict": "first run at the next collector run after deploy (in the background, a few minutes)", "running": _state["running"],
                "last_error": _state["last_error"]}
    out = json.loads(r.report)
    out["running"], out["last_error"] = _state["running"], _state["last_error"]
    return out
