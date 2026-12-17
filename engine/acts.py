"""
From gossip to behaviour (17 Dec 2026): do people ACT on a narrative — and does it cost more when they do?

The question a future narrative bet would ask: "Will people act on it within 7 days?" — YES when the news reports a NEW act
that carries the narrative, at any company of the sector:
  boycott    customers organise: a boycott called, a petition or campaign, a protest at stores
  lawsuit    a lawsuit or class action filed
  officials  officials step in: an investigation, a lawmaker's letter, a fine (a routine recall notice is not)
  forced     a company is forced to change: cuts prices, launches a value deal, pulls a product, closes stores — tied by
             the news to the backlash (a recall is the trouble itself, not an act)

Before any bet depends on it, two checks (recorded only, nothing is settled on them):

  1. the backtest — past episodes (engine/news_history, since 2023): their first headlines read once by the AI for an act;
     does an episode where people acted cost more than one that stayed talk? (20-day share move against the market, among
     episodes that started the same size; and comparable sales in quarters with an act vs quarters with talk only)
  2. the dry run — every live narrative with MIN_STORIES stories in 14 days gets a shadow 7-day window. The stories that
     carry it are read for acts as they come in; GRACE after the close a targeted news search (its brands + kinds of act,
     dated inside the window) looks for acts our intake missed; every candidate act must be confirmed by the second model
     (engine/audit) — a new act, dated inside the window, carrying this narrative. What it records: how often a narrative
     gets an act (is the question open enough to bet on), how often the two models agree, how many acts only the search
     found, how late the reports come (is GRACE enough).
"""
import json
import statistics
import time
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

KINDS = ("boycott", "lawsuit", "officials", "forced")
WINDOW_D = 7
GRACE_D = 2
MIN_STORIES = 4
MAX_OPEN = 40
HIST_BATCH = 20
HIST_CALLS_DAY = 8
READ_BATCH = 12
READ_CALLS_RUN = 2
SEARCH_RESULTS = 15
MIN_GROUP = 8
MIN_WINDOWS = 20
V = 1
DAY = 86400

KIND_WORDS = {"boycott": "customers organise (a boycott called, a petition or campaign, a protest at stores)",
              "lawsuit": "a lawsuit or class action filed",
              "officials": "officials step in (an investigation, a lawmaker's letter, a fine — not a routine recall notice)",
              "forced": "a company forced to change (cuts prices, a value deal, pulls a product, closes stores) because of the backlash"}
_KINDS_TXT = "\n".join(f"  {k}: {v}" for k, v in KIND_WORDS.items())


class HistAct(Base):
    """A past episode's first headlines read for an act."""
    __tablename__ = "acts_hist"

    episode_id = Column(Integer, primary_key=True)
    kinds      = Column(String(60), nullable=False)        # comma-separated KINDS, or "none"
    ts         = Column(Float, nullable=False)
    v          = Column(Integer, nullable=True)


class ActWindow(Base):
    """A shadow 7-day window on a live narrative (the dry run)."""
    __tablename__ = "acts_windows"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    belief_id  = Column(Integer, nullable=False, index=True)
    opened_at  = Column(Float, nullable=False)
    closes_at  = Column(Float, nullable=False, index=True)
    status     = Column(String(8), nullable=False, default="OPEN")     # OPEN | DONE
    outcome    = Column(String(3), nullable=True)                      # YES | NO
    read_sids  = Column(Text, nullable=True)                           # JSON: its stories already read
    candidates = Column(Text, nullable=True)                           # JSON: [{kind, title, url, sid, act_day, by, ts, second}]
    searched   = Column(Integer, nullable=True)                        # results the targeted search returned
    note       = Column(String(200), nullable=True)
    done_at    = Column(Float, nullable=True)


def tables(session):
    for t in (HistAct.__table__, ActWindow.__table__):
        t.create(bind=session.get_bind(), checkfirst=True)


def _day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()


def _kinds(x):
    ks = x if isinstance(x, list) else [x] if isinstance(x, str) else []
    return sorted({k for k in ks if k in KINDS})


# ───────────────────────────── 1. the backtest on past episodes ─────────────────────────────
_HIST = """Each line is the first headlines of a past news episode about a US food or drink company. Did people ACT in it —
one of these — or did it stay talk / a report of trouble?
""" + _KINDS_TXT + """
A recall, an outbreak report, a price rise, bad reviews or anger online alone are NOT acts.
{items}
Answer JSON only: {{"r": {{"1": ["lawsuit"], "2": [], …}}}} — the kinds of act in each episode, [] if none."""

_hist_day = {"d": None, "n": 0}


def read_history(session, now=None, ask=None):
    from engine.news_history import HistEpisode
    now = now or time.time()
    tables(session)
    d = _day(now)
    if _hist_day["d"] != d:
        _hist_day.update(d=d, n=0)
    done = {h.episode_id for h in session.query(HistAct).all() if h.v == V}
    eps = [e for e in session.query(HistEpisode).filter(HistEpisode.status == "OK", HistEpisode.titles.isnot(None)).all()
           if e.id not in done and json.loads(e.titles or "[]")]
    read = 0
    while eps and _hist_day["n"] < HIST_CALLS_DAY:
        batch, eps = eps[:HIST_BATCH], eps[HIST_BATCH:]
        lines = [f"{i + 1}. " + " | ".join(t[:120] for t in json.loads(e.titles)[:4]) for i, e in enumerate(batch)]
        if ask is None:
            from engine.narratives import ask_json as ask
        _hist_day["n"] += 1
        try:
            res = ask(_HIST.format(items="\n".join(lines)), max_tokens=40 + 14 * len(batch))
        except Exception:
            res = None
        r = (res or {}).get("r") if isinstance(res, dict) else None
        if not isinstance(r, dict):
            break
        for i, e in enumerate(batch):
            x = r.get(str(i + 1))
            if x is None:
                continue
            ks = _kinds(x)
            session.merge(HistAct(episode_id=e.id, kinds=",".join(ks) or "none", ts=now, v=V))
            read += 1
        session.commit()
    return read


def _hist_rows(session):
    """[(episode, kinds)] for read past episodes."""
    from engine.news_history import HistEpisode
    acts = {h.episode_id: h.kinds for h in session.query(HistAct).filter(HistAct.v == V).all()}
    if not acts:
        return []
    eps = session.query(HistEpisode).filter(HistEpisode.id.in_(list(acts))).all()
    return [(e, [] if acts[e.id] == "none" else acts[e.id].split(",")) for e in eps]


def test_backtest(session, now=None):
    """Acts vs talk in past episodes: the 20-day share move (like with like by starting size) and comparable sales."""
    from engine.predict_test import stratified
    from engine.meaning_tests import _perm_diff
    tables(session)
    rows = _hist_rows(session)
    priced = [(e, ks) for e, ks in rows if e.ab20 is not None]
    act = [float(e.ab20) for e, ks in priced if ks]
    talk = [float(e.ab20) for e, ks in priced if not ks]
    out = {"what": "past episodes since 2023: did people act early on (boycott, lawsuit, officials, a company forced to "
                   "change — read from the first headlines) — and did those episodes cost more than the ones that stayed talk?",
           "episodes_read": len(rows), "with_an_act": sum(1 for _, ks in rows if ks),
           "act_rate": round(sum(1 for _, ks in rows if ks) / len(rows), 3) if rows else None,
           "by_kind": {k: {"episodes": len(v), "mean_20d": round(statistics.mean(v), 2)} for k, v in
                       ((k, [float(e.ab20) for e, ks in priced if k in ks]) for k in KINDS) if v},
           "share_20d": {"act": {"cases": len(act), "mean": round(statistics.mean(act), 2) if act else None},
                         "talk": {"cases": len(talk), "mean": round(statistics.mean(talk), 2) if talk else None}}}
    parts, sup = [], False
    if len(act) >= MIN_GROUP and len(talk) >= MIN_GROUP:
        diff, p = _perm_diff(talk, act)                          # talk − act > 0: acts did worse
        x = [1 if ks else 0 for e, ks in priced]
        y = [-float(e.ab20) for e, ks in priced]                 # share fall
        r, ps, _ = stratified(x, y, [[e.start or 0 for e, ks in priced]])
        out["share_20d"] |= {"act_minus_talk_points": round(-diff, 2), "p": p, "fall_beyond_size": r, "p_beyond_size": ps}
        if diff > 0 and p < 0.05:
            sup = True
            parts.append(f"shares did {diff:.1f} points worse over 20 days when people acted (p {p}; among episodes of the "
                         f"same size {r:+.2f}, p {ps})")
        else:
            parts.append(f"share: no clear difference (act vs talk {-diff:+.1f} points, p {p})")
    else:
        parts.append(f"share: collecting — {len(act)} act and {len(talk)} talk episodes priced, {MIN_GROUP} each needed")
    try:
        out["comparable_sales"] = _sales(session, rows)
        cs = out["comparable_sales"]
        if cs.get("gap_points") is not None and cs["quarters_with_act"] >= MIN_GROUP and cs["quarters_talk_only"] >= MIN_GROUP:
            if cs["gap_points"] < 0 and cs["p"] < 0.05:
                sup = True
                parts.append(f"comparable sales {abs(cs['gap_points']):.1f} points weaker in quarters with an act than with "
                             f"talk only (p {cs['p']})")
            else:
                parts.append(f"sales: no clear difference ({cs['gap_points']:+.1f} points, p {cs['p']})")
        else:
            parts.append(f"sales: collecting — {cs.get('quarters_with_act', 0)} quarters with an act, "
                         f"{cs.get('quarters_talk_only', 0)} with talk only, {MIN_GROUP} each needed")
    except Exception as e:
        session.rollback()
        out["comparable_sales"] = {"error": str(e)[:160]}
    out["verdict"] = ("supported: " if sup else "not shown: " if len(act) >= MIN_GROUP else "") + "; ".join(parts)
    return out


def _sales(session, rows):
    """Comparable sales (brand's own average and the quarter taken out) in quarters with an act vs quarters with trouble
    that stayed talk."""
    import random
    from engine.sales_test import SalesComp, _adjust
    adj = _adjust([(c.brand, c.quarter_end, c.comp) for c in session.query(SalesComp).all()])
    eps = {}
    for e, ks in rows:
        eps.setdefault(e.brand, []).append((e.day, bool(ks)))
    yes, no = [], []
    for (brand, q), v in adj.items():
        end = date.fromisoformat(q)
        inq = [a for d, a in eps.get(brand, []) if (end - timedelta(days=91)).isoformat() < d <= end.isoformat()]
        if not inq:
            continue
        (yes if any(inq) else no).append(v)
    out = {"quarters_with_act": len(yes), "quarters_talk_only": len(no), "gap_points": None, "p": None}
    if len(yes) < 3 or len(no) < 3:
        return out
    gap = statistics.mean(yes) - statistics.mean(no)
    vals, k, rnd, worse = yes + no, len(yes), random.Random(7), 0
    for _ in range(2000):
        rnd.shuffle(vals)
        if statistics.mean(vals[:k]) - statistics.mean(vals[k:]) <= gap:
            worse += 1
    return out | {"gap_points": round(gap, 2), "p": round((worse + 1) / 2001, 4)}


# ───────────────────────────── 2. the dry run on live narratives ─────────────────────────────
_READ = """A narrative is a belief people pass on about US food & drink companies: "{claim}"
Its window runs {start} to {end}. For each headline below: does it report people ACTING on this belief — one of these —
and when did the act happen?
""" + _KINDS_TXT + """
Only a NEW act inside the window counts (not one that happened earlier and is reported again), and only if it carries
this belief. A recall, an outbreak report, a price rise, bad reviews or anger online alone are NOT acts.
{items}
Answer JSON only: {{"r": {{"1": {{"act": "lawsuit" | null, "day": "YYYY-MM-DD" | null}}, …}}}}"""

_SECOND = """A narrative is a belief people pass on about US food & drink companies: "{claim}"
Headline: "{title}"
Someone read this as an act — {kind}: {kind_words} — that happened on {day}, inside the window {start} to {end}.
1. Is it really that kind of act (not a recall, a report of trouble or anger alone)? 2. Is it new — it happened inside the
window, not earlier and only reported again? 3. Does it carry this belief?
Answer JSON only: {{"act": true|false, "new": true|false, "carries": true|false}}"""

_state = {"last": None, "reads": 0, "searches": 0, "second": 0}


def _live(session, now):
    from engine.beliefs import Belief, BeliefLink, _ids_into
    out = []
    for b in session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None),
                                          Belief.last_ts >= now - 14 * DAY).all():
        n = session.query(BeliefLink).filter(BeliefLink.belief_id.in_(_ids_into(session, b.id)),
                                             BeliefLink.ts >= now - 14 * DAY).count()
        if n >= MIN_STORIES:
            out.append(b)
    return out


def open_windows(session, now):
    tables(session)
    have = {w.belief_id for w in session.query(ActWindow).filter(ActWindow.status == "OPEN").all()}
    n_open, opened = len(have), 0
    for b in _live(session, now):
        if b.id in have or n_open >= MAX_OPEN:
            continue
        session.add(ActWindow(belief_id=b.id, opened_at=now, closes_at=now + WINDOW_D * DAY, status="OPEN",
                              read_sids="[]", candidates="[]"))
        n_open += 1
        opened += 1
    session.commit()
    return opened


def _read(session, w, b, items, by, ask, now):
    """items: [(sid or None, title, url, article ts)] → candidate acts appended to the window (first model)."""
    if not items:
        return 0
    lines = "\n".join(f"{i + 1}. {t[:200]}" for i, (_s, t, _u, _ts) in enumerate(items))
    try:
        res = ask(_READ.format(claim=b.claim or b.name, start=_day(w.opened_at), end=_day(w.closes_at), items=lines),
                  max_tokens=40 + 30 * len(items))
    except Exception:
        res = None
    r = (res or {}).get("r") if isinstance(res, dict) else None
    if not isinstance(r, dict):
        _state["last"] = "the AI gave no usable answer — read again next run"
        return None
    cands = json.loads(w.candidates or "[]")
    found = 0
    for i, (sid, title, url, ts) in enumerate(items):
        x = r.get(str(i + 1)) or {}
        kind = x.get("act") if isinstance(x, dict) else None
        if kind not in KINDS:
            continue
        day = x.get("day") if isinstance(x.get("day"), str) and len(x.get("day")) == 10 else _day(ts or now)
        cands.append({"kind": kind, "title": title[:240], "url": url, "sid": sid, "act_day": day, "by": by,
                      "article_ts": ts, "second": None})
        found += 1
    w.candidates = json.dumps(cands)
    return found


def read_stories(session, now, ask=None):
    """New stories carrying each open window's narrative, read for acts (one call per window, READ_CALLS_RUN a run)."""
    from engine.beliefs import BeliefLink, _ids_into, _resolve
    if ask is None:
        from engine.narratives import ask_json as ask
    calls = 0
    for w in session.query(ActWindow).filter(ActWindow.status == "OPEN").order_by(ActWindow.opened_at).all():
        if calls >= READ_CALLS_RUN:
            break
        b = _resolve(session, w.belief_id)
        if not b:
            continue
        seen = set(json.loads(w.read_sids or "[]"))
        links = [l for l in session.query(BeliefLink).filter(BeliefLink.belief_id.in_(_ids_into(session, b.id)),
                                                             BeliefLink.ts >= w.opened_at,
                                                             BeliefLink.ts <= w.closes_at + GRACE_D * DAY).all()
                 if l.sid not in seen and l.title][:READ_BATCH]
        if not links:
            continue
        calls += 1
        got = _read(session, w, b, [(l.sid, l.title, getattr(l, "url", None), l.ts) for l in links], "stories", ask, now)
        if got is None:
            session.rollback()
            break
        w.read_sids = json.dumps(sorted(seen | {l.sid for l in links}))
        _state["reads"] += 1
        session.commit()
    return calls


def _search(b, brands, w):
    """Google News: the narrative's brands plus the kinds of act, dated inside the window → [(title, url, ts)]."""
    import feedparser
    import requests
    from urllib.parse import quote
    names = " OR ".join(f'"{x}"' for x in brands[:5]) or '"fast food" OR "restaurant chain" OR "grocery chain"'
    acts = "boycott OR lawsuit OR sued OR \"class action\" OR investigation OR petition OR protest OR \"price cut\" OR closing"
    a, z = _day(w.opened_at - DAY), _day(w.closes_at + DAY)
    url = (f"https://news.google.com/rss/search?q={quote(f'({names}) ({acts})')}+after:{a}+before:{z}"
           f"&hl=en-US&gl=US&ceid=US:en")
    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (compatible; QuantaraBot/1.0)"})
    if r.status_code != 200:
        return []
    out = []
    for e in feedparser.parse(r.content).entries[:SEARCH_RESULTS]:
        ts = time.mktime(e.published_parsed) if getattr(e, "published_parsed", None) else None
        out.append((e.get("title", "")[:240], e.get("link"), ts))
    return out


def _norm(t):
    import re
    return re.sub(r"[^a-z0-9 ]+", "", (t or "").lower().split(" - ")[0]).strip()


def close_windows(session, now, ask=None, judge=None, search=None):
    """After the window and GRACE: the targeted search, the second model on every candidate, the outcome."""
    from engine.beliefs import BeliefLink, _ids_into, _resolve
    if ask is None:
        from engine.narratives import ask_json as ask
    if judge is None:
        from engine.audit import judge
    search = search or _search
    done = 0
    for w in session.query(ActWindow).filter(ActWindow.status == "OPEN", ActWindow.closes_at + GRACE_D * DAY <= now).all():
        b = _resolve(session, w.belief_id)
        if not b:
            w.status, w.note, w.done_at = "DONE", "narrative gone", now
            continue
        ids = _ids_into(session, b.id)
        if session.query(BeliefLink).filter(BeliefLink.belief_id.in_(ids), BeliefLink.ts >= w.opened_at,
                                            BeliefLink.ts <= w.closes_at + GRACE_D * DAY).count() > len(json.loads(w.read_sids or "[]")) \
                and now < w.closes_at + (GRACE_D + 2) * DAY:
            continue                                              # its stories are not all read yet (the AI busy: up to 2 days)
        cands = json.loads(w.candidates or "[]")
        if w.searched is None:
            brands = []
            for (br,) in (session.query(BeliefLink.brand).filter(BeliefLink.belief_id.in_(ids), BeliefLink.brand.isnot(None),
                                                                 BeliefLink.ts >= w.opened_at - 14 * DAY)
                          .order_by(BeliefLink.ts.desc()).all()):
                if br not in brands:
                    brands.append(br)
            try:
                res = search(b, brands, w)
            except Exception as e:
                res, _state["last"] = [], f"search: {e}"[:160]
            known = {_norm(c["title"]) for c in cands} | {_norm(l.title) for l in session.query(BeliefLink.title)
                                                           .filter(BeliefLink.belief_id.in_(ids)).all()}
            new = [(None, t, u, ts) for t, u, ts in res if _norm(t) and _norm(t) not in known][:READ_BATCH]
            got = _read(session, w, b, new, "search", ask, now) if new else 0
            if got is None:
                session.rollback()
                break
            w.searched = len(res)
            _state["searches"] += 1
            cands = json.loads(w.candidates or "[]")
        for c in cands:                                           # the second model on every candidate act
            if c.get("second") is not None:
                continue
            r = judge(_SECOND.format(claim=b.claim or b.name, title=c["title"], kind=c["kind"],
                                     kind_words=KIND_WORDS[c["kind"]], day=c["act_day"], start=_day(w.opened_at),
                                     end=_day(w.closes_at)), max_tokens=40)
            _state["second"] += 1
            c["second"] = None if not isinstance(r, dict) else bool(r.get("act")) and bool(r.get("new")) and bool(r.get("carries"))
        w.candidates = json.dumps(cands)
        if any(c.get("second") is None for c in cands) and now < w.closes_at + (GRACE_D + 2) * DAY:
            session.commit()
            continue                                              # the second model is out: try again, up to 2 more days
        inside = lambda c: _day(w.opened_at) <= c["act_day"] <= _day(w.closes_at)
        w.outcome = "YES" if any(c.get("second") and inside(c) for c in cands) else "NO"
        w.status, w.done_at = "DONE", now
        done += 1
        session.commit()
    return done


def report(session, now=None):
    """What the dry run says so far."""
    tables(session)
    ws = session.query(ActWindow).filter(ActWindow.status == "DONE", ActWindow.outcome.isnot(None)).all()
    cands = [c for w in ws for c in json.loads(w.candidates or "[]")]
    judged = [c for c in cands if c.get("second") is not None]
    yes_ws = [w for w in ws if w.outcome == "YES"]
    confirmed = [(w, c) for w in yes_ws for c in json.loads(w.candidates or "[]") if c.get("second")]
    search_only = [w for w in yes_ws if not any(c.get("second") and c["by"] == "stories" for c in json.loads(w.candidates or "[]"))]
    lags = []
    for w, c in confirmed:
        if c.get("article_ts") and c.get("act_day"):
            act0 = datetime.fromisoformat(c["act_day"]).replace(tzinfo=timezone.utc).timestamp()
            lags.append(max(0.0, (c["article_ts"] - act0) / 3600))
    out = {"what": "dry run: every live narrative with 4+ stories gets a shadow 7-day window — did people act on it "
                   "(boycott, lawsuit, officials, a company forced to change), found in its stories or by a targeted search "
                   "after the close, each act confirmed by the second model? Nothing is settled on it.",
           "windows_open": session.query(ActWindow).filter(ActWindow.status == "OPEN").count(),
           "windows_done": len(ws), "yes": len(yes_ws),
           "yes_rate": round(len(yes_ws) / len(ws), 2) if ws else None,
           "by_kind": {k: sum(1 for _w, c in confirmed if c["kind"] == k) for k in KINDS},
           "candidates": len(cands), "second_model_agrees": round(sum(1 for c in judged if c["second"]) / len(judged), 2) if judged else None,
           "yes_found_only_by_search": len(search_only),
           "report_lag_h_median": round(statistics.median(lags), 1) if lags else None,
           "reports_later_than_grace": sum(1 for x in lags if x > GRACE_D * 24),
           "examples": [{"kind": c["kind"], "title": c["title"][:140], "by": c["by"], "day": c["act_day"]}
                        for _w, c in confirmed[-6:]],
           "last_problem": _state["last"]}
    if len(ws) < MIN_WINDOWS:
        out["verdict"] = f"collecting — {len(ws)} windows done, {MIN_WINDOWS} needed (the first close about 9 days after the start)"
    else:
        r = out["yes_rate"]
        open_q = 0.15 <= r <= 0.85
        out["verdict"] = (f"{'open enough to bet on' if open_q else 'too one-sided to bet on'}: people acted in {round(100 * r)}% "
                          f"of windows; the second model confirmed {round(100 * (out['second_model_agrees'] or 0))}% of the "
                          f"acts the first one found; {len(search_only)} YES only through the search; "
                          f"{out['reports_later_than_grace']} reports came after the {GRACE_D}-day wait")
    return out


def status(session):
    try:
        return {"backtest": test_backtest(session), "dry_run": report(session)}
    except Exception as e:
        session.rollback()
        return {"error": str(e)[:200]}


def run(session=None, now=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        out = {}
        for name, fn in (("history", lambda: read_history(session, now)), ("open", lambda: open_windows(session, now)),
                         ("read", lambda: read_stories(session, now)), ("close", lambda: close_windows(session, now))):
            try:
                out[name] = fn()
            except Exception as e:
                session.rollback()
                out[name] = f"error: {e}"[:160]
                _state["last"] = f"{name}: {e}"[:160]
                print(f"⚠️ acts {name}: {e}")
        return out
    finally:
        if own:
            session.close()
