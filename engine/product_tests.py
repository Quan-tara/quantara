"""
The product layer, tested on the history we have (13 Dec 2026). Recorded only: nothing here moves a price, a premium,
a weight or the index. Run with the daily prediction test (engine/predict_test) and shown in /api/predict-test.

  basis risk         does the index come before losses? For every day with an index reading and 4 weeks behind it: the
                     index level vs how much the listed food & drink shares (an equal basket, against the S&P 500) did
                     worse over the next 4 weeks. Days overlap, so p comes from shifting the whole loss series against the
                     index by random lags (circular shift) — a fair test for time series. Per brand too: which brands'
                     shares follow the index (low basis risk), which do not.
  weights            safety vs social: the share of safety (0, 25, 50, 75, 100%) whose index best comes before the basket's
                     losses on the first 60% of days, judged on the last 40%. Until it holds up there, 50/50 stays.
  protection         if the protection on the company page had been sold on every past day (cover 30 days, strike = the
                     index's normal level + 10, price from only what was known that day), how often it would have paid, and
                     the loss ratio: payouts ÷ premiums. Below 100% = the premiums covered the payouts.
  bad case           the loss model's bad case is its 10th percentile: the real share move should fall below it about 10%
                     of the time (more often = the model underrates risk). Binomial p against 10%.
  credibility        the loss model's expected move vs one plain average for everybody: which is closer to what really
                     happened? (each estimate checked after 20 trading days)
"""
import math
import random
import statistics
import time
from datetime import date, timedelta

DAY = 86400
AHEAD_D = 28                 # 4 weeks ≈ 20 trading days
STEP_D = 1
MIN_DAYS = 60                # days overlap by 4 weeks: fewer than ~60 cannot tell a link from chance
MIN_CASES = 30
WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)
COVER_D = 30


def _spearman(x, y):
    from engine.predict_test import spearman
    return spearman(x, y)


def _index_days(session):
    """{day: (value, safety, social)} — daily averages of the Food Reputation Index, under its current rules only
    (13 Dec 2026: 15 stories, each event once — a change of level is not a change in the world)."""
    from db.models import ReputationTick
    from engine.reputation import index_start
    by = {}
    for ts, v, sa, so in session.query(ReputationTick.ts, ReputationTick.value, ReputationTick.safety,
                                       ReputationTick.social).filter(ReputationTick.ts >= index_start(session)).all():
        by.setdefault(date.fromtimestamp(ts).isoformat(), []).append((v, sa, so))
    out = {}
    for d, rows in by.items():
        def avg(i):
            xs = [r[i] for r in rows if r[i] is not None]
            return sum(xs) / len(xs) if xs else None
        out[d] = (avg(0), avg(1), avg(2))
    return out


def _closes(session):
    """{brand key: {day: close}} for listed brands, and the S&P 500."""
    from db.models import RealityDaily
    from engine.reality import BRANDS, BENCH
    tick = {k: t for k, (_w, t) in BRANDS.items() if t}
    want = {"$" + t for t in tick.values()} | {"$" + BENCH}
    by = {}
    for b, d, c in session.query(RealityDaily.brand, RealityDaily.day, RealityDaily.close).filter(
            RealityDaily.brand.in_(list(want)), RealityDaily.close.isnot(None)).all():
        by.setdefault(b, {})[d] = c
    bench = by.get("$" + BENCH, {})
    return {k: by["$" + t] for k, t in tick.items() if "$" + t in by}, bench


def _ret(closes, d0, d1):
    a = [closes[k] for k in sorted(closes) if k <= d0]
    b = [closes[k] for k in sorted(closes) if k <= d1]
    return (b[-1] / a[-1] - 1) if a and b and a[-1] else None


def _loss_series(session, days):
    """{day: basket shortfall in %} — how much the equal basket of listed food & drink shares did worse than the
    S&P 500 over the next AHEAD_D days (positive = a loss), plus {brand: {day: shortfall}}."""
    closes, bench = _closes(session)
    today = date.today()
    basket, per = {}, {}
    for d in days:
        d0 = date.fromisoformat(d)
        d1 = d0 + timedelta(days=AHEAD_D)
        if d1 > today - timedelta(days=1):
            continue
        rb = _ret(bench, d, d1.isoformat())
        if rb is None:
            continue
        xs = []
        for k, c in closes.items():
            r = _ret(c, d, d1.isoformat())
            if r is not None:
                v = -100 * (r - rb)
                xs.append(v)
                per.setdefault(k, {})[d] = v
        if len(xs) >= 10:
            basket[d] = sum(xs) / len(xs)
    return basket, per


def _circular_p(x, y, perms=1000, seed=3, min_shift=None):
    """One-sided p for spearman(x, y) ≥ observed, shifting y circularly by lags away from 0."""
    n = len(x)
    obs = _spearman(x, y)
    rng = random.Random(seed)
    lo = min_shift or max(1, AHEAD_D // STEP_D)
    if n <= 2 * lo:
        return obs, None
    hit = 0
    for _ in range(perms):
        k = rng.randint(lo, n - lo)
        if _spearman(x, y[k:] + y[:k]) >= obs:
            hit += 1
    return obs, round((hit + 1) / (perms + 1), 4)


def _safety_days(session):
    """{day: value} of the safety index (FSNI) — the half with the longest history."""
    from db.models import IndexTick
    by = {}
    for ts, v in session.query(IndexTick.ts, IndexTick.value).filter(IndexTick.headlines.isnot(None)).all():
        by.setdefault(date.fromtimestamp(ts).isoformat(), []).append(v)
    return {d: sum(v) / len(v) for d, v in by.items()}


def test_basis_risk(session, now):
    idx = _index_days(session)
    days = sorted(d for d, v in idx.items() if v[0] is not None)
    safety = _safety_days(session)
    basket, per = _loss_series(session, sorted(set(days) | set(safety)))
    out = {"what": "the index on a day vs how much listed food & drink shares did worse than the S&P 500 over the next "
                   "4 weeks", "brands_priced": len(per)}
    # the safety half alone, on its longer history
    sd = sorted(d for d in safety if d in basket)
    sa = {"days": len(sd)}
    if len(sd) >= MIN_DAYS:
        r0, p0 = _circular_p([safety[d] for d in sd], [basket[d] for d in sd])
        sa |= {"index_vs_basket_loss": r0, "p": p0,
               "verdict": (f"supported: a higher safety index comes before bigger share losses ({r0:+.2f}, p {p0})"
                           if p0 is not None and r0 >= 0.1 and p0 < 0.05 else
                           f"not shown: safety index vs next 4 weeks' losses {r0:+.2f} (p {p0})")}
    else:
        sa["verdict"] = f"collecting — {len(sd)} days, {MIN_DAYS} needed"
    out["safety_half_alone"] = sa
    ds = [d for d in days if d in basket]
    out["days"] = len(ds)
    if len(ds) < MIN_DAYS:
        return out | {"verdict": f"collecting — the full index has {len(ds)} days with 4 weeks behind them, {MIN_DAYS} "
                                 f"needed (about mid-January); safety half alone: {sa['verdict']}"}
    x = [idx[d][0] for d in ds]
    y = [basket[d] for d in ds]
    r, p = _circular_p(x, y)
    out |= {"index_vs_basket_loss": r, "p": p}
    # per brand: which shares follow the index (low basis risk)
    brands = {}
    for k, s in per.items():
        bd = [d for d in ds if d in s]
        if len(bd) >= MIN_DAYS:
            brands[k] = round(_spearman([idx[d][0] for d in bd], [s[d] for d in bd]), 3)
    top = sorted(brands.items(), key=lambda kv: -kv[1])
    out["brands_following_the_index"] = sum(1 for _, v in brands.items() if v >= 0.2)
    out["brands_checked"] = len(brands)
    out["closest_brands"] = dict(top[:8])
    out["weights"] = _weights(idx, basket, ds)
    if p is not None and r >= 0.1 and p < 0.05:
        v = (f"supported: a higher index comes before bigger losses in food & drink shares over the next 4 weeks "
             f"({r:+.2f}, p {p}); {out['brands_following_the_index']} of {len(brands)} brands follow it closely")
    else:
        v = (f"not shown: the index and the next 4 weeks' share losses move together {r:+.2f}"
             + (f" (p {p})" if p is not None else "") + f" — {out['brands_following_the_index']} of {len(brands)} "
             "brands follow it; basis risk is high so far")
    return out | {"verdict": v}


def _weights(idx, basket, ds):
    rows = [(d, idx[d][1], idx[d][2], basket[d]) for d in ds if idx[d][1] is not None and idx[d][2] is not None]
    if len(rows) < MIN_DAYS:
        return {"verdict": f"collecting — {len(rows)} days with both halves, {MIN_DAYS} needed"}
    cut = int(len(rows) * 0.6)
    train, test = rows[:cut], rows[cut:]

    def score(rs, w):
        return _spearman([w * a + (1 - w) * b for _, a, b, _ in rs], [y for *_, y in rs])
    learned = {w: round(score(train, w), 3) for w in WEIGHTS}
    best = max(learned, key=lambda w: learned[w])
    on_new = round(score(test, best), 3)
    now_5050 = round(score(test, 0.5), 3)
    v = (f"on new days, {int(best * 100)}% safety follows losses {on_new:+.2f} against {now_5050:+.2f} for 50/50"
         + (" — a better weighting" if on_new >= now_5050 + 0.1 and on_new >= 0.1 else " — not clearly better: 50/50 stays"))
    return {"learned_days": len(train), "judged_days": len(test), "by_safety_share_on_learning_days": learned,
            "best_safety_share": best, "best_on_new_days": on_new, "fifty_fifty_on_new_days": now_5050, "verdict": v}


# ───────────────────────────── protection back-test ─────────────────────────────
def test_protection(session, now):
    from engine.reputation import _daily_series, PAY_PER_POINT, LOADING, FLOOR
    src, series = "FRI", _daily_series(session, "FRI")
    if len(series) < 2 * COVER_D + 20:
        src, series = "FSNI", _daily_series(session, "FSNI")
    out = {"what": f"the company-page protection (30 days, strike = normal + 10) sold on every past day of the {src}, "
                   "priced only from what was known that day: how often it paid and payouts ÷ premiums",
           "history_days": len(series), "index_used": src}
    cases = []
    for i in range(2 * COVER_D, len(series) - COVER_D):
        past = series[:i + 1]
        normal = statistics.median(past[-7:])
        strike = normal + 10
        shifts = [sum(past[j + 1:j + 1 + COVER_D]) / COVER_D - past[j] for j in range(len(past) - COVER_D - 1)]
        if len(shifts) < 10:
            continue
        level = past[-1]
        exp = sum(max(0.0, min(1.0, (level + s - strike) * PAY_PER_POINT)) for s in shifts) / len(shifts)
        premium = exp * LOADING + FLOOR
        avg = sum(series[i + 1:i + 1 + COVER_D]) / COVER_D
        paid = max(0.0, min(1.0, (avg - strike) * PAY_PER_POINT))
        cases.append((premium, paid))
    out["cases"] = len(cases)
    if len(cases) < MIN_CASES:
        return out | {"verdict": f"collecting — {len(cases)} past days with enough history around them, {MIN_CASES} needed"}
    prem = sum(c[0] for c in cases)
    paid = sum(c[1] for c in cases)
    times = sum(1 for c in cases if c[1] > 0)
    lr = paid / prem if prem else None
    out |= {"paid_out_on": times, "share_of_cases_paid": round(times / len(cases), 3),
            "premiums_per_100_cover": round(100 * prem / len(cases), 2),
            "payouts_per_100_cover": round(100 * paid / len(cases), 2),
            "loss_ratio": None if lr is None else round(lr, 3)}
    if lr is None:
        v = "no premiums: cannot judge"
    elif lr < 0.6:
        v = (f"overpriced: payouts were only {lr:.0%} of premiums ({times} of {len(cases)} cases paid) — buyers would "
             "pay far more than they got back")
    elif lr <= 1.0:
        v = f"fair: payouts were {lr:.0%} of premiums ({times} of {len(cases)} cases paid) — the loading covered them"
    else:
        v = f"underpriced: payouts were {lr:.0%} of premiums ({times} of {len(cases)} cases paid) — the seller would lose"
    return out | {"verdict": v}


# ───────────────────────────── loss model checks ─────────────────────────────
def _done_estimates(session):
    from engine.loss import LossEstimate
    return [e for e in session.query(LossEstimate).filter(LossEstimate.done == 1, LossEstimate.real.isnot(None)).all()]


def test_bad_case(session, now):
    rows = [e for e in _done_estimates(session) if e.bad_case is not None]
    out = {"what": "the loss model's bad case (10th percentile) vs the real 20-day share move: should be beaten about "
                   "10% of the time", "checked": len(rows)}
    if len(rows) < MIN_CASES:
        return out | {"verdict": f"collecting — {len(rows)} estimates checked, {MIN_CASES} needed (first in early January)"}
    n = len(rows)
    k = sum(1 for e in rows if e.real < e.bad_case)
    # two-sided binomial p against 10%
    probs = [math.comb(n, i) * 0.1 ** i * 0.9 ** (n - i) for i in range(n + 1)]
    p = round(min(1.0, sum(pr for pr in probs if pr <= probs[k] + 1e-15)), 4)
    out |= {"worse_than_bad_case": k, "share": round(k / n, 3), "p": p}
    if p >= 0.05:
        v = f"well set: the real move fell below the bad case {k / n:.0%} of the time (10% expected, p {p})"
    elif k / n > 0.1:
        v = f"underrates risk: the real move fell below the bad case {k / n:.0%} of the time, not 10% (p {p})"
    else:
        v = f"too cautious: the real move fell below the bad case only {k / n:.0%} of the time (p {p})"
    return out | {"verdict": v}


def test_credibility(session, now):
    rows = [e for e in _done_estimates(session) if e.baseline is not None]
    out = {"what": "the loss model's expected 20-day move vs one plain average for everybody: which is closer to what "
                   "really happened?", "checked": len(rows)}
    if len(rows) < MIN_CASES:
        return out | {"verdict": f"collecting — {len(rows)} estimates checked, {MIN_CASES} needed (first in early January)"}
    em = [abs(e.expected - e.real) for e in rows]
    eb = [abs(e.baseline - e.real) for e in rows]
    better = sum(1 for a, b in zip(em, eb) if a < b)
    from engine.complexity_tests import _sign_p
    worse = sum(1 for a, b in zip(em, eb) if a > b)
    p = _sign_p(better, better + worse)
    out |= {"model_error": round(statistics.mean(em), 2), "plain_average_error": round(statistics.mean(eb), 2),
            "model_closer": better, "average_closer": worse, "p": p}
    v = (f"the model beats the plain average: closer in {better} of {better + worse} cases (p {p}), error "
         f"{out['model_error']} vs {out['plain_average_error']} points" if p < 0.05 else
         f"not better than the plain average yet: closer in {better}, further in {worse} (p {p})")
    return out | {"verdict": v}
