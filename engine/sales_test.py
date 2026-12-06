"""
Does trouble show up in sales? (6 Dec 2026) — RECORDED ONLY, nothing on the site depends on it yet.

Share prices barely move after most reputation trouble (131 past cases: -0.3% on average after 20 trading days), but
real damage shows in sales: Bud Light lost about a quarter of its volume, Starbucks' boycott showed in falling
same-store sales. So the loss link is tested where companies report it, every quarter, for free:

  comparable sales  same-store / comparable sales change for the quarter, per brand (US where reported; organic sales
                    growth for packaged food and drink), read by the AI from the company's earnings release (SEC 8-K,
                    item 2.02, exhibit 99) — READ_PER_RUN releases per run, DAILY_CALLS AI calls a day.
  revenue growth    quarterly revenue against the same quarter a year before (SEC XBRL, engine/outcomes) — already
                    collected, a rougher second measure (prices, acquisitions and new stores move it too).

Trouble per brand and quarter comes from the mechanically sampled past episodes since 2023 (engine/news_history: a day
when trouble coverage about the brand jumps — blow-ups and fizzles alike), and whether the episode carried a narrative
(engine/impact.HistBelief). Each quarter's sales number is first adjusted twice: against the brand's own average
(some chains always grow faster) and against all brands in the same quarter (an industry-wide slump is not trouble).
The test: are adjusted sales weaker in quarters with trouble — the same quarter, and the quarter after? Measured as the
difference in percentage points, with a permutation p-value (how often shuffled quarters show a gap as large).

Needs SEC_CONTACT (the SEC asks every caller to name a contact). Shown in /api/audit ("sales") and on /checks.
"""
import os
import random
import re
import statistics
import time
from datetime import date, timedelta

import requests
from sqlalchemy import Column, Float, Integer, String

from db.database import Base

SINCE = "2022-10-01"          # releases from here: quarters from late 2022, so 2023's trouble has a quarter before and after
READ_PER_RUN = 4
DAILY_CALLS = 80
FILINGS_EVERY_H = 24          # a company's filing list is looked up once a day
TICKERS_PER_RUN = 4
SKIP_TICKERS = {"BRK-B", "NSRGY", "BUD"}   # the brand is a sliver of a conglomerate / files abroad (no 8-K releases)
MIN_TROUBLE_Q = 15            # quarters with trouble needed before a result is shown as more than "collecting"
PERMUTATIONS = 2000

_calls = {"day": None, "n": 0}
_st = {"tickers": None, "last": None}


class SalesFiling(Base):
    """One earnings release (8-K, item 2.02) of a company we track."""
    __tablename__ = "sales_filings"

    acc     = Column(String(25), primary_key=True)      # SEC accession number
    ticker  = Column(String(12), nullable=False, index=True)
    cik     = Column(Integer, nullable=False)
    filed   = Column(String(10), nullable=False)
    doc     = Column(String(200), nullable=True)        # the 8-K's main document (fallback when no exhibit is found)
    read    = Column(Integer, nullable=True)            # 1 = read, 0 = nothing usable in it
    ts      = Column(Float, nullable=False)


class SalesComp(Base):
    """A brand's comparable (or organic) sales change for one quarter, read from its company's release."""
    __tablename__ = "sales_comps"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    brand       = Column(String(40), nullable=False, index=True)
    quarter_end = Column(String(10), nullable=False)
    comp        = Column(Float, nullable=False)           # percent, e.g. -2.1
    kind        = Column(String(80), nullable=True)       # what the release calls it ("U.S. comparable sales")
    acc         = Column(String(25), nullable=True)
    ts          = Column(Float, nullable=False)


# ─────────────────────────────── collecting ───────────────────────────────
def _contact():
    return os.getenv("SEC_CONTACT", "").strip()


def _get(url, as_json=True):
    r = requests.get(url, timeout=30, headers={"User-Agent": f"Quantara research {_contact()}"})
    if r.status_code != 200:
        raise RuntimeError(f"SEC HTTP {r.status_code}")
    return r.json() if as_json else r.text


def _budget(now):
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if _calls["day"] != day:
        _calls.update(day=day, n=0)
    return DAILY_CALLS - _calls["n"]


def _brands_by_ticker():
    from engine.reality import BRANDS
    out = {}
    for k, (_w, t) in BRANDS.items():
        if t and t.upper() not in SKIP_TICKERS:
            out.setdefault(t.upper(), []).append(k)
    return out


def collect_filings(session, now=None):
    """New earnings releases of the tracked companies (the SEC's filing list, once a day per company)."""
    now = now or time.time()
    if _st["tickers"] is None:
        d = _get("https://www.sec.gov/files/company_tickers.json")
        _st["tickers"] = {v["ticker"].upper(): int(v["cik_str"]) for v in d.values()}
    looked = _st.setdefault("looked", {})
    due = [t for t in _brands_by_ticker() if t in _st["tickers"] and now - looked.get(t, 0) >= FILINGS_EVERY_H * 3600]
    have = {a for (a,) in session.query(SalesFiling.acc).all()}
    added = 0
    for t in due[:TICKERS_PER_RUN]:
        looked[t] = now
        cik = _st["tickers"][t]
        rec = (_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json").get("filings") or {}).get("recent") or {}
        for form, filed, acc, items, doc in zip(rec.get("form", []), rec.get("filingDate", []), rec.get("accessionNumber", []),
                                                rec.get("items", []), rec.get("primaryDocument", [])):
            if form == "8-K" and "2.02" in (items or "") and filed >= SINCE and acc not in have:
                session.add(SalesFiling(acc=acc, ticker=t, cik=cik, filed=filed, doc=doc, ts=now))
                have.add(acc)
                added += 1
        time.sleep(0.2)
    session.commit()
    return added


def _text(html):
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = re.sub(r"&nbsp;|&#160;", " ", t)
    t = re.sub(r"&amp;", "&", t)
    return re.sub(r"\s+", " ", t).strip()


def _release_text(f):
    """The press release: the 8-K's exhibit 99 (the file the SEC index lists as EX-99…), else the 8-K itself."""
    base = f"https://www.sec.gov/Archives/edgar/data/{f.cik}/{f.acc.replace('-', '')}"
    name = None
    try:
        idx = _get(base + "/index.json")
        files = [x.get("name", "") for x in (idx.get("directory") or {}).get("item", [])]
        ex = [n for n in files if re.search(r"ex[-_]?99", n, re.I) and n.lower().endswith((".htm", ".html", ".txt"))]
        name = sorted(ex)[0] if ex else None
    except Exception:
        name = None
    return _text(_get(f"{base}/{name or f.doc}", as_json=False))


_PROMPT = """Below is the start of a US company's quarterly earnings release ({ticker}).
For each of these brands: {brands}
give the brand's COMPARABLE SALES change for the quarter in percent — also called same-store sales, comp sales or
same-restaurant sales; use the U.S. figure when U.S. and international are given separately; for a company that reports
none (packaged food or drinks), give its organic sales growth (organic net revenue). Use null when the release gives
neither for that brand. Also give the last day of the quarter the release is about.
Answer JSON only: {{"quarter_end": "YYYY-MM-DD", "brands": {{"<brand>": {{"value": -1.5, "kind": "U.S. comparable sales"}}}}}}

Release:
{text}"""


def read_filings(session, now=None, ask=None):
    """Reads unread releases with the AI: one call per release, for every tracked brand of that company."""
    now = now or time.time()
    if ask is None:
        from engine.narratives import ask_json as ask
    by_t = _brands_by_ticker()
    done = 0
    for f in (session.query(SalesFiling).filter(SalesFiling.read.is_(None)).order_by(SalesFiling.filed).limit(READ_PER_RUN).all()):
        if _budget(now) <= 0:
            break
        try:
            text = _release_text(f)
        except Exception as e:
            _st["last"] = f"{f.ticker} {f.filed}: {e}"[:160]
            continue
        brands = by_t.get(f.ticker) or []
        _calls["n"] += 1
        res = ask(_PROMPT.format(ticker=f.ticker, brands=", ".join(brands), text=text[:14000]), max_tokens=60 + 40 * len(brands))
        if not isinstance(res, dict):
            try:
                from engine.narratives import _ask_state
                _st["last"] = f"the AI gave no usable answer ({_ask_state.get('last_error') or '?'}) — tried again next run"
            except Exception:
                _st["last"] = "the AI gave no usable answer"
            break
        _st["last"] = None
        qe = str(res.get("quarter_end") or "")[:10]
        got = 0
        try:
            date.fromisoformat(qe)
        except ValueError:
            qe = None
        for b, x in ((res.get("brands") or {}) if qe else {}).items():
            k = str(b).strip().lower()
            v = x.get("value") if isinstance(x, dict) else x
            if k not in brands or not isinstance(v, (int, float)) or abs(v) > 60:
                continue
            session.query(SalesComp).filter(SalesComp.brand == k, SalesComp.quarter_end == qe).delete()
            session.add(SalesComp(brand=k, quarter_end=qe, comp=float(v), kind=(str(x.get("kind") or "")[:80] or None)
                                  if isinstance(x, dict) else None, acc=f.acc, ts=now))
            got += 1
        f.read = 1 if got else 0
        session.commit()
        done += 1
    return done


# ─────────────────────────────── the test ───────────────────────────────
def _trouble(session):
    """{brand: [(day, carries a narrative?)]} — the past trouble episodes since 2023."""
    from engine.news_history import HistEpisode
    from engine.impact import HistBelief
    carries = {i: c for i, c in session.query(HistBelief.episode_id, HistBelief.carries).all()}
    out = {}
    for i, b, d in session.query(HistEpisode.id, HistEpisode.brand, HistEpisode.day).filter(HistEpisode.status == "OK").all():
        out.setdefault(b, []).append((d, bool(carries.get(i))))
    return out


def _adjust(rows):
    """rows: [(unit, quarter_end, value)] → {(unit, quarter_end): value adjusted for the unit's own average and for the
    quarter (median over all units, by calendar quarter)."""
    by_u = {}
    for u, q, v in rows:
        by_u.setdefault(u, []).append(v)
    mean_u = {u: statistics.mean(vs) for u, vs in by_u.items() if len(vs) >= 4}
    de = [(u, q, v - mean_u[u]) for u, q, v in rows if u in mean_u]
    by_cq = {}
    for u, q, v in de:
        by_cq.setdefault(_cal_q(q), []).append(v)
    med = {k: statistics.median(vs) for k, vs in by_cq.items() if len(vs) >= 3}
    return {(u, q): v - med[_cal_q(q)] for u, q, v in de if _cal_q(q) in med}


def _cal_q(q):
    d = date.fromisoformat(q) - timedelta(days=20)      # fiscal quarters ending in early Jan count with Q4
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


def _hit(episodes, q, lag, narrative_only):
    """Trouble in the quarter ending q (lag 0) or in the quarter before it (lag 1)."""
    end = date.fromisoformat(q) - timedelta(days=91 * lag)
    start = end - timedelta(days=91)
    return any(start.isoformat() < d <= end.isoformat() and (c or not narrative_only) for d, c in episodes)


def _compare(adj, trouble, units, lag, narrative_only, seed=7):
    keys = sorted(adj)
    flag = {k: _hit(trouble.get(k[0], []) if units is None else [e for b in units.get(k[0], []) for e in trouble.get(b, [])],
                    k[1], lag, narrative_only) for k in keys}
    yes = [adj[k] for k in keys if flag[k]]
    no = [adj[k] for k in keys if not flag[k]]
    if len(yes) < 3 or len(no) < 3:
        return {"quarters_with_trouble": len(yes), "quarters_without": len(no), "gap_points": None, "p": None}
    gap = statistics.mean(yes) - statistics.mean(no)
    vals, k = list(adj[k] for k in keys), len(yes)
    rnd = random.Random(seed)
    worse = 0
    for _ in range(PERMUTATIONS):
        rnd.shuffle(vals)
        if statistics.mean(vals[:k]) - statistics.mean(vals[k:]) <= gap:
            worse += 1
    return {"quarters_with_trouble": len(yes), "quarters_without": len(no), "gap_points": round(gap, 2),
            "p": round((worse + 1) / (PERMUTATIONS + 1), 4)}


def _verdict(r, measure):
    if r["gap_points"] is None or r["quarters_with_trouble"] < MIN_TROUBLE_Q:
        return f"collecting — {r['quarters_with_trouble']} quarters with trouble so far, {MIN_TROUBLE_Q} needed"
    g = r["gap_points"]
    p = "under 0.001" if r["p"] < 0.001 else r["p"]
    if g < 0 and r["p"] <= 0.05:
        return f"{measure} were {abs(g):.1f} points weaker in quarters with trouble — unlikely to be chance (p {p})"
    if g < 0:
        return f"{measure} were {abs(g):.1f} points weaker in quarters with trouble, but that could be chance (p {p})"
    return f"no weakness: {measure} were {g:+.1f} points in quarters with trouble (p {p})"


def report(session):
    from db.models import RevenueQuarter
    from engine.reality import BRANDS
    trouble = _trouble(session)
    out = {}
    comps = [(c.brand, c.quarter_end, c.comp) for c in session.query(SalesComp).all()]
    adj = _adjust(comps)
    out["comparable_sales"] = {"brand_quarters": len(comps), "brands": len({c[0] for c in comps})}
    for lag, name in ((0, "same_quarter"), (1, "quarter_after")):
        for only, tag in ((False, "any_trouble"), (True, "narrative")):
            r = _compare(adj, trouble, None, lag, only)
            r["verdict"] = _verdict(r, "comparable sales")
            out["comparable_sales"][f"{name}_{tag}"] = r
    # revenue growth: per company (a parent's revenue carries all its brands' trouble)
    tick = {}
    for k, (_w, t) in BRANDS.items():
        if t and t.upper() not in SKIP_TICKERS:
            tick.setdefault(t.upper(), []).append(k)
    seen, rev = set(), []
    for b, end, yoy in session.query(RevenueQuarter.brand, RevenueQuarter.end, RevenueQuarter.yoy).filter(RevenueQuarter.yoy.isnot(None)).all():
        t = (BRANDS.get(b) or (None, None))[1]
        if not t or t.upper() in SKIP_TICKERS or end < SINCE or (t.upper(), end) in seen:
            continue
        seen.add((t.upper(), end))
        rev.append((t.upper(), end, 100 * yoy))
    radj = _adjust(rev)
    out["revenue_growth"] = {"company_quarters": len(rev)}
    for lag, name in ((0, "same_quarter"), (1, "quarter_after")):
        r = _compare(radj, trouble, tick, lag, False)
        r["verdict"] = _verdict(r, "revenue growth")
        out["revenue_growth"][f"{name}_any_trouble"] = r
    return out


def status(session):
    try:
        read = session.query(SalesFiling).filter(SalesFiling.read == 1).count()
        total = session.query(SalesFiling).count()
        rep = report(session)
    except Exception as e:
        session.rollback()
        return {"error": str(e)[:160]}
    return {"on": bool(_contact()), "releases_found": total, "releases_read": read, "last_problem": _st["last"],
            "ai_calls_today": _calls["n"] if _calls["day"] == time.strftime("%Y-%m-%d", time.gmtime()) else 0, **rep,
            "note": "recorded only: are sales weaker in quarters when a brand was in trouble? Adjusted for each brand's "
                    "own average and for the quarter across all brands."}


def run(session=None, now=None, ask=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        for t in (SalesFiling.__table__, SalesComp.__table__):
            t.create(bind=session.get_bind(), checkfirst=True)
        if not _contact():
            return 0
        now = now or time.time()
        try:
            collect_filings(session, now)
        except Exception as e:
            session.rollback()
            _st["last"] = f"filing list: {e}"[:160]
        n = read_filings(session, now, ask)
        if n:
            print(f"🧾 sales test: {n} earnings release{'s' if n != 1 else ''} read")
        return n
    finally:
        if own:
            session.close()
