"""
The tipping-point signal, learned from our own history (13 Dec 2026). The first detector used hand-set thresholds
(several readings in a row with rising outlets and talk) and fired on 20% of the stories that tipped and on 29% of the
ones that did not — useless.

  the signal     a story is tipping when its new outlets in the last 12 hours speed up against the day before:
                 at least K new outlets in 12 h, and at least M × its pace in the 24 hours before (per 12 h).
  learned        K and M are chosen on the FIRST 60% of the days we have — the pair under which stories with the signal
                 grew (3+ new outlets in the next 3 days) most often, beyond stories of the same size without it.
  judged         only on the LAST 40%, which the choice never saw: how many of the stories that grew it caught, how many
                 that did not grow it fired on, and the lift over same-size stories, with a p from shuffling the signal
                 among stories of the same size. A signal that only looks good on the days it was chosen on is not
                 trusted.
  used           engine/transitions marks a story's tipping point with the learned K and M (until a fit exists:
                 the defaults below). Recorded only — it moves no price and no bet.
"""
import json
import random
import time

from sqlalchemy import Column, Float, Integer, Text

from db.database import Base

GROW_MIN = 3                  # "it grew": 3+ new outlets in the next 3 days
AHEAD_H = 72
STEP_H = 12                   # one moment per story every 12 h
K_GRID = (1, 2, 3, 4)
M_GRID = (0, 1, 1.5, 2, 3, 4)   # 0 = fast enough on its own, no speed-up needed
DEFAULT = {"k": 2, "m": 2.0}
MIN_FIRES = 15
EVERY_S = 24 * 3600
_state = {"fit": None, "ts": 0.0}


class TipSignalFit(Base):
    __tablename__ = "tip_signal_fits"

    id     = Column(Integer, primary_key=True, autoincrement=True)
    ts     = Column(Float, nullable=False)
    k      = Column(Integer, nullable=False)
    m      = Column(Float, nullable=False)
    report = Column(Text, nullable=True)


def fires(n12, prev24, k, m):
    return n12 >= k and (not m or n12 >= m * max(prev24 / 2.0, 0.5))


def moments(readings):
    """[(ts, outlets, new last 12 h, new in the 24 h before, grew)] from engine/predict_test readings."""
    out = []
    for arena, rs in readings.items():
        if not rs:
            continue
        last_ts = rs[-1][0]
        seen = {}
        for ts, rows in rs:
            for sid, o, _r12, _sc in rows:
                seen.setdefault(sid, []).append((ts, o))
        for sid, pts in seen.items():
            nxt = -1e18

            def at(t):                                # outlets known at time t (last reading at or before it)
                v = None
                for ts_, o_ in pts:
                    if ts_ > t:
                        break
                    v = o_
                return v
            for ts, o in pts:
                if ts < nxt or ts + AHEAD_H * 3600 > last_ts:
                    continue
                o12, o36 = at(ts - 12 * 3600), at(ts - 36 * 3600)
                if o12 is None or o36 is None:
                    continue
                nxt = ts + STEP_H * 3600
                later = [p[1] for p in pts if ts < p[0] <= ts + AHEAD_H * 3600]
                grew = (max(later) - o if later else 0) >= GROW_MIN
                out.append((ts, o, max(0, o - o12), max(0, o12 - o36), grew))
    return out


def _size_bin(o):
    return 0 if o <= 2 else 1 if o <= 4 else 2 if o <= 8 else 3


def lift(rows, k, m):
    """Weighted over size bins: P(grew | signal) − P(grew | no signal); and how often it fired."""
    by = {}
    for _ts, o, n12, p24, g in rows:
        by.setdefault(_size_bin(o), []).append((fires(n12, p24, k, m), g))
    tot, w, n_sig = 0.0, 0, 0
    for xs in by.values():
        s = [g for f, g in xs if f]
        ns = [g for f, g in xs if not f]
        n_sig += len(s)
        if s and ns:
            tot += len(s) * (sum(s) / len(s) - sum(ns) / len(ns))
            w += len(s)
    return (tot / w if w else 0.0), n_sig


def fit(readings, perms=500, seed=11):
    rows = sorted(moments(readings))
    out = {"what": "tipping signal learned on the first 60% of days, judged on the last 40%", "moments": len(rows),
           "grew": sum(1 for r in rows if r[4])}
    if len(rows) < 200 or out["grew"] < 20:
        return out | {"verdict": f"collecting — {len(rows)} moments, {out['grew']} that grew (200 and 20 needed)"}
    cut = rows[int(len(rows) * 0.6)][0]
    train = [r for r in rows if r[0] < cut]
    test = [r for r in rows if r[0] >= cut]
    best = None
    for k in K_GRID:
        for m in M_GRID:
            l, n = lift(train, k, m)
            g = [r for r in train if r[4]]
            c = sum(1 for r in g if fires(r[2], r[3], k, m)) / len(g) if g else 0
            score = l * (c ** 0.5)          # a strong signal that catches almost nothing is not a detector
            if n >= MIN_FIRES and (best is None or score > best[3]):
                best = (l, k, m, score)
    if best is None:
        return out | {"verdict": "no signal fired often enough on the learning days"}
    _l, k, m, _score = best
    l_test, n_test = lift(test, k, m)
    grew = [r for r in test if r[4]]
    calm = [r for r in test if not r[4]]
    caught = sum(1 for r in grew if fires(r[2], r[3], k, m)) / len(grew) if grew else None
    alarm = sum(1 for r in calm if fires(r[2], r[3], k, m)) / len(calm) if calm else None
    # p: shuffle the signal among same-size moments of the test days
    rng = random.Random(seed)
    sig = [fires(r[2], r[3], k, m) for r in test]
    bins = {}
    for i, r in enumerate(test):
        bins.setdefault(_size_bin(r[1]), []).append(i)
    better = 0
    for _ in range(perms):
        s2 = list(sig)
        for idx in bins.values():
            vals = [s2[i] for i in idx]
            rng.shuffle(vals)
            for i, v in zip(idx, vals):
                s2[i] = v
        fake = [(r[0], r[1], 9 if s2[i] else 0, 0, r[4]) for i, r in enumerate(test)]
        if lift(fake, 1, 1.0)[0] >= l_test:
            better += 1
    p = round((better + 1) / (perms + 1), 4)
    out |= {"k": k, "m": m, "learned_on_moments": len(train), "judged_on_moments": len(test),
            "lift_on_learning_days": round(best[0], 3), "lift_on_new_days": round(l_test, 3), "p": p,
            "fired_on_new_days": n_test, "caught": None if caught is None else round(caught, 3),
            "false_alarm_rate": None if alarm is None else round(alarm, 3)}
    rule = (f"{k}+ new outlets in 12 h" if not m else f"{k}+ new outlets in 12 h and {m}× the pace of the day before")
    if l_test >= 0.1 and p < 0.05:
        v = (f"useful on days it never saw: with the signal ({rule}) a story grew {l_test:+.0%} more often than one of "
             f"the same size without it (p {p}); it caught {caught:.0%} of the stories that grew, fired on {alarm:.0%} "
             "of the others")
    else:
        v = (f"not useful on new days: best rule on the learning days was {rule}, but on new days it adds "
             f"{l_test:+.0%} (p {p})")
    return out | {"rule": rule, "verdict": v}


def current(session=None):
    """The learned K and M (or the defaults until a useful fit exists). Read with its own session, never the caller's:
    whatever happens here must not touch the caller's unfinished work (a listing in progress)."""
    if _state["fit"] is not None and time.time() - _state["ts"] < 3600:
        return _state["fit"]
    from db.database import SessionLocal
    own = SessionLocal()
    try:
        TipSignalFit.__table__.create(bind=own.get_bind(), checkfirst=True)
        row = own.query(TipSignalFit).order_by(TipSignalFit.ts.desc()).first()
        f = {"k": row.k, "m": row.m} if row else dict(DEFAULT)
    except Exception:
        f = dict(DEFAULT)
    finally:
        own.close()
    _state.update(fit=f, ts=time.time())
    return f


def save(session, rep, now=None):
    """Keep a fit only when it held up on the new days; otherwise the detector keeps what it had."""
    if rep.get("k") is None or not str(rep.get("verdict", "")).startswith("useful"):
        return False
    TipSignalFit.__table__.create(bind=session.get_bind(), checkfirst=True)
    session.add(TipSignalFit(ts=now or time.time(), k=rep["k"], m=rep["m"], report=json.dumps(rep)))
    session.commit()
    _state.update(fit={"k": rep["k"], "m": rep["m"]}, ts=time.time())
    return True
