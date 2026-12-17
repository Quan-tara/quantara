"""
What trouble costs the whole sector (17 Dec 2026) — small businesses included.

The bet settles on something certain; the COST is proven here, by research over the whole sector. The only free number that
measures the revenue of every US restaurant — chains, franchisees and the local diner alike — is the Census Bureau's monthly
"Advance Monthly Sales for Retail and Food Services" (food services & drinking places, NAICS 722, seasonally adjusted,
about 5,000 firms sampled and weighted to the whole sector). Read monthly from FRED (series RSFSDP; all retail & food
services RSAFS as the reference), no key needed.

The test (recorded only): in months when more trouble hit restaurant brands (past episodes since 2023, engine/news_history),
did restaurants as a whole sell less — growth of food services against growth of all retail, so a weak economy is not
counted as trouble — that month or the month after? Also: months with more episodes where people acted (engine/acts) and
months with more episodes carrying a narrative (engine/impact). Rank correlation with p from shuffling months; two months
tested at once → read p against 0.025.

Limits, said on the page: about 40 months so far, so only a large effect can show; one national number, so it cannot tell
which narrative did it — it says whether trouble at the brands people talk about travels to the whole sector.
"""
import csv
import io
import time

from sqlalchemy import Column, Float, String

from db.database import Base

SERIES = {"food": "RSFSDP", "total": "RSAFS"}
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}"
SINCE = "2023-01"
FETCH_EVERY_S = 24 * 3600
MIN_MONTHS = 24
ALPHA = 0.025
PERMS = 4000
_state = {"fetched": 0.0, "last": None}


class SectorMonth(Base):
    __tablename__ = "sector_months"

    month = Column(String(7), primary_key=True)            # YYYY-MM
    food  = Column(Float, nullable=True)                   # food services & drinking places, $ millions, seasonally adjusted
    total = Column(Float, nullable=True)                   # all retail & food services, the same
    ts    = Column(Float, nullable=False)


def restaurant_brands():
    """Brand keys that are restaurants (and food delivery) — the part of food the Census series covers."""
    from engine.reality import BRANDS
    keys = list(BRANDS)
    out = set(keys[:keys.index("dairy queen") + 1]) | {"doordash", "instacart"}
    try:
        from engine.consumer import WIDE_BRANDS
        out |= {k for k, v in WIDE_BRANDS.items() if v[0] == "fast food & restaurants"}
    except Exception:
        pass
    return out


def _get(series):
    import requests
    r = requests.get(FRED.format(series), timeout=30, headers={"User-Agent": "Mozilla/5.0 (compatible; QuantaraBot/1.0)"})
    r.raise_for_status()
    out = {}
    for row in csv.reader(io.StringIO(r.text)):
        if len(row) < 2 or not row[0][:4].isdigit():
            continue
        try:
            out[row[0][:7]] = float(row[1])
        except ValueError:
            continue
    return out


def fetch(session, now=None, get=None):
    now = now or time.time()
    SectorMonth.__table__.create(bind=session.get_bind(), checkfirst=True)
    get = get or _get
    data = {k: get(s) for k, s in SERIES.items()}
    n = 0
    for m in sorted(set(data["food"]) | set(data["total"])):
        if m < "2021-01":
            continue
        session.merge(SectorMonth(month=m, food=data["food"].get(m), total=data["total"].get(m), ts=now))
        n += 1
    session.commit()
    _state.update(fetched=now, last=None)
    return n


def _pressure(session):
    """{month: (restaurant episodes, with an act, carrying a narrative)} from past episodes."""
    from engine.news_history import HistEpisode
    rb = restaurant_brands()
    acts, carries = {}, {}
    try:
        from engine.acts import HistAct, V
        acts = {h.episode_id: h.kinds != "none" for h in session.query(HistAct).filter(HistAct.v == V).all()}
    except Exception:
        session.rollback()
    try:
        from engine.impact import HistBelief
        carries = {i: bool(c) for i, c in session.query(HistBelief.episode_id, HistBelief.carries).all()}
    except Exception:
        session.rollback()
    out = {}
    for e in session.query(HistEpisode).filter(HistEpisode.status == "OK").all():
        if e.brand not in rb or not e.day:
            continue
        m = e.day[:7]
        a, b, c = out.get(m, (0, 0, 0))
        out[m] = (a + 1, b + (1 if acts.get(e.id) else 0), c + (1 if carries.get(e.id) else 0))
    return out


def _rel_growth(rows):
    """{month: food growth − all-retail growth, % points}, from consecutive months."""
    out, prev = {}, None
    for r in rows:
        if prev and r.food and r.total and prev.food and prev.total:
            out[r.month] = round(100 * (r.food / prev.food - r.total / prev.total), 3)
        prev = r
    return out


def _next(m):
    y, mo = int(m[:4]), int(m[5:7])
    return f"{y + (mo == 12)}-{(mo % 12) + 1:02d}"


def _perm_r(x, y, seed=11):
    """Spearman r and a one-sided p for r < 0 (more trouble, weaker sales) from shuffling months."""
    import numpy as np
    from engine.predict_test import _ranks, _corr
    rx, ry = _ranks(x), _ranks(y)
    r = _corr(rx, ry)
    rng = np.random.default_rng(seed)
    hits = sum(1 for _ in range(PERMS) if _corr(rng.permutation(rx), ry) <= r)
    return round(r, 3), round((hits + 1) / (PERMS + 1), 4)


def test(session, now=None):
    SectorMonth.__table__.create(bind=session.get_bind(), checkfirst=True)
    rows = session.query(SectorMonth).order_by(SectorMonth.month).all()
    g = _rel_growth(rows)
    pr = _pressure(session)
    months = sorted(m for m in g if m >= SINCE and m <= max(pr or ["0"]))
    out = {"what": "the whole US restaurant sector (Census monthly sales of food services & drinking places, small businesses "
                   "included): in months with more trouble at restaurant brands, did restaurants as a whole sell less than "
                   "all retail — that month or the next?",
           "source": "U.S. Census Bureau, Advance Monthly Sales for Retail and Food Services, via FRED (RSFSDP, RSAFS)",
           "months": len(months), "latest_month": rows[-1].month if rows else None,
           "episodes": sum(pr.get(m, (0, 0, 0))[0] for m in months)}
    if len(months) < MIN_MONTHS:
        return out | {"verdict": f"collecting — {len(months)} months with sales and episodes, {MIN_MONTHS} needed"
                                 + (f" ({_state['last']})" if _state["last"] else "")}
    res, parts, sup = {}, [], False
    for name, i in (("any_trouble", 0), ("people_acted", 1), ("carries_a_narrative", 2)):
        x = [pr.get(m, (0, 0, 0))[i] for m in months]
        if not any(x):
            res[name] = None
            continue
        same = _perm_r(x, [g[m] for m in months])
        nxt_m = [m for m in months if _next(m) in g]
        nxt = _perm_r([pr.get(m, (0, 0, 0))[i] for m in nxt_m], [g[_next(m)] for m in nxt_m])
        hi = sorted(months, key=lambda m: pr.get(m, (0, 0, 0))[i])
        third = max(1, len(hi) // 3)
        gap = (sum(g[m] for m in hi[-third:]) / third) - (sum(g[m] for m in hi[:third]) / third)
        res[name] = {"same_month": {"r": same[0], "p": same[1]}, "next_month": {"r": nxt[0], "p": nxt[1]},
                     "busiest_third_minus_quietest_points": round(gap, 2)}
        best = min((same, "the same month"), (nxt, "the next month"), key=lambda t: t[0][1])
        if best[0][0] < 0 and best[0][1] < ALPHA:
            sup = True
            parts.append(f"{name.replace('_', ' ')}: restaurants sold less than all retail in {best[1]} (r {best[0][0]:+.2f}, "
                         f"p {best[0][1]}; busiest third of months {gap:+.2f} points against the quietest)")
        else:
            parts.append(f"{name.replace('_', ' ')}: no clear link (same month r {same[0]:+.2f} p {same[1]}, next month "
                         f"r {nxt[0]:+.2f} p {nxt[1]})")
    return out | {"by_pressure": res, "verdict": ("supported — " if sup else "not shown — ") + "; ".join(parts)}


def status(session):
    try:
        n = session.query(SectorMonth).count()
    except Exception:
        session.rollback()
        n = 0
    return {"months": n, "fetched": _state["fetched"] or None, "last_problem": _state["last"]}


def run(session=None, now=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        if now - _state["fetched"] < FETCH_EVERY_S:
            return 0
        try:
            return fetch(session, now)
        except Exception as e:
            session.rollback()
            _state["fetched"] = now - FETCH_EVERY_S + 3600        # try again in an hour
            _state["last"] = f"could not read the Census series: {e}"[:160]
            return 0
    finally:
        if own:
            session.close()
