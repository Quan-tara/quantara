"""
Loss model — framework step 5 (6 Dec 2026): the expected loss per brand from the narratives it carries, adjusted for how the
company responds (crisis communication, SCCT) and how easily its customers can leave (switching costs). The base for
insurance. RECORDED BEFORE TRUSTED: every estimate is checked against what the share really did 20 trading days later; the
page says "being tested" until the model beats the plain average.

  base        per narrative carrying the brand (a news story naming it in the last CARRY_DAYS days): the narrative's expected
              20-day share move behind the market (engine/impact.damage: its own cases since 2023 + live, pulled towards its
              family and all cases) and a bad case (the 10th percentile of those cases).
  response    what the company did about it (engine/impact.ResponseEvent: deny, play down, apologise / fix, point to its
              record, attack — or nothing yet). Its effect is LEARNED, in percentage points: the 20-day moves of past cases
              after each kind of response, against cases without one (past episodes' headlines read for a response, and live
              brand hits), pulled towards "no effect" (0) while the cases are few.
  switching   how easily customers can go elsewhere: low (another burger, another soda), medium, high (a membership, the only
              store nearby, a product nobody copies) — read once per brand by the AI, checked by the second model. Its effect
              is LEARNED the same way, in points against all past episodes, from the episodes of brands at each level.
  combined    the narratives' losses add up (capped at −60%); the bad case is the worst single narrative's bad case plus the
              others' expected losses.
  tested      each day's estimate is compared with the brand's real 20-day move (engine/reality) when the days have passed:
              cases, mean predicted vs real, error against a plain baseline (every brand gets the average of all cases).
              trusted once TRUST_MIN cases are in and the model's error is below the baseline's.
"""
import json
import math
import time
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

CARRY_DAYS = 14
K_EFFECT = 8                  # cases' weight pulling a learned effect towards 0 (no effect)
CAP = -60.0
SWITCH_BATCH = 15             # 13 Dec 2026: facts take ~60 tokens a brand — 40 at once was cut off
HISTRESP_BATCH = 20
HISTRESP_CALLS_DAY = 10
TRUST_MIN = 30
TRADING_20 = 28
DAY = 86400
STRATEGIES = ("deny", "diminish", "rebuild", "bolster", "attack")
LEVELS = ("low", "medium", "high")


class SwitchCost(Base):
    __tablename__ = "loss_switch_costs"

    brand  = Column(String(40), primary_key=True)        # engine/reality brand key
    level  = Column(String(8), nullable=False)           # low | medium | high
    why    = Column(String(200), nullable=True)
    second = Column(String(8), nullable=True)            # the second model's level (audit)
    ts     = Column(Float, nullable=False)
    facts  = Column(Text, nullable=True)                 # 13 Dec 2026: the checkable facts the level is computed from
    v      = Column(Integer, nullable=True)              # SWITCH_V that read it


class HistResponse(Base):
    """A past episode's headlines read for a company response."""
    __tablename__ = "loss_hist_responses"

    episode_id = Column(Integer, primary_key=True)
    strategy   = Column(String(10), nullable=False)      # deny … attack | none
    ts         = Column(Float, nullable=False)
    v          = Column(Integer, nullable=True)          # engine/impact.RESP_V that read it


class LossEstimate(Base):
    __tablename__ = "loss_estimates"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    brand     = Column(String(40), nullable=False, index=True)
    day       = Column(String(10), nullable=False, index=True)
    expected  = Column(Float, nullable=False)            # % behind the market in 20 trading days (negative = loss)
    bad_case  = Column(Float, nullable=True)
    baseline  = Column(Float, nullable=True)             # the plain average every brand would get
    parts     = Column(Text, nullable=True)              # JSON: the narratives and adjustments
    real      = Column(Float, nullable=True)             # what the share really did (filled when the days have passed)
    done      = Column(Integer, nullable=True)
    ts        = Column(Float, nullable=False)


# ───────────────────────────── switching costs (read once per brand) ─────────────────────────────
SWITCH_V = 2      # 13 Dec 2026: facts, not an opinion — the two models agreed on only 55% of the levels they guessed
_SWITCH = """Facts about each US food & drink brand, as a customer who turns against it would meet them:
membership  = a paid membership or subscription keeps customers (true / false)
loyalty     = a loyalty or rewards program most regulars use (true / false)
substitutes = how many close alternatives most customers have within easy reach: "many", "few" or "none"
only_nearby = for many customers it is the only such store or restaurant nearby (true / false)
unique      = the product is hard to get the same anywhere else (true / false)
{items}
Answer JSON only: {{"r": {{"1": {{"membership": false, "loyalty": true, "substitutes": "many", "only_nearby": false,
"unique": false}}}}}}"""


def level_of(f):
    """The switching-cost level computed from the facts, the same rule for both models: high = something real keeps
    customers (a membership, the only option nearby, a product with no close copy); low = many close alternatives and
    nothing keeping them; medium = the rest."""
    if not isinstance(f, dict) or f.get("substitutes") not in ("many", "few", "none"):
        return None
    if f.get("membership") is True or f.get("only_nearby") is True or (f.get("unique") is True and f["substitutes"] != "many"):
        return "high"
    if f["substitutes"] == "many" and f.get("loyalty") is not True and f.get("unique") is not True:
        return "low"
    return "medium"


def _listed_brands():
    from engine.reality import BRANDS
    return sorted(k for k, (_, t) in BRANDS.items() if t)


def read_switching(session, now=None, ask=None):
    now = now or time.time()
    rows = {r.brand: r for r in session.query(SwitchCost).all()}
    todo = [b for b in _listed_brands() if b not in rows or rows[b].v != SWITCH_V][:SWITCH_BATCH]
    if not todo:
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    res = ask(_SWITCH.format(items="\n".join(f"{i + 1}. {_name(b)}" for i, b in enumerate(todo))), max_tokens=100 + 80 * len(todo))
    r = (res or {}).get("r") if isinstance(res, dict) else None
    if not isinstance(r, dict):
        return 0
    n = 0
    for i, b in enumerate(todo):
        x = r.get(str(i + 1))
        lv = level_of(x)
        if lv is None:
            continue
        facts = {k: x.get(k) for k in ("membership", "loyalty", "substitutes", "only_nearby", "unique")}
        why = ", ".join(w for w, on in (("paid membership", facts["membership"]), ("loyalty program", facts["loyalty"]),
                                        (f"{facts['substitutes']} close alternatives", True),
                                        ("often the only one nearby", facts["only_nearby"]),
                                        ("hard to copy", facts["unique"])) if on is True)
        row = rows.get(b)
        if row is None:
            row = SwitchCost(brand=b, ts=now)
            session.add(row)
        row.level, row.why, row.facts, row.v, row.second, row.ts = lv, why[:200], json.dumps(facts), SWITCH_V, None, now
        n += 1
    session.commit()
    return n


def switching_check(session, now, judge):
    """Second model: the same question for a sample of brands; agreement on the level."""
    import random
    rows = [r for r in session.query(SwitchCost).filter(SwitchCost.second.is_(None)).all() if r.v == SWITCH_V]
    random.shuffle(rows)
    rows = rows[:15]
    if not rows:
        return 0, 0, []
    res = judge(_SWITCH.format(items="\n".join(f"{i + 1}. {_name(r.brand)}" for i, r in enumerate(rows))),
                max_tokens=100 + 80 * len(rows))
    got = (res or {}).get("r") if isinstance(res, dict) else None
    if not isinstance(got, dict):
        return 0, 0, []
    n = agree = 0
    bad = []
    for i, r in enumerate(rows):
        lv = level_of(got.get(str(i + 1)))
        if lv is None:
            continue
        n += 1
        r.second = lv
        agree += lv == r.level
        if lv != r.level:
            bad.append({"brand": r.brand, "first": r.level, "second": lv})
    session.commit()
    return n, agree, bad


def _name(key):
    from engine.reality import BRANDS
    import re
    wiki = BRANDS.get(key, (key, None))[0] or key
    return re.sub(r"\s*\(.*\)$", "", wiki.replace("_", " "))


# ───────────────────────────── past episodes read for a response ─────────────────────────────
_hr_day = {"d": None, "n": 0}


def read_hist_responses(session, now=None, ask=None):
    from engine.news_history import HistEpisode
    from engine.impact import _RESP, RESP_V
    now = now or time.time()
    d = time.strftime("%Y-%m-%d", time.gmtime(now))
    _day = _hr_day
    if _day["d"] != d:
        _day.update(d=d, n=0)
    old_rows = {h.episode_id: h for h in session.query(HistResponse).all()}
    # read again: a response found by an older, looser prompt ("none" stays "none" — the new prompt only removes)
    done = {i for i, h in old_rows.items() if h.strategy == "none" or h.v == RESP_V}
    eps = [e for e in session.query(HistEpisode).filter(HistEpisode.status == "OK", HistEpisode.ab20.isnot(None),
                                                         HistEpisode.titles.isnot(None)).all()
           if e.id not in done and json.loads(e.titles or "[]")]
    read = 0
    while eps and _day["n"] < HISTRESP_CALLS_DAY:
        batch, eps = eps[:HISTRESP_BATCH], eps[HISTRESP_BATCH:]
        lines = [" | ".join(t[:120] for t in json.loads(e.titles)[:4]) for e in batch]
        if ask is None:
            from engine.narratives import ask_json as ask
        _day["n"] += 1
        res = ask(_RESP.format(items="\n".join(f"{i + 1}. {x}" for i, x in enumerate(lines))), max_tokens=40 + 25 * len(batch))
        r = (res or {}).get("r") if isinstance(res, dict) else None
        if not isinstance(r, dict):
            break
        for i, e in enumerate(batch):
            x = r.get(str(i + 1))
            if not isinstance(x, dict):
                continue
            st = x.get("strategy") if x.get("kind") == "company" and x.get("strategy") in STRATEGIES else "none"
            h = old_rows.get(e.id)
            if h is None:
                session.add(HistResponse(episode_id=e.id, strategy=st, ts=now, v=RESP_V))
            else:
                h.strategy, h.ts, h.v = st, now, RESP_V
            read += 1
        session.commit()
    return read


# ───────────────────────────── learned effects ─────────────────────────────
def _effect(group, ref):
    """How many percentage points a group's 20-day moves differ from a reference group's (no response / all cases), pulled
    towards 0 while the group's cases are few. Points, not a ratio: averages near 0 would make ratios explode."""
    if not group or not ref:
        return 0.0, len(group)
    n = len(group)
    diff = sum(group) / n - sum(ref) / len(ref)
    return round(diff * n / (n + K_EFFECT), 2), n


_eff = {"ts": 0.0, "value": None}


def effects(session, now=None):
    """{"response": {strategy: (×, cases)}, "switching": {level: (×, cases)}} learned from past and live cases (cached 1 h)."""
    from engine.news_history import HistEpisode
    from engine.impact import ImpactHit, ResponseEvent
    from engine.beliefs import bkey
    now = now or time.time()
    if _eff["value"] is not None and now - _eff["ts"] < 3600:
        return _eff["value"]
    # response: past episodes (their headlines) + live brand hits (a response by that brand within its 20 days)
    by_s = {}
    for st, ab in (session.query(HistResponse.strategy, HistEpisode.ab20)
                   .join(HistEpisode, HistEpisode.id == HistResponse.episode_id).filter(HistEpisode.ab20.isnot(None)).all()):
        by_s.setdefault(st, []).append(ab)
    evs = session.query(ResponseEvent).filter(ResponseEvent.kind == "company").all()
    for h in session.query(ImpactHit).filter(ImpactHit.done == 1, ImpactHit.ab20.isnot(None)).all():
        d0 = datetime.fromisoformat(h.day0).replace(tzinfo=timezone.utc).timestamp()
        st = next((e.strategy for e in evs if e.strategy and bkey(e.brand) == bkey(h.brand) and d0 <= e.ts <= d0 + TRADING_20 * DAY), "none")
        by_s.setdefault(st, []).append(h.ab20)
    none = by_s.get("none", [])
    resp = {s: _effect(by_s.get(s, []), none) for s in STRATEGIES}
    resp["none"] = (0.0, len(none))
    # switching: past episodes by the brand's level, against all the others
    lv = {b: l for b, l in session.query(SwitchCost.brand, SwitchCost.level).all()}
    by_l = {}
    for b, ab in session.query(HistEpisode.brand, HistEpisode.ab20).filter(HistEpisode.status == "OK", HistEpisode.ab20.isnot(None)).all():
        if lv.get(b):
            by_l.setdefault(lv[b], []).append(ab)
    every = [x for v in by_l.values() for x in v]       # against ALL cases: the narrative's damage is already an average over all
    sw = {l: _effect(by_l.get(l, []), every) for l in LEVELS}
    out = {"response": resp, "switching": sw}
    _eff.update(ts=now, value=out)
    return out


# ───────────────────────────── the estimate ─────────────────────────────
def _quantile(xs, q):
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, max(0, int(q * (len(s) - 1))))]


def estimate(session, brand, now=None):
    """Expected 20-day loss for a brand (engine/reality key) from the narratives carrying it now. None if none carries it."""
    from engine import beliefs as B, impact as I
    now = now or time.time()
    key = B.bkey(brand)
    eff = effects(session, now)
    sw = session.get(SwitchCost, key)
    sw_pts, sw_n = eff["switching"].get(sw.level, (0.0, 0)) if sw else (0.0, 0)
    seen, parts = set(), []
    for bid, br, ts, title in (session.query(B.BeliefLink.belief_id, B.BeliefLink.brand, B.BeliefLink.ts, B.BeliefLink.title)
                               .filter(B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= now - CARRY_DAYS * DAY).all()):
        if B.bkey(br) != key:
            continue
        b = B._resolve(session, bid)
        if b is None or b.retired or b.id in seen:
            continue
        seen.add(b.id)
        d = I.damage(session, b, now)
        if d["estimate_20d"] is None:
            continue
        ev = (session.query(I.ResponseEvent).filter(I.ResponseEvent.kind == "company", I.ResponseEvent.belief_id.in_(I._ids(session, b.id)))
              .order_by(I.ResponseEvent.ts.desc()).all())
        ev = next((e for e in ev if B.bkey(e.brand) == key and e.strategy), None)
        st = ev.strategy if ev else "none"
        r_pts, r_n = eff["response"].get(st, (0.0, 0))
        base = min(0.0, d["estimate_20d"])
        bad = _quantile(d.get("cases_ab20") or [], 0.1)
        bad = min(base, bad) if bad is not None else base
        parts.append({"id": b.id, "name": b.name, "base": round(base, 2), "bad": round(bad, 2), "cases": d["own_cases"],
                      "response": st, "response_pts": r_pts, "response_cases": r_n,
                      "expected": round(min(0.0, base + r_pts + sw_pts), 2),
                      "bad_case": round(min(0.0, bad + r_pts + sw_pts), 2)})
    if not parts:
        return None
    exp = max(CAP, sum(p["expected"] for p in parts))
    worst = min(parts, key=lambda p: p["bad_case"])
    bad = max(CAP, worst["bad_case"] + sum(p["expected"] for p in parts if p is not worst))
    every = [r[2] for _, r in I._space_items(session)]
    base_all = round(sum(every) / len(every), 2) if every else None
    return {"brand": key, "expected_20d": round(exp, 2), "bad_case_20d": round(bad, 2), "baseline_20d": base_all,
            "switching": {"level": sw.level if sw else None, "why": sw.why if sw else None, "pts": sw_pts, "cases": sw_n},
            "narratives": sorted(parts, key=lambda p: p["expected"])}


def record(session, now=None):
    """Today's estimate for every listed brand that a narrative carries; and the real moves of estimates whose days passed."""
    from engine import reality as R
    now = now or time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    have = {b for (b,) in session.query(LossEstimate.brand).filter(LossEstimate.day == day).all()}
    n = 0
    for k in _listed_brands():
        if k in have:
            continue
        e = estimate(session, k, now)
        if e is None:
            continue
        session.add(LossEstimate(brand=k, day=day, expected=e["expected_20d"], bad_case=e["bad_case_20d"],
                                 baseline=e["baseline_20d"], parts=json.dumps(e["narratives"])[:4000], ts=now))
        n += 1
    session.commit()
    bench = R._series(session, "$" + R.BENCH, "close")
    cache = {}
    for le in session.query(LossEstimate).filter(LossEstimate.done.is_(None)).all():
        t = R.BRANDS.get(le.brand, (None, None))[1]
        d0 = date.fromisoformat(le.day)
        if not t:
            le.done = 1
            continue
        if t not in cache:
            cache[t] = R._series(session, "$" + t, "close")
        ab = R.abnormal_return(cache[t], bench, d0, TRADING_20)
        if ab is not None:
            le.real, le.done = ab, 1
        elif d0 < date.today() - timedelta(days=TRADING_20 + 20):
            le.done = 1
    session.commit()
    return n


def test_report(session):
    """Recorded before trusted: the estimates against what really happened, and against the plain baseline."""
    rows = session.query(LossEstimate).filter(LossEstimate.real.isnot(None)).all()
    if not rows:
        return {"cases": 0, "needed": TRUST_MIN, "trusted": False,
                "note": "each estimate is checked 20 trading days after it was made; the first come in early January"}
    err = sum(abs(r.expected - r.real) for r in rows) / len(rows)
    base = [r for r in rows if r.baseline is not None]
    berr = sum(abs(r.baseline - r.real) for r in base) / len(base) if base else None
    xs, ys = [r.expected for r in rows], [r.real for r in rows]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    vx, vy = sum((x - mx) ** 2 for x in xs), sum((y - my) ** 2 for y in ys)
    corr = round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(vx * vy), 2) if vx and vy else None
    trusted = len(rows) >= TRUST_MIN and berr is not None and err < berr
    return {"cases": len(rows), "needed": TRUST_MIN, "mean_predicted": round(mx, 2), "mean_real": round(my, 2),
            "error": round(err, 2), "baseline_error": None if berr is None else round(berr, 2), "correlation": corr,
            "trusted": trusted}


def for_brand(session, brand, now=None):
    e = estimate(session, brand, now)
    t = test_report(session)
    if e is None:
        return {"brand": brand, "estimate": None, "test": t}
    return {"brand": brand, "estimate": e, "test": t}


def run(session=None, now=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        out = {}
        for name, fn in (("switching", lambda: read_switching(session, now)),
                         ("history responses", lambda: read_hist_responses(session, now)),
                         ("estimates", lambda: record(session, now))):
            try:
                out[name] = fn()
            except Exception as e:
                session.rollback()
                out[name] = f"error: {e}"[:160]
                print(f"⚠️ loss {name}: {e}")
        return out
    finally:
        if own:
            session.close()


def status(session):
    eff = effects(session)
    return {"switching_read": session.query(SwitchCost).count(), "brands_listed": len(_listed_brands()),
            "history_responses_read": session.query(HistResponse).count(),
            "learned": {"response": {k: {"points": v[0], "cases": v[1]} for k, v in eff["response"].items()},
                        "switching": {k: {"points": v[0], "cases": v[1]} for k, v in eff["switching"].items()},
                        "note": "percentage points added to the expected 20-day move (+ = less loss), learned from past cases"},
            "estimates": session.query(LossEstimate).count(), "test": test_report(session)}
