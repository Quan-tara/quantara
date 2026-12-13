"""
Impact per narrative — layer D (framework step 4, 6 Dec 2026): what a narrative costs the brands it reaches.

  history     the ~300 past trouble episodes since 2023 (engine/news_history: brand, day, headlines, 20-day abnormal share
              return) are read once by the AI with the same question as live stories: which belief do these headlines carry?
              Their beliefs sit in the same meaning space as the live narratives (engine/belief_space), so every live
              narrative has a history: the past episodes that carried the same belief (within the narrative line), and its
              family's episodes (prices, safety, boycott…) as a wider prior.
  live hits   the first time a narrative names a brand with a listed share (engine/reality: daily prices, Wikipedia views),
              that brand's abnormal return (beta-adjusted, vs the S&P 500) is measured after 5 and 20 trading days, and its
              attention jump (Wikipedia). Read when the days have passed — never estimated.
  damage      expected 20-day abnormal return when the narrative reaches a brand: the narrative's own cases (live + past)
              pulled towards its family, the family towards all cases (shrinkage, K_SHRINK cases' weight) — so a narrative
              with 2 cases does not get a wild number. With a range, and BY YEAR (Shiller #4: impact changes over time).
  responses   company responses and corrections/debunks among the narrative's stories (AI, crisis-response types after
              SCCT: deny, diminish, rebuild, bolster) and whether the narrative grew or faded in the 7 days after (Shiller #5).
  loops       feedback: does a share drop in the first 5 days come before more stories carrying the narrative (days 6–20)?
              Recorded; read once there are LOOP_MIN cases.
  index       the Food Reputation Index rebuilt on narratives: pressure (stories this week × growth × communities reached) ×
              damage (relative to the average case), summed over live narratives, against its own normal level. Recorded
              next to the current index; it replaces the social half automatically once it has proven itself (switch_check).
  exposure    per brand: the live narratives carrying it or aiming at it, each with pressure, damage and how much of the
              brand's audience sits in the narrative's communities (engine/communities).
"""
import json
import math
import statistics
import time
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

K_SHRINK = 5
HIST_BATCH = 20
HIST_CALLS_DAY = 15
TRADING_20 = 28              # 20 trading days ≈ 28 calendar days
TRADING_5 = 7
LOOP_MIN = 15
RESP_BATCH = 20
RESP_CALLS_RUN = 2
INDEX_EVERY_S = 3600
INDEX_HISTORY_D = 14
SWITCH_MIN_CASES = 20
DAY = 86400


class HistBelief(Base):
    """A past episode (engine/news_history) read for the belief its headlines carry."""
    __tablename__ = "impact_hist_beliefs"

    episode_id = Column(Integer, primary_key=True)
    carries    = Column(Integer, nullable=False)
    belief     = Column(String(240), nullable=True)
    family     = Column(String(16), nullable=True)
    ts         = Column(Float, nullable=False)


class ImpactHit(Base):
    """A live narrative reaching a brand with a listed share for the first time, and what followed."""
    __tablename__ = "impact_hits"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    belief_id  = Column(Integer, nullable=False, index=True)
    brand      = Column(String(40), nullable=False)
    ticker     = Column(String(12), nullable=True)
    day0       = Column(String(10), nullable=False)
    sid        = Column(String(16), nullable=True)
    ab5        = Column(Float, nullable=True)
    ab20       = Column(Float, nullable=True)
    attention  = Column(Float, nullable=True)
    done       = Column(Integer, nullable=True)        # 1 = the 20 days have passed and were read
    ts         = Column(Float, nullable=False)


class ResponseEvent(Base):
    """A story of a narrative that is a company's response or a correction / debunk, and what the narrative did after."""
    __tablename__ = "impact_responses"

    sid        = Column(String(16), primary_key=True)
    belief_id  = Column(Integer, nullable=True, index=True)
    brand      = Column(String(80), nullable=True)
    kind       = Column(String(12), nullable=False)     # company | correction | none
    strategy   = Column(String(12), nullable=True)      # deny | diminish | rebuild | bolster | attack (company responses)
    title      = Column(String(240), nullable=True)
    ts         = Column(Float, nullable=False)          # the story's time
    before7    = Column(Integer, nullable=True)         # stories carrying the narrative in the 7 days before / after
    after7     = Column(Integer, nullable=True)
    used       = Column(String(8), nullable=True)
    v          = Column(Integer, nullable=True)         # RESP_V that read it


class NarrativeIndexTick(Base):
    __tablename__ = "narrative_index_ticks"

    id     = Column(Integer, primary_key=True, autoincrement=True)
    ts     = Column(Float, nullable=False, index=True)
    total  = Column(Float, nullable=False)              # Σ pressure × damage
    value  = Column(Float, nullable=True)               # 0–100 against its own normal level (None while warming up)
    normal = Column(Float, nullable=True)
    parts  = Column(Text, nullable=True)                # JSON: the narratives and their share


class IndexForward(Base):
    """Brands each index version pointed at, written when it happened — the fair test of which version sees damage."""
    __tablename__ = "index_forward"

    id      = Column(Integer, primary_key=True, autoincrement=True)
    ts      = Column(Float, nullable=False, index=True)
    version = Column(String(4), nullable=False)         # v1 = stories (current), v2 = narratives
    brand   = Column(String(40), nullable=False)


class IndexSwitch(Base):
    __tablename__ = "index_switch"

    id     = Column(Integer, primary_key=True)
    ts     = Column(Float, nullable=False)
    reason = Column(Text, nullable=True)


# ───────────────────────────── history ─────────────────────────────
_hist_calls = {"day": None, "n": 0}


def read_history(session, now=None, ask=None):
    """Past episodes with a 20-day share return and headlines → their belief (AI, the live extraction prompt)."""
    from engine.news_history import HistEpisode
    from engine.beliefs import _PROMPT
    from engine.storydna import FAMILIES
    now = now or time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if _hist_calls["day"] != day:
        _hist_calls.update(day=day, n=0)
    done = {i for (i,) in session.query(HistBelief.episode_id).all()}
    eps = [e for e in session.query(HistEpisode).filter(HistEpisode.status == "OK", HistEpisode.ab20.isnot(None),
                                                         HistEpisode.titles.isnot(None)).order_by(HistEpisode.day.desc()).all()
           if e.id not in done and json.loads(e.titles or "[]")]
    read = 0
    while eps and _hist_calls["n"] < HIST_CALLS_DAY:
        batch, eps = eps[:HIST_BATCH], eps[HIST_BATCH:]
        heads = []
        for i, e in enumerate(batch):
            t = json.loads(e.titles or "[]")
            heads.append(f'{i + 1}. [{e.brand}] ' + " | ".join(x[:140] for x in t[:2]))
        if ask is None:
            from engine.narratives import ask_json as ask
        _hist_calls["n"] += 1
        try:
            res = ask(_PROMPT.format(heads="\n".join(heads)), max_tokens=150 + 120 * len(batch))
        except Exception:
            res = None
        items = {}
        for x in (res or {}).get("items") or []:
            try:
                items[int(x.get("id"))] = x
            except Exception:
                pass
        if not items:
            try:
                from engine.narratives import _ask_state
                why = _ask_state.get("last_error") or "no usable answer"
            except Exception:
                why = "no usable answer"
            _hist_calls["last"] = f"the AI gave no answer ({why}) — tried again next run"
            break
        _hist_calls["last"] = None
        for i, e in enumerate(batch):
            x = items.get(i + 1)
            if not isinstance(x, dict):
                continue
            corrects = str(x.get("stance") or "").lower().startswith("correct")
            bel = str(x.get("belief") or "").strip()[:240] if x.get("carries") and not corrects else ""   # a debunk carries nothing
            fam = str(x.get("family") or "").strip().lower()
            session.add(HistBelief(episode_id=e.id, carries=1 if bel else 0, belief=bel or None,
                                   family=(fam if fam in FAMILIES else "other") if bel else None, ts=now))
            read += 1
        session.commit()
    return read


def _hist_rows(session):
    """[(belief, family, ab20, day, brand)] of the past episodes read so far."""
    from engine.news_history import HistEpisode
    rows = (session.query(HistBelief.belief, HistBelief.family, HistEpisode.ab20, HistEpisode.day, HistEpisode.brand)
            .join(HistEpisode, HistEpisode.id == HistBelief.episode_id).filter(HistBelief.carries == 1).all())
    return [r for r in rows if r[2] is not None]


# ───────────────────────────── live hits ─────────────────────────────
def record_hits(session, now=None, closes=None):
    """New brand hits of live narratives (brands with a listed share), and the returns of hits whose days have passed."""
    from engine import beliefs as B, reality as R
    now = now or time.time()
    have = {(h.belief_id, h.brand) for h in session.query(ImpactHit).all()}
    for b in session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None),
                                            B.Belief.last_ts >= now - 60 * DAY).all():
        first = {}
        for sid, ts, brand, title in (session.query(B.BeliefLink.sid, B.BeliefLink.ts, B.BeliefLink.brand, B.BeliefLink.title)
                                      .filter(B.BeliefLink.belief_id.in_(B._ids_into(session, b.id))).order_by(B.BeliefLink.ts).all()):
            if sid.startswith("bs"):
                continue                                  # stories born on Bluesky: news only decides damage
            k = R.brand_key(brand) or R.brand_key(_brand_of(title))
            if k and k not in first and R.BRANDS[k][1]:
                first[k] = (ts, sid)
        for k, (ts, sid) in first.items():
            if (b.id, k) not in have:
                session.add(ImpactHit(belief_id=b.id, brand=k, ticker=R.BRANDS[k][1], sid=sid,
                                      day0=datetime.fromtimestamp(ts, timezone.utc).date().isoformat(), ts=now))
    session.flush()
    cache = closes if closes is not None else {}
    if "$bench" not in cache:
        cache["$bench"] = R._series(session, "$" + R.BENCH, "close")
    bench = cache["$bench"]
    for h in session.query(ImpactHit).filter(ImpactHit.done.is_(None)).all():
        d0 = date.fromisoformat(h.day0)
        if h.ticker not in cache:
            cache[h.ticker] = R._series(session, "$" + h.ticker, "close")
        cl = cache[h.ticker]
        if h.ab5 is None:
            h.ab5 = R.abnormal_return(cl, bench, d0, TRADING_5)
        if h.attention is None:
            views = R._series(session, h.brand, "views")
            h.attention, _ = R.attention(views, d0)
        ab20 = R.abnormal_return(cl, bench, d0, TRADING_20)
        if ab20 is not None:
            h.ab20, h.done = ab20, 1
        elif d0 < date.today() - timedelta(days=TRADING_20 + 20):
            h.done = 1                                     # no price for the window (new listing, missing days): closed empty
    session.commit()


def _brand_of(title):
    try:
        from engine.everyday import brand_in
        return brand_in([title or ""])
    except Exception:
        return None


# ───────────────────────────── damage ─────────────────────────────
def _mean_sd(xs):
    if not xs:
        return None, None
    m = sum(xs) / len(xs)
    sd = statistics.pstdev(xs) if len(xs) > 1 else None
    return m, sd


def _shrink(xs, prior, k=K_SHRINK):
    n = len(xs)
    return (sum(xs) + k * prior) / (n + k) if n or prior is not None else None


_cache = {}


def _space_items(session):
    """Past beliefs in the centred meaning space, cached per space version and number read."""
    from engine import belief_space as BS
    from engine.embed import embed
    rows = _hist_rows(session)
    key = (len(rows), BS.row(session).version)
    if _cache.get("key") != key:
        vec = embed(session, list({r[0] for r in rows}))
        m = BS.mu(session)
        _cache.update(key=key, items=[(BS.centre(vec[r[0]], m), r) for r in rows if r[0] in vec])
    return _cache["items"]


def damage(session, b, now=None):
    """What reaching a brand has cost, for this narrative: its own cases (live + past episodes of the same belief), pulled
    towards its family and the family towards all cases. ab20 in % (negative = the share fell behind the market)."""
    from engine import belief_space as BS
    from engine.embed import _unpack
    now = now or time.time()
    items = _space_items(session)
    j, _, _ = BS.line(session)
    every = [r[2] for _, r in items]
    g_mean, _ = _mean_sd(every)
    fam = [r[2] for _, r in items if r[1] == b.family]
    f_est = _shrink(fam, g_mean if g_mean is not None else 0.0)
    analog = []
    if b.centroid:
        c = _unpack(b.centroid)
        analog = [(BS.sim(v, c), r) for v, r in items if BS.sim(v, c) >= j]
    live = _first_per_brand(session.query(ImpactHit).filter(ImpactHit.belief_id.in_(_ids(session, b.id)), ImpactHit.done == 1,
                                                           ImpactHit.ab20.isnot(None)).all())
    own = [r[2] for _, r in analog] + [h.ab20 for h in live]
    est = _shrink(own, f_est if f_est is not None else 0.0)
    m, sd = _mean_sd(own)
    by_year = {}
    for _, r in analog:
        by_year.setdefault(r[3][:4], []).append(r[2])
    for h in live:
        by_year.setdefault(h.day0[:4], []).append(h.ab20)
    fam_year = {}
    for _, r in items:
        if r[1] == b.family:
            fam_year.setdefault(r[3][:4], []).append(r[2])
    return {"estimate_20d": None if est is None else round(est, 2),
            "own_cases": len(own), "own_mean": None if m is None else round(m, 2), "cases_ab20": own,
            "range": None if sd is None or len(own) < 3 else [round(m - 1.96 * sd / math.sqrt(len(own)), 2),
                                                               round(m + 1.96 * sd / math.sqrt(len(own)), 2)],
            "family": b.family, "family_cases": len(fam), "family_estimate": None if f_est is None else round(f_est, 2),
            "all_cases": len(every), "all_mean": None if g_mean is None else round(g_mean, 2),
            "by_year": {y: {"cases": len(v), "mean": round(sum(v) / len(v), 2)} for y, v in sorted(by_year.items())},
            "family_by_year": {y: {"cases": len(v), "mean": round(sum(v) / len(v), 2)} for y, v in sorted(fam_year.items())},
            "past_examples": [{"brand": r[4], "day": r[3], "ab20": r[2], "belief": r[0][:140]}
                              for _, r in sorted(analog, key=lambda x: -x[0])[:5]],
            "live_hits": [{"brand": h.brand, "day": h.day0, "ab5": h.ab5, "ab20": h.ab20, "attention": h.attention}
                          for h in sorted(_first_per_brand(session.query(ImpactHit).filter(ImpactHit.belief_id.in_(_ids(session, b.id))).all()),
                                          key=lambda h: h.day0, reverse=True)[:12]]}


def _first_per_brand(hits):
    """6 Dec 2026: two narratives that were later joined could each have recorded the same brand ("starbucks" twice):
    a brand counts once per narrative — its first hit."""
    first = {}
    for h in sorted(hits, key=lambda h: (h.day0, h.id or 0)):
        first.setdefault(h.brand, h)
    return list(first.values())


def _ids(session, bid):
    from engine.beliefs import _ids_into
    return list(_ids_into(session, bid))


# ───────────────────────────── responses (Shiller #5, SCCT) ─────────────────────────────
RESP_V = 2   # 13 Dec 2026: only the company the news is about counts — a senator's letter, a regulator or an industry
             # group was read as a "company response" (Warren → RFK Jr., the hemp industry on a ban)
_RESP = """For each news headline, is it:
- "company": the company the news is about — a food or drink company, its CEO or official spokesperson — itself
  responding to criticism or trouble about IT (apology, denial, explanation, fix, compensation, counter-attack).
  NOT a company: politicians, senators, regulators and agencies (FDA, USDA, FTC), courts, unions, industry groups or
  associations, analysts, other companies commenting, customers or influencers. A company announcing news that is not an
  answer to criticism is "none".
- "correction": a correction, debunk or fact-check of a claim,
- "none": neither.
For "company" also the response type: deny (no problem / not us), diminish (minor, not our fault), rebuild (apology, fix,
compensation), bolster (reminds of its good record), attack (attacks the accuser).
{items}
Answer JSON only: {{"r": {{"1": {{"kind": "none"}}, "2": {{"kind": "company", "strategy": "rebuild"}}}}}}"""


def _tkey(t):
    return " ".join("".join(ch for ch in (t or "").lower() if ch.isalnum() or ch == " ").split())


def _dedupe_responses(session):
    """6 Dec 2026: one headline saved under several story ids was read as several responses ("Pizza restaurant ditches
    tipping" seven times), which also counted seven times in the loss model. Same headline = one response: the first kept."""
    first, gone = {}, 0
    for e in session.query(ResponseEvent).order_by(ResponseEvent.ts, ResponseEvent.sid).all():
        k = _tkey(e.title)
        if not k:
            continue
        if k in first:
            session.delete(e)
            gone += 1
        else:
            first[k] = e.sid
    if gone:
        session.commit()
    return gone


def _reread_responses(session, ask=None):
    """Responses and corrections read with an older prompt are read again with the current one, a batch per run."""
    rows = (session.query(ResponseEvent).filter(ResponseEvent.kind != "none",
                                                (ResponseEvent.v.is_(None)) | (ResponseEvent.v != RESP_V))
            .limit(RESP_BATCH).all())
    if not rows:
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    try:
        res = ask(_RESP.format(items="\n".join(f"{i + 1}. {(r.title or '')[:200]}" for i, r in enumerate(rows))),
                  max_tokens=40 + 25 * len(rows))
    except Exception:
        res = None
    got = (res or {}).get("r") if isinstance(res, dict) else None
    if not isinstance(got, dict):
        return 0
    for i, r in enumerate(rows):
        x = got.get(str(i + 1))
        if not isinstance(x, dict):
            continue
        r.kind = x.get("kind") if x.get("kind") in ("company", "correction", "none") else "none"
        r.strategy = (x.get("strategy") if r.kind == "company" and
                      x.get("strategy") in ("deny", "diminish", "rebuild", "bolster", "attack") else None)
        r.v = RESP_V
    session.commit()
    return len(rows)


def read_responses(session, now=None, ask=None):
    from engine import beliefs as B
    now = now or time.time()
    _dedupe_responses(session)
    _reread_responses(session, ask)
    seen = {s for (s,) in session.query(ResponseEvent.sid).all()}
    seen_t = {_tkey(t) for (t,) in session.query(ResponseEvent.title).all()}
    links, batch_t = [], set()
    for l in (session.query(B.BeliefLink).filter(B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= now - 30 * DAY)
              .order_by(B.BeliefLink.ts.desc()).limit(400).all()):
        k = _tkey(l.title)
        if l.sid in seen or k in seen_t or k in batch_t:
            continue                                    # the same headline under another id: read once
        batch_t.add(k)
        links.append(l)
    done = 0
    for k in range(RESP_CALLS_RUN):
        batch = links[k * RESP_BATCH:(k + 1) * RESP_BATCH]
        if not batch:
            break
        if ask is None:
            from engine.narratives import ask_json as ask
        try:
            res = ask(_RESP.format(items="\n".join(f"{i + 1}. {l.title[:200]}" for i, l in enumerate(batch))),
                      max_tokens=40 + 25 * len(batch))
        except Exception:
            res = None
        r = (res or {}).get("r") if isinstance(res, dict) else None
        if not isinstance(r, dict):
            break
        for i, l in enumerate(batch):
            x = r.get(str(i + 1))
            if not isinstance(x, dict):
                continue
            kind = x.get("kind") if x.get("kind") in ("company", "correction", "none") else "none"
            st = x.get("strategy") if kind == "company" and x.get("strategy") in ("deny", "diminish", "rebuild", "bolster", "attack") else None
            rb = B._resolve(session, l.belief_id)
            session.add(ResponseEvent(sid=l.sid, belief_id=rb.id if rb else l.belief_id, brand=l.brand, kind=kind,
                                      strategy=st, title=(l.title or "")[:240], ts=l.ts, v=RESP_V))
            done += 1
        session.commit()
    # did the narrative grow or fade in the 7 days after? (read once the 7 days have passed)
    for e in session.query(ResponseEvent).filter(ResponseEvent.kind != "none", ResponseEvent.after7.is_(None),
                                                 ResponseEvent.ts <= now - 7 * DAY).all():
        ids = _ids(session, e.belief_id) if e.belief_id else []
        ts = [t for (t,) in session.query(B.BeliefLink.ts).filter(B.BeliefLink.belief_id.in_(ids)).all()] if ids else []
        e.before7 = sum(1 for t in ts if e.ts - 7 * DAY <= t < e.ts)
        e.after7 = sum(1 for t in ts if e.ts < t <= e.ts + 7 * DAY)
    session.commit()
    return done


def responses_for(session, bid):
    rows = (session.query(ResponseEvent).filter(ResponseEvent.belief_id.in_(_ids(session, bid)), ResponseEvent.kind != "none")
            .order_by(ResponseEvent.ts.desc()).limit(10).all())
    return [{"sid": r.sid, "title": r.title, "brand": r.brand, "kind": r.kind, "strategy": r.strategy, "ts": r.ts,
             "before7": r.before7, "after7": r.after7,
             "after": None if r.after7 is None else ("grew" if r.after7 > (r.before7 or 0) else "faded" if r.after7 < (r.before7 or 0) else "held")}
            for r in rows]


def responses_report(session):
    """Shiller #5: do narratives survive responses and corrections? By kind and strategy."""
    out = {}
    for r in session.query(ResponseEvent).filter(ResponseEvent.kind != "none", ResponseEvent.after7.isnot(None)).all():
        k = r.kind + (f":{r.strategy}" if r.strategy else "")
        o = out.setdefault(k, {"cases": 0, "grew": 0, "faded": 0, "held": 0})
        o["cases"] += 1
        o["grew" if r.after7 > (r.before7 or 0) else "faded" if r.after7 < (r.before7 or 0) else "held"] += 1
    return out


def responses_check(session, now, ask):
    """Automatic check: the second model classifies a sample again; agreement on kind (and type for company responses)."""
    import random
    rows = session.query(ResponseEvent).filter(ResponseEvent.used.is_(None), ResponseEvent.ts >= now - 14 * DAY).all()
    random.shuffle(rows)
    rows = sorted(rows, key=lambda r: r.kind == "none")[:15]           # responses first: they are the rare class
    if not rows:
        return 0, 0, []
    res = ask(_RESP.format(items="\n".join(f"{i + 1}. {r.title[:200]}" for i, r in enumerate(rows))), max_tokens=500)
    got = (res or {}).get("r") if isinstance(res, dict) else None
    if not isinstance(got, dict):
        return 0, 0, []
    n = agree = 0
    bad = []
    for i, r in enumerate(rows):
        x = got.get(str(i + 1))
        if not isinstance(x, dict):
            continue
        n += 1
        ok = x.get("kind") == r.kind and (r.kind != "company" or x.get("strategy") == r.strategy)
        agree += ok
        r.used = "audit"
        if not ok:
            bad.append({"headline": r.title[:120], "first": [r.kind, r.strategy], "second": [x.get("kind"), x.get("strategy")]})
    session.commit()
    return n, agree, bad


# ───────────────────────────── feedback loops ─────────────────────────────
def loops(session):
    """Does a share drop in the first 5 trading days come before more stories carrying the narrative afterwards?
    Correlation of ab5 with (stories days 6–20 − stories days 0–5), over hits whose days have passed."""
    from engine import beliefs as B
    xs, ys = [], []
    for h in session.query(ImpactHit).filter(ImpactHit.done == 1, ImpactHit.ab5.isnot(None)).all():
        d0 = datetime.fromisoformat(h.day0).replace(tzinfo=timezone.utc).timestamp()
        ts = [t for (t,) in session.query(B.BeliefLink.ts).filter(B.BeliefLink.belief_id.in_(_ids(session, h.belief_id))).all()]
        early = sum(1 for t in ts if d0 <= t < d0 + TRADING_5 * DAY)
        late = sum(1 for t in ts if d0 + TRADING_5 * DAY <= t < d0 + TRADING_20 * DAY)
        xs.append(h.ab5)
        ys.append(late - early)
    if len(xs) < LOOP_MIN:
        return {"cases": len(xs), "needed": LOOP_MIN, "correlation": None,
                "note": "recorded; read once there are enough brand hits with 20 days behind them"}
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    vx, vy = sum((x - mx) ** 2 for x in xs), sum((y - my) ** 2 for y in ys)
    c = None if not vx or not vy else round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(vx * vy), 2)
    return {"cases": len(xs), "correlation": c,
            "note": "negative = a share drop comes before more coverage of the narrative (a feedback loop)"}


# ───────────────────────────── pressure, the narrative index, exposure ─────────────────────────────
def pressure(session, b, now=None):
    """Stories carrying it this week × how fast it grows × how many communities it has reached."""
    from engine.beliefs import _summary
    now = now or time.time()
    x = _summary(session, b, now)
    week = sum((x.get("per_day_14d") or [0] * 14)[-7:])
    growth = (x.get("epidemic") or {}).get("growth_per_day") or 0.0
    trend = max(0.5, min(2.0, 1 + 3 * growth))
    reached = 0
    try:
        from engine.communities import for_belief
        w = for_belief(session, _ids(session, b.id), now=now)
        reached = (w or {}).get("reached") or 0
    except Exception:
        pass
    reach = 1 + 0.25 * min(4, reached)
    return {"stories_7d": week, "trend": round(trend, 2), "communities": reached, "reach": reach,
            "pressure": round(week * trend * reach, 3), "brands": x["brands"], "exposed": x.get("exposed") or []}


def _damage_weight(est, all_mean):
    """How much worse than the average case: expected loss ÷ average loss (losses only; at least 0.2)."""
    loss = max(0.2, -(est if est is not None else 0.0))
    base = max(0.2, -(all_mean if all_mean is not None else 0.0))
    return round(loss / base, 3)


def index_tick(session, now=None, force=False):
    """The narrative index: Σ pressure × damage weight over live narratives, against its own normal level."""
    from engine import beliefs as B
    now = now or time.time()
    last = session.query(NarrativeIndexTick.ts).order_by(NarrativeIndexTick.ts.desc()).first()
    if not force and last and now - last[0] < INDEX_EVERY_S - 60:
        return None
    parts = []
    for b in session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None),
                                            B.Belief.last_ts >= now - 14 * DAY).all():
        p = pressure(session, b, now)
        if p["pressure"] <= 0:
            continue
        d = damage(session, b, now)
        w = _damage_weight(d["estimate_20d"], d["all_mean"])
        parts.append({"id": b.id, "name": b.name, "pressure": p["pressure"], "damage_20d": d["estimate_20d"], "weight": w,
                      "contribution": round(p["pressure"] * w, 3), "brands": p["brands"][:6], "exposed": p["exposed"][:4],
                      "cases": d["own_cases"]})
    total = round(sum(x["contribution"] for x in parts), 3)
    hist = [t for (t,) in session.query(NarrativeIndexTick.total).filter(NarrativeIndexTick.ts >= now - INDEX_HISTORY_D * DAY).all()]
    normal = statistics.median(hist) if len(hist) >= 24 else None
    value = None if normal is None else _scale(total, normal)
    parts.sort(key=lambda x: -x["contribution"])
    session.add(NarrativeIndexTick(ts=now, total=total, value=value, normal=normal, parts=json.dumps(parts[:12])))
    # the forward test: which brands each version points at, written now
    if not session.query(IndexForward.id).filter(IndexForward.ts >= now - DAY + 600).first():
        _forward(session, now, parts)
    session.commit()
    return {"total": total, "value": value, "narratives": len(parts)}


def _scale(total, normal, floor=0.5):
    """0–100 against its own normal level, on the same curve as the safety index (engine/narrative_index._rel):
    normal → 20, 1.5× → 43, 2× → 60, 3× → 83, 4×+ → 100."""
    r = max(0.0, total) / max(normal, floor)
    return round(100 * (0.2 * r if r <= 1 else min(1.0, 0.2 + 0.4 * math.log2(r))), 1)


def _forward(session, now, parts):
    from engine import reality as R
    from db.models import ReputationTick
    v2 = []
    for x in parts[:3]:
        for br in x["brands"][:3] + x["exposed"][:2]:
            k = R.brand_key(br)
            if k and R.BRANDS[k][1] and k not in v2:
                v2.append(k)
    t = session.query(ReputationTick).order_by(ReputationTick.ts.desc()).first()
    v1 = []
    for s in json.loads(t.top or "[]") if t else []:
        if not (s.get("weighted") or 0) > 0:
            continue                                       # the story index gave it no weight: not pointed at
        k = R.brand_key(s.get("company")) or R.brand_key(_brand_of(s.get("title")))
        if k and R.BRANDS[k][1] and k not in v1:
            v1.append(k)
    for k in v2:
        session.add(IndexForward(ts=now, version="v2", brand=k))
    for k in v1[:6]:
        session.add(IndexForward(ts=now, version="v1", brand=k))


def forward_report(session):
    """20-day abnormal return of the brands each version pointed at (when the days have passed)."""
    from engine import reality as R
    bench = R._series(session, "$" + R.BENCH, "close")
    out, cache = {}, {}
    for f in session.query(IndexForward).all():
        t = R.BRANDS.get(f.brand, (None, None))[1]
        if not t:
            continue
        if t not in cache:
            cache[t] = R._series(session, "$" + t, "close")
        ab = R.abnormal_return(cache[t], bench, datetime.fromtimestamp(f.ts, timezone.utc).date(), TRADING_20)
        o = out.setdefault(f.version, {"pointed": 0, "priced": [], "mean_20d": None})
        o["pointed"] += 1
        if ab is not None:
            o["priced"].append(ab)
    for o in out.values():
        o["cases"] = len(o["priced"])
        o["mean_20d"] = round(sum(o["priced"]) / len(o["priced"]), 2) if o["priced"] else None
        del o["priced"]
    return out


def switch_check(session, now=None):
    """The narrative index replaces the social half once (a) it has INDEX_HISTORY_D days of its own history and (b) the brands
    it pointed at fell behind the market (on average) and at least as much as those the story index pointed at, with
    SWITCH_MIN_CASES priced cases on each side. Written once; never by hand."""
    now = now or time.time()
    if session.get(IndexSwitch, 1):
        return True
    first = session.query(NarrativeIndexTick.ts).order_by(NarrativeIndexTick.ts).first()
    if not first or now - first[0] < INDEX_HISTORY_D * DAY:
        return False
    fr = forward_report(session)
    v1, v2 = fr.get("v1") or {}, fr.get("v2") or {}
    if (v1.get("cases") or 0) < SWITCH_MIN_CASES or (v2.get("cases") or 0) < SWITCH_MIN_CASES:
        return False
    if v2["mean_20d"] < 0 and v2["mean_20d"] <= v1["mean_20d"]:
        session.add(IndexSwitch(id=1, ts=now, reason=json.dumps({"v1": v1, "v2": v2})))
        session.commit()
        print(f"🔁 Food Reputation Index: the social half now comes from narratives (v2 {v2['mean_20d']}% vs v1 {v1['mean_20d']}%)")
        return True
    return False


def social_half(session):
    """The narrative index value once switched (the Food Reputation Index's social half), else None."""
    if not session.get(IndexSwitch, 1):
        return None
    t = session.query(NarrativeIndexTick).order_by(NarrativeIndexTick.ts.desc()).first()
    return t.value if t else None


def exposure(session, brand, now=None):
    """A brand's exposure: live narratives carrying it or aiming at it, with pressure, damage and audience overlap."""
    from engine import beliefs as B
    now = now or time.time()
    key = B.bkey(brand)
    out = []
    for b in session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None),
                                            B.Belief.last_ts >= now - 30 * DAY).all():
        p = pressure(session, b, now)
        carriers = [B.bkey(x) for x in p["brands"]]
        exposed = [B.bkey(x) for x in p["exposed"]]
        if key not in carriers and key not in exposed:
            continue
        d = damage(session, b, now)
        overlap = None
        try:
            from engine import communities as C
            w = C.for_belief(session, _ids(session, b.id), now=now)
            if w and w.get("communities"):
                ex = C.exposure(session, {r["id"]: r["share"] for r in w["communities"]}, [brand], now=now)
                overlap = ex[0]["overlap"] if ex else None
        except Exception:
            pass
        out.append({"id": b.id, "name": b.name, "claim": b.claim, "how": "carries it" if key in carriers else "exposed, not hit yet",
                    "pressure": p["pressure"], "stories_7d": p["stories_7d"], "damage_20d": d["estimate_20d"],
                    "cases": d["own_cases"], "audience_overlap": overlap,
                    "score": round(p["pressure"] * _damage_weight(d["estimate_20d"], d["all_mean"]) * (1 if key in carriers else 0.5), 3)})
    try:                       # 12 Dec 2026: Shiller #3 — narratives travelling with the ones that carry it (engine/constellations)
        from engine import constellations as K
        have = {x["id"] for x in out}
        for nid, via, gname in K.around_brand(session, key, now):
            b = B._resolve(session, nid)
            if not b or b.id in have:
                continue
            have.add(b.id)
            p = pressure(session, b, now)
            d = damage(session, b, now)
            vb = B._resolve(session, via)
            out.append({"id": b.id, "name": b.name, "claim": b.claim,
                        "how": f"travels with “{vb.name if vb else ''}” ({gname})", "pressure": p["pressure"],
                        "stories_7d": p["stories_7d"], "damage_20d": d["estimate_20d"], "cases": d["own_cases"],
                        "audience_overlap": None,
                        "score": round(p["pressure"] * _damage_weight(d["estimate_20d"], d["all_mean"]) * 0.25, 3)})
    except Exception as e:
        session.rollback()
        print(f"⚠️ exposure via constellations: {e}")
    out.sort(key=lambda x: -x["score"])
    return {"brand": brand, "narratives": out, "total": round(sum(x["score"] for x in out), 3)}


# ───────────────────────────── for the pages ─────────────────────────────
def for_belief(session, bid, now=None):
    from engine.beliefs import _resolve
    b = _resolve(session, int(bid))
    if not b:
        return None
    now = now or time.time()
    p = pressure(session, b, now)
    d = damage(session, b, now)
    return {"pressure": p, "damage": d, "weight": _damage_weight(d["estimate_20d"], d["all_mean"]),
            "responses": responses_for(session, b.id)}


def run(session=None, now=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        out = {}
        for name, fn in (("history", lambda: read_history(session, now)), ("hits", lambda: record_hits(session, now)),
                         ("responses", lambda: read_responses(session, now)), ("index", lambda: index_tick(session, now)),
                         ("switch", lambda: switch_check(session, now))):
            try:
                out[name] = fn()
            except Exception as e:
                session.rollback()
                out[name] = f"error: {e}"[:160]
                print(f"⚠️ impact {name}: {e}")
        return out
    finally:
        if own:
            session.close()


def status(session):
    from engine.news_history import HistEpisode
    total = session.query(HistEpisode).filter(HistEpisode.status == "OK", HistEpisode.ab20.isnot(None),
                                              HistEpisode.titles.isnot(None)).count()
    t = session.query(NarrativeIndexTick).order_by(NarrativeIndexTick.ts.desc()).first()
    sw = session.get(IndexSwitch, 1)
    return {"history_read": session.query(HistBelief).count(), "history_total": total,
            "history_last_problem": _hist_calls.get("last"),
            "history_with_belief": session.query(HistBelief).filter(HistBelief.carries == 1).count(),
            "live_hits": session.query(ImpactHit).count(), "live_hits_done": session.query(ImpactHit).filter(ImpactHit.done == 1).count(),
            "responses": responses_report(session), "loops": loops(session),
            "narrative_index": {"ts": t.ts, "value": t.value, "total": t.total, "normal": t.normal} if t else None,
            "forward_test": forward_report(session),
            "switched": {"ts": sw.ts, "reason": json.loads(sw.reason or "{}")} if sw else
                        f"not yet — needs {INDEX_HISTORY_D} days of its own history and {SWITCH_MIN_CASES} priced cases on each side"}
