"""
Phase C (29 Nov 2026): what narratives DO and how long they LIVE — RECORDED ONLY
===================================================================================
Shiller's narratives matter because they change behaviour, and they live for decades, coming back in waves.
Three measurements on the narratives of engine/beliefs.py — nothing here changes listing, bets, prices or the index.

1. Behaviour — does the belief make people act?
   The AI turns each narrative's action ("switch to store brands") into 3 phrases people would search if they acted on
   it ("store brand", "unit price comparison"…). Once a day those phrases go through the same Google Trends check as the
   story behaviour check (engine/behaviour.assess): last 7 days vs the 8 weeks before. Brand-free on purpose: it measures
   the belief, not one company.

2. History — the long life of the narrative.
   1–2 core phrases ("shrinkflation", "price gouging") are fetched once a month for the whole Google Trends history
   (monthly, since 2004, US): the peak, earlier flare-ups, and where it stands now against that peak.

3. Cross-excitation — does one narrative make another rise?
   From the daily carrier counts: for every pair of narratives, is B's rise 1–7 days after A's rise stronger than
   the reverse? Needs weeks of data — the recording is simply the narrative history itself, so the clock started
   with Phase A; cross() can be read any time and says when there is too little data.

Google Trends has no official API; we share engine/behaviour's session and its 6-hour back-off when Google refuses.
"""
import json
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

SEARCH_EVERY_H = 24
HISTORY_EVERY_D = 30
MAX_PER_RUN = 2                 # Google calls per collector run, on top of the story checks (gentle)
PAUSE_S = 6
TERMS_V = 1


class BeliefTerms(Base):
    __tablename__ = "belief_terms"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    belief_id = Column(Integer, nullable=False, unique=True, index=True)
    action    = Column(String(400), nullable=True)      # JSON list: phrases people search when they act on it
    history   = Column(String(200), nullable=True)      # JSON list: the narrative's core phrases
    ts        = Column(Float, nullable=False)
    v         = Column(Integer, nullable=True)


class BeliefSearch(Base):
    __tablename__ = "belief_searches"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    belief_id = Column(Integer, nullable=False, index=True)
    ts        = Column(Float, nullable=False, index=True)
    kind      = Column(String(10), nullable=False)      # "action" (daily, 3 months) or "history" (monthly, since 2004)
    status    = Column(String(10), nullable=False, default="OK")
    result    = Column(Text, nullable=True)
    series    = Column(Text, nullable=True)
    error     = Column(String(300), nullable=True)


_PROMPT = """For each economic narrative below (a belief people hold about US food & drink companies, and what it tells them to do),
give the Google searches a US consumer would type if they ACTED on it, and the narrative's core phrase.
- action: 3 short phrases (2-4 words, lowercase, no brand names) someone acting on the belief would search, e.g. "store brand", "unit price"
- history: 1 or 2 short phrases (1-3 words) that name the narrative itself and have been searched for years, e.g. "shrinkflation", "price gouging"
{items}
Answer JSON only: {{"terms": {{"<id>": {{"action": ["", "", ""], "history": [""]}}}}}}"""


def _clean_terms(v, n):
    out = []
    for x in v or []:
        if isinstance(x, str):
            t = " ".join(x.lower().strip().strip('"').split())[:40]
            if t and t not in out:
                out.append(t)
    return out[:n]


def ensure_terms(session, beliefs, now=None, ask=None):
    """Phrases for narratives that have none yet: one AI call for all of them. Returns how many got terms."""
    from engine import beliefs as B
    now = now or time.time()
    have = {b for (b,) in session.query(BeliefTerms.belief_id).filter(BeliefTerms.belief_id.in_([b.id for b in beliefs])).all()}
    todo = [b for b in beliefs if b.id not in have][:15]
    if not todo or B._budget(now) <= 0:
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    B._calls["n"] += 1
    items = "\n".join(f'{b.id}: "{b.name}" — {b.claim} → {b.action or "?"}' for b in todo)
    try:
        res = ask(_PROMPT.format(items=items), max_tokens=80 + 60 * len(todo))
    except Exception:
        res = None
    n = 0
    for k, v in ((res or {}).get("terms") or {}).items():
        try:
            bid = int(k)
        except Exception:
            continue
        if bid not in {b.id for b in todo} or not isinstance(v, dict):
            continue
        act, hist = _clean_terms(v.get("action"), 3), _clean_terms(v.get("history"), 2)
        if act or hist:
            session.add(BeliefTerms(belief_id=bid, action=json.dumps(act), history=json.dumps(hist), ts=now, v=TERMS_V))
            n += 1
    if n:
        session.commit()
    return n


def history_summary(series):
    """Monthly 0–100 series since 2004 → the peak, earlier flare-ups (local peaks ≥ 40% of the all-time peak, a year apart)
    and where it stands now. series: {"months": ["2004-01", …], "terms": {term: [values]}}."""
    months = series.get("months") or []
    terms = series.get("terms") or {}
    if not months or not terms:
        return None
    total = [sum(v[i] if i < len(v) else 0 for v in terms.values()) for i in range(len(months))]
    peak = max(total) if total else 0
    if peak <= 0:
        return {"peak": None, "flareups": [], "now_pct": 0, "first_year": None}
    pk_i = total.index(peak)
    first = next((months[i][:4] for i, v in enumerate(total) if v > 0), None)
    flare, last_i = [], -99
    for i in range(1, len(total) - 1):
        if total[i] >= 0.4 * peak and total[i] >= total[i - 1] and total[i] >= total[i + 1] and i - last_i >= 12:
            flare.append(months[i][:7])
            last_i = i
    now3 = sum(total[-3:]) / min(3, len(total))
    return {"peak": months[pk_i][:7], "flareups": flare, "first_year": first, "now_pct": round(100 * now3 / peak)}


def _check(session, b, terms, kind, now):
    """One Google Trends call for one narrative."""
    from engine import behaviour as BH
    rec = BeliefSearch(belief_id=b.id, ts=now, kind=kind)
    try:
        if kind == "action":
            s = BH.fetch_series(terms, "US", "today 3-m")
            rec.result, rec.series = json.dumps(BH.assess(s)), json.dumps(s)
        else:
            s = BH.fetch_series(terms, "US", "all")
            n = max((len(v) for v in s.values()), default=0)
            y, m, months = 2004, 1, []
            for _ in range(n):
                months.append(f"{y:04d}-{m:02d}")
                m += 1
                if m > 12:
                    y, m = y + 1, 1
            ser = {"months": months, "terms": s}
            rec.series, rec.result = json.dumps(ser), json.dumps(history_summary(ser))
        if not any(any(v) for v in s.values()):
            rec.status, rec.error = "NO_DATA", "Google Trends returned no data"
    except Exception as e:
        rec.status, rec.error = "ERROR", str(e)[:300]
        if "429" in str(e) or "HTTP 4" in str(e):
            BH._state["blocked_until"] = time.time() + BH.BACKOFF_H * 3600
            BH._state["session"] = None
    session.add(rec)
    session.commit()
    return rec


def run(session=None, now=None, ask=None):
    """Called from the collector after the story behaviour checks. Gentle: MAX_PER_RUN Google calls."""
    from engine import beliefs as B
    from engine import behaviour as BH
    if not B.enabled():
        return 0
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        live = (session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None), B.Belief.last_ts >= now - 30 * 86400)
                .order_by(B.Belief.last_ts.desc()).all())
        if not live:
            return 0
        try:
            ensure_terms(session, live, now, ask)
        except Exception as e:
            session.rollback()
            print(f"⚠️ narrative terms: {e}")
        if time.time() < BH._state["blocked_until"]:
            return 0
        terms = {t.belief_id: t for t in session.query(BeliefTerms).filter(BeliefTerms.belief_id.in_([b.id for b in live])).all()}
        last = {}
        for bid, kind, ts in session.query(BeliefSearch.belief_id, BeliefSearch.kind, BeliefSearch.ts) \
                .filter(BeliefSearch.belief_id.in_([b.id for b in live]), BeliefSearch.ts >= now - HISTORY_EVERY_D * 86400).all():
            last[(bid, kind)] = max(last.get((bid, kind), 0), ts)
        due = []
        for b in live:                                   # history first (once a month), then the daily action check
            t = terms.get(b.id)
            if not t:
                continue
            if json.loads(t.history or "[]") and (b.id, "history") not in last:
                due.append((b, json.loads(t.history), "history"))
            if json.loads(t.action or "[]") and now - last.get((b.id, "action"), 0) >= SEARCH_EVERY_H * 3600 - 300:
                due.append((b, json.loads(t.action), "action"))
        done = 0
        for b, tm, kind in due[:MAX_PER_RUN]:
            rec = _check(session, b, tm, kind, now)
            done += 1
            print(f"🧭 narrative {kind} #{b.id} {b.name}: {rec.status}" + (f" — {rec.error}" if rec.error else ""))
            if rec.status == "ERROR" and time.time() < BH._state["blocked_until"]:
                break
            if done < min(len(due), MAX_PER_RUN):
                time.sleep(PAUSE_S)
        return done
    finally:
        if own:
            session.close()


def for_belief(session, bid_ids):
    """Latest behaviour and history readings for a narrative (ids = the narrative and those merged into it)."""
    out = {}
    t = session.query(BeliefTerms).filter(BeliefTerms.belief_id.in_(list(bid_ids))).order_by(BeliefTerms.id).first()
    if t:
        out["terms"] = {"action": json.loads(t.action or "[]"), "history": json.loads(t.history or "[]")}
    for kind in ("action", "history"):
        r = (session.query(BeliefSearch.ts, BeliefSearch.result).filter(BeliefSearch.belief_id.in_(list(bid_ids)),
                                                                         BeliefSearch.kind == kind, BeliefSearch.status == "OK")
             .order_by(BeliefSearch.ts.desc()).first())
        if r and r[1]:
            res = json.loads(r[1])
            if kind == "action":
                from engine.behaviour import judge
                from engine.behaviour import judge as _j
                tv = [(k, v) for k, v in (res.get("terms") or {}).items() if v.get("ratio") is not None]
                # the phrase that shows people acting; else the strongest phrase people really searched before
                # (a barely-searched phrase reads as "99×" from one search, so it only leads when it passes the strict rule)
                acting = [kv for kv in tv if _j({"terms": {kv[0]: kv[1]}})]
                usual = [kv for kv in tv if not kv[1].get("rare")]
                top = max(acting or usual or tv, key=lambda kv: kv[1]["ratio"], default=None)
                out["behaviour"] = {"ts": r[0], "acted": judge(res), "terms": res.get("terms"),
                                    "top": {"phrase": top[0], **top[1]} if top else None}
            else:
                out["history"] = {"ts": r[0], **(res or {})}
    return out


# ───────────────────────────── 3. cross-excitation ─────────────────────────────
MIN_DAYS = 21
MAX_LAG = 7


def _daily(session, now, days):
    """{narrative id: [new carriers per day]} over the last `days` days (merged narratives folded in, duplicates once)."""
    from engine import beliefs as B
    from engine.network import _norm_title
    live = session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None), B.Belief.last_ts >= now - days * 86400).all()
    out = {}
    for b in live:
        ids = B._ids_into(session, b.id)
        seen, v = set(), [0] * days
        for ts, title in (session.query(B.BeliefLink.ts, B.BeliefLink.title).filter(B.BeliefLink.belief_id.in_(ids))
                          .order_by(B.BeliefLink.ts).all()):
            k = _norm_title(title or "")
            if k in seen:
                continue
            seen.add(k)
            d = int((now - ts) // 86400)
            if 0 <= d < days:
                v[days - 1 - d] += 1
        out[b.id] = (b.name, v)
    return out


def _corr(a, b):
    n = len(a)
    if n < 3:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va == 0 or vb == 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (va * vb) ** 0.5


def cross(session, now=None, days=60):
    """For every pair of narratives: the strongest lagged correlation of daily new carriers, A today → B 1–7 days later,
    against the reverse. A clear one-way lead (A→B well above B→A) is the cross-excitation Shiller describes. Read only
    once both narratives have MIN_DAYS of history and at least 5 carriers each."""
    now = now or time.time()
    daily = _daily(session, now, days)
    from engine import beliefs as B
    span = {b.id: int((now - b.first_ts) // 86400) for b in session.query(B.Belief).filter(B.Belief.id.in_(list(daily))).all()}
    ok = {i: v for i, v in daily.items() if span.get(i, 0) >= MIN_DAYS and sum(v[1]) >= 5}
    pairs = []
    ids = sorted(ok)
    for x in range(len(ids)):
        for y in range(x + 1, len(ids)):
            a, b = ids[x], ids[y]
            va, vb = ok[a][1], ok[b][1]
            best_ab = max(((lag, _corr(va[:-lag], vb[lag:])) for lag in range(1, MAX_LAG + 1)), key=lambda t: t[1] or -9)
            best_ba = max(((lag, _corr(vb[:-lag], va[lag:])) for lag in range(1, MAX_LAG + 1)), key=lambda t: t[1] or -9)
            ab, ba = best_ab[1] or 0, best_ba[1] or 0
            lead = a if ab - ba >= 0.2 and ab >= 0.3 else b if ba - ab >= 0.2 and ba >= 0.3 else None
            pairs.append({"a": ok[a][0], "b": ok[b][0], "a_to_b": round(ab, 2), "lag_a_to_b": best_ab[0],
                          "b_to_a": round(ba, 2), "lag_b_to_a": best_ba[0],
                          "leader": ok[lead][0] if lead else None})
    pairs.sort(key=lambda p: -max(p["a_to_b"], p["b_to_a"]))
    return {"narratives_ready": len(ok), "narratives_total": len(daily), "pairs": pairs[:20],
            "note": (f"Needs {MIN_DAYS}+ days of history and 5+ carriers per narrative — "
                     f"{len(ok)} of {len(daily)} narratives qualify so far." if len(ok) < 2 else
                     "A 'leader' = its rises are followed 1–7 days later by rises of the other narrative, clearly more "
                     "than the other way round. Correlation, not proof — recorded only.")}
