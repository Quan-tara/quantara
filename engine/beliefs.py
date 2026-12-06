"""
Narratives as Shiller means them (29 Nov 2026) — PHASE A: RECORDED AND SHOWN ONLY
====================================================================================
A story is a carrier; the narrative is the belief it carries. "Food companies use inflation as cover to raise
prices" is ONE narrative, whatever brand a story is about — so a Kroger price story and a Pepsi price story are two
carriers of the same belief, and the epidemic is measured on the belief.

Each narrative ("belief" in the code: the table name Narrative is already taken by listed stories) has
  name     2–4 words for the network page ("Greedy price hikes")
  claim    one sentence of what people believe, about no single brand
  action   what it tells people to do ("buy store brands", "boycott") — what makes it economic
  family   the perennial story it belongs to (engine/storydna.FAMILIES)
  links    every story that carries it, with the brand and the new twist it adds (variant = Shiller's mutation)

How (6 Dec 2026, framework layer A — "find by measuring, name by AI"):
  1. EXTRACT: the stories not read yet go to the AI in batches of BATCH headlines. For each it answers only: does it
     carry a narrative, and if so, the belief in one brand-free sentence (+ name, action, family, twist). The AI no
     longer matches stories to narratives — that is where duplicates and splits came from.
  2. ASSIGN: the belief sentence is embedded (engine/embed). It joins the live narrative whose centre is nearest, if
     the similarity reaches the join threshold; otherwise it starts a new narrative. The centre is the mean of its
     stories' belief sentences, so it moves as the narrative mutates.
  3. MERGE: two narratives whose centres come closer than the merge threshold are one belief: the smaller joins.
  The thresholds are set automatically from a second AI model's judgements of story pairs (engine/audit), never by hand.

Safety (nothing else depends on this):
  • own tables (beliefs, belief_links); existing tables untouched
  • BELIEFS_ON=0 in Render switches it off without a deploy
  • at most DAILY_CALLS AI calls a day, so the other AI features keep their quota
  • reads only titles, ids, brands and weights that the index reading already has in memory
  • moderators can merge two narratives or detach a story (one click, no deploy)
"""
import json
import os
import re
import time

from sqlalchemy import Column, Float, Integer, String, Text, func

from db.database import Base

BATCH = 20
DAILY_CALLS = 40
MAX_CALLS_PER_RUN = 3
LIVE_DAYS = 30
PROMPT_V = 3          # 3 = extracted + assigned by meaning (6 Dec 2026)
RESET_BELOW = 2       # links read with a prompt older than this are read again (once); v2 AI-matched links are kept
JOIN = 0.80           # default similarity to join a narrative, until engine/audit has calibrated one
MERGE_GAP = 0.06      # two narratives merge at join threshold + this


class Belief(Base):
    __tablename__ = "beliefs"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    name        = Column(String(60), nullable=False)
    claim       = Column(String(240), nullable=False)
    action      = Column(String(140), nullable=True)
    family      = Column(String(16), nullable=True, index=True)
    first_ts    = Column(Float, nullable=False)
    last_ts     = Column(Float, nullable=False, index=True)
    merged_into = Column(Integer, nullable=True)
    centroid    = Column(Text, nullable=True)       # mean meaning of its stories' belief sentences, centred (engine/belief_space)
    n_vec       = Column(Integer, nullable=True)    # how many sentences the centroid averages
    retired     = Column(Float, nullable=True)      # when a regrouping left it without stories (engine/belief_space)
    named_n     = Column(Integer, nullable=True)    # stories it had when the AI last named it from them


class BeliefLink(Base):
    """One story read once. belief_id None = the story carries no narrative (or a moderator detached it)."""
    __tablename__ = "belief_links"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    sid       = Column(String(16), nullable=False, unique=True, index=True)
    belief_id = Column(Integer, nullable=True, index=True)
    ts        = Column(Float, nullable=False, index=True)
    brand     = Column(String(80), nullable=True)
    title     = Column(String(240), nullable=True)
    weight    = Column(Float, nullable=True)
    variant   = Column(String(140), nullable=True)
    v         = Column(Integer, nullable=True)
    extract   = Column(Text, nullable=True)        # JSON: the belief this headline carries {belief, name, action, family}
    assigned  = Column(Integer, nullable=True)     # 1 = matched by meaning (or carries none); None + extract = waiting
    sim       = Column(Float, nullable=True)       # similarity to its narrative's centre when it joined


_calls = {"day": None, "n": 0}


def enabled():
    return os.getenv("BELIEFS_ON", "1").strip().lower() not in ("0", "false", "off", "no")


def _budget(now):
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if _calls["day"] != day:
        _calls.update(day=day, n=0)
    return DAILY_CALLS - _calls["n"]


_PROMPT = """You read US food & drink headlines and say which economic narrative each one carries, in Robert Shiller's sense:
a belief people retell about how things are, not about one company, that implies what people should do.
Example: belief "Food companies use inflation as cover to raise prices more than their costs", name "Greedy price hikes",
action "switch to store brands", family "prices".

Headlines:
{heads}

For each headline:
- carries: false for store hours, recipes, deals, menu news, plain business news, and ROUTINE recall or outbreak notices that only
  report a product, a pathogen or an allergen. A recall or outbreak carries a narrative only when the headline frames a belief about
  who is to blame or what it says about the system (e.g. "regulators let unsafe meat through", "big brands hide problems").
- if carries is true:
  belief: one sentence, the belief as people would retell it, about the industry or a kind of company, naming NO brand.
          Something people could argue about, not a neutral fact. Write it in general words, so that headlines with the same belief
          get nearly the same sentence.
  name: 2-4 words naming that belief; action: what it tells people to do (max 8 words);
  family: one of prices, shrinkflation, safety, boycott, workers, change, health, service, other;
  variant: the new twist this headline adds (max 10 words), or "".
Answer JSON only: {{"items": [{{"id": 1, "carries": true, "belief": "", "name": "", "action": "", "family": "", "variant": ""}}, {{"id": 2, "carries": false}}]}}"""


BACKFILL_DAYS = 14


def _backfill_rows(session, now):
    """First run only: the stories behind the themes in the last BACKFILL_DAYS (ThemeTick top lists), each with the
    time it was first seen — so narratives start with two weeks of history instead of empty."""
    from db.models import ThemeTick
    out = {}
    for ts, top in (session.query(ThemeTick.ts, ThemeTick.top).filter(ThemeTick.ts >= now - BACKFILL_DAYS * 86400)
                    .order_by(ThemeTick.ts).all()):
        for item in json.loads(top or "[]"):
            title, sid, w = item[0], item[1], item[2]
            if sid and title and sid not in out:
                out[sid] = {"sid": sid, "title": title, "weighted": w or 0.1, "company": (item[3] if len(item) > 3 else "") or None,
                            "ts": ts}
    return list(out.values())


def _reset_if_old(session):
    """Narratives read with an older prompt are dropped once, so the whole history is read again with the current
    prompt (recorded-only data in its own tables — nothing else depends on it)."""
    if session.query(BeliefLink.id).filter((BeliefLink.v.is_(None)) | (BeliefLink.v < RESET_BELOW)).first():
        n = session.query(BeliefLink).delete()
        session.query(Belief).delete()
        session.commit()
        print(f"💭 narratives: {n} readings from an older prompt dropped — reading again")


def _listed_rows(session):
    """Stories on the board that are not in the index rows (Bluesky-origin, everyday) — so every listed story is read."""
    from db.models import Narrative
    return [{"sid": sid, "title": t, "weighted": 1.0, "company": None, "ts": lt, "listed": True}
            for sid, t, lt in session.query(Narrative.sid, Narrative.title, Narrative.listed_at)
            .filter(Narrative.status == "LISTED").all() if t]


def record(session, rows, now=None, ask=None):
    """Called each index reading with the counting story rows ({sid, title, weighted, company}).
    Reads the stories not read yet; returns how many were read."""
    if not enabled():
        return 0
    now = now or time.time()
    _reset_if_old(session)
    rows = [r for r in rows or [] if r.get("sid") and r.get("title") and (r.get("weighted") or 0) > 0]
    try:
        rows = rows + _listed_rows(session)
    except Exception as e:
        print(f"⚠️ beliefs listed: {e}")
    if not session.query(BeliefLink.id).first():
        try:
            rows = rows + _backfill_rows(session, now)           # first run: two weeks of history
        except Exception as e:
            print(f"⚠️ beliefs backfill: {e}")
    if not rows:
        return 0
    uniq = {}
    for r in rows:
        uniq.setdefault(str(r["sid"])[:16], r)
    seen = {s for (s,) in session.query(BeliefLink.sid).filter(BeliefLink.sid.in_(list(uniq))).all()}
    # listed stories first (players see them), then the heaviest index stories
    todo = sorted([r for s, r in uniq.items() if s not in seen], key=lambda r: (not r.get("listed"), -(r.get("weighted") or 0)))
    try:                                         # many rows carry no brand: take it from the headline
        from engine.everyday import brand_in
        for r in todo:
            if not r.get("company"):
                r["company"] = brand_in([r["title"]]) or None
    except Exception:
        pass
    if not todo:
        try:
            assign(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ narrative matching: {e}")
        try:
            tick(session, now, ask)
        except Exception as e:
            session.rollback()
            print(f"⚠️ narrative epidemic: {e}")
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    from engine.storydna import FAMILIES
    done = 0
    for k in range(MAX_CALLS_PER_RUN):
        batch = todo[k * BATCH:(k + 1) * BATCH]
        if not batch or _budget(now) <= 0:
            break
        prompt = _PROMPT.format(heads="\n".join(f'{i + 1}. [{r.get("company") or "?"}] {r["title"][:200]}' for i, r in enumerate(batch)))
        _calls["n"] += 1
        try:
            res = ask(prompt, max_tokens=150 + 90 * len(batch))
        except Exception:
            res = None
        items = {}
        for x in (res or {}).get("items") or []:
            try:
                items[int(x.get("id"))] = x
            except Exception:
                continue
        if not items:
            break                                    # AI down or over quota: try again next reading
        for i, r in enumerate(batch):
            x = items.get(i + 1)
            if not isinstance(x, dict):
                continue
            belief = str(x.get("belief") or "").strip()[:240] if x.get("carries") else ""
            ext = None
            if belief:
                fam = str(x.get("family") or "").strip().lower()
                ext = json.dumps({"belief": belief, "name": str(x.get("name") or "").strip()[:60] or belief[:40],
                                  "action": str(x.get("action") or "").strip()[:140] or None,
                                  "family": fam if fam in FAMILIES else "other"})
            session.add(BeliefLink(sid=str(r["sid"])[:16], belief_id=None, ts=float(r.get("ts") or now),
                                   brand=(r.get("company") or "")[:80] or None, title=r["title"][:240],
                                   weight=round(float(r.get("weighted") or 0), 2),
                                   variant=(str(x.get("variant") or "").strip()[:140] or None) if belief else None,
                                   v=PROMPT_V, extract=ext, assigned=None if ext else 1))
            done += 1
        session.flush()
    if done:
        session.commit()
        print(f"💭 narratives: {done} stor{'y' if done == 1 else 'ies'} read")
    try:
        n_as = assign(session, now)
        if n_as:
            print(f"💭 narratives: {n_as} stor{'y' if n_as == 1 else 'ies'} matched by meaning")
    except Exception as e:
        session.rollback()
        print(f"⚠️ narrative matching: {e}")
    try:
        tick(session, now, ask)
    except Exception as e:
        session.rollback()
        print(f"⚠️ narrative epidemic: {e}")
    return done


# ───────────────────────── matching by meaning (6 Dec 2026) ─────────────────────────
def thresholds(session):
    """(join, merge) in the centred space (engine/belief_space): the second model's line, else just above every
    known-different pair."""
    from engine.belief_space import line
    j, m, _ = line(session)
    return j, m


def _vec(b):
    from engine.embed import _unpack
    return _unpack(b.centroid) if b.centroid else None


def _set_vec(b, v, n):
    from engine.embed import _pack
    b.centroid, b.n_vec = _pack(v), n


def _seed_centroids(session, live):
    """Narratives made before 6 Dec have no centre yet: it starts from their name and claim."""
    from engine.embed import embed
    from engine.belief_space import centre, mu
    need = [b for b in live if not b.centroid]
    if not need:
        return
    got = embed(session, [f"{b.name}: {b.claim}" for b in need])
    m = mu(session)
    for b in need:
        v = got.get(f"{b.name}: {b.claim}")
        if v:
            _set_vec(b, centre(v, m), 1)


def assign(session, now=None):
    """Waiting stories join the nearest live narrative by meaning, or start a new one. Returns how many were placed.
    Nothing is guessed: a story whose sentence could not be embedded waits for the next run."""
    from engine.embed import embed, cos, norm
    from engine import belief_space as BS
    now = now or time.time()
    try:                                             # the space or the line moved: group everything again first
        BS.measure_mu(session)
        session.flush()
        BS.regroup(session, now)
    except Exception as e:
        session.rollback()
        print(f"⚠️ narrative regroup: {e}")
    waiting = session.query(BeliefLink).filter(BeliefLink.assigned.is_(None), BeliefLink.extract.isnot(None)).order_by(BeliefLink.ts).limit(200).all()
    if not waiting:
        return 0
    join, _ = thresholds(session)
    m_ = BS.mu(session)
    live = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - LIVE_DAYS * 86400).all()
    _seed_centroids(session, live)
    cands = [(b, _vec(b)) for b in live if b.centroid]
    ex = {l.id: json.loads(l.extract) for l in waiting}
    vecs = embed(session, [e["belief"] for e in ex.values()])
    done = 0
    for l in waiting:
        e = ex[l.id]
        v = vecs.get(e["belief"])
        if v is None:
            continue
        v = BS.centre(v, m_)
        best, sim = None, -1.0
        for b, c in cands:
            x = cos(v, c)
            if x > sim:
                best, sim = b, x
        if best is None or sim < join:
            best = Belief(name=e["name"], claim=e["belief"], action=e.get("action"), family=e.get("family") or "other",
                          first_ts=l.ts, last_ts=l.ts)
            session.add(best)
            session.flush()
            _set_vec(best, v, 1)
            cands.append((best, v))
            sim = 1.0
        else:
            c, n = _vec(best), best.n_vec or 1
            nv = norm([a * n + b_ for a, b_ in zip(c, v)])
            _set_vec(best, nv, n + 1)
            cands = [(b, nv if b is best else cc) for b, cc in cands]
            best.first_ts, best.last_ts = min(best.first_ts, l.ts), max(best.last_ts, l.ts)
        l.belief_id, l.assigned, l.sim = best.id, 1, round(sim, 4)
        done += 1
    session.flush()
    merged = merge_close(session, now)
    session.commit()
    if merged:
        print(f"💭 narratives: {merged} merged (same belief by meaning)")
    return done


def merge_close(session, now=None):
    """Narratives whose centres are closer than the merge threshold are one belief: the smaller joins the bigger."""
    from engine.embed import cos, norm
    now = now or time.time()
    _, mrg = thresholds(session)
    live = [b for b in session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - LIVE_DAYS * 86400,
                                                    Belief.centroid.isnot(None)).all()]
    n_m = 0
    gone = set()
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            if a.id in gone or b.id in gone:
                continue
            va, vb = _vec(a), _vec(b)
            if cos(va, vb) >= mrg:
                big, small = (a, b) if (a.n_vec or 1) >= (b.n_vec or 1) else (b, a)
                na, nb = big.n_vec or 1, small.n_vec or 1
                _set_vec(big, norm([x * na + y * nb for x, y in zip(_vec(big), _vec(small))]), na + nb)
                small.merged_into = big.id
                big.first_ts, big.last_ts = min(big.first_ts, small.first_ts), max(big.last_ts, small.last_ts)
                gone.add(small.id)
                n_m += 1
    if n_m:
        session.flush()
    return n_m


def constellation(session, now=None, days=14, min_sim=None):
    """Shiller's constellations: which live narratives sit close in meaning or hit the same brands in the same weeks.
    → {"nodes": [{id, name, family, stories}], "links": [{a, b, kind: "meaning"|"brands", value}]}"""
    from engine.embed import cos
    now = now or time.time()
    j, mrg = thresholds(session)
    min_sim = j - 0.15 if min_sim is None else min_sim       # close in meaning, short of one belief
    live = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - days * 86400).all()
    brands, count = {}, {}
    for bid, br in (session.query(BeliefLink.belief_id, BeliefLink.brand)
                    .filter(BeliefLink.ts >= now - days * 86400, BeliefLink.belief_id.isnot(None)).all()):
        r = _resolve(session, bid)
        if not r:
            continue
        count[r.id] = count.get(r.id, 0) + 1
        if br:
            brands.setdefault(r.id, set()).add(br.lower())
    live = [b for b in live if count.get(b.id)]
    nodes = [{"id": b.id, "name": b.name, "family": b.family, "stories": count[b.id]} for b in live]
    links = []
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            if a.centroid and b.centroid:
                x = cos(_vec(a), _vec(b))
                if min_sim <= x < mrg:
                    links.append({"a": a.id, "b": b.id, "kind": "meaning", "value": round(x, 3)})
            shared = sorted((brands.get(a.id) or set()) & (brands.get(b.id) or set()))
            if shared:
                links.append({"a": a.id, "b": b.id, "kind": "brands", "value": len(shared), "brands": shared[:6]})
    return {"nodes": nodes, "links": links, "min_sim": min_sim, "merge_at": mrg}


# ───────────────────────────── reading it back ─────────────────────────────
def _resolve(session, bid):
    """Follow merges to the surviving narrative."""
    for _ in range(10):
        b = session.query(Belief).filter(Belief.id == bid).first()
        if not b or not b.merged_into:
            return b
        bid = b.merged_into
    return None


def _ids_into(session, bid):
    """The narrative and every narrative merged into it."""
    ids, frontier = {bid}, [bid]
    while frontier:
        nxt = [i for (i,) in session.query(Belief.id).filter(Belief.merged_into.in_(frontier)).all() if i not in ids]
        ids.update(nxt)
        frontier = nxt
    return ids


def _dedupe(links):
    """The same headline stored under two story ids (a re-listing, a second cluster) is one carrier: keep the earliest."""
    from engine.network import _norm_title
    first = {}
    for l in sorted(links, key=lambda l: l.ts):
        first.setdefault(_norm_title(l.title or l.sid), l)
    return sorted(first.values(), key=lambda l: -l.ts)


def _summary(session, b, now, links=None):
    ids = _ids_into(session, b.id)
    links = links if links is not None else session.query(BeliefLink.sid, BeliefLink.ts, BeliefLink.brand, BeliefLink.title,
                                                          BeliefLink.variant, BeliefLink.weight) \
        .filter(BeliefLink.belief_id.in_(ids)).order_by(BeliefLink.ts.desc()).all()
    links = _dedupe(links)
    d3 = sum(1 for l in links if l.ts >= now - 3 * 86400)
    p3 = sum(1 for l in links if now - 6 * 86400 <= l.ts < now - 3 * 86400)
    try:
        from engine.everyday import brand_in
    except Exception:
        brand_in = lambda ts: None
    brands = []
    for l in links:
        bn = l.brand or brand_in([l.title or ""])         # older readings stored no brand
        if bn and bn.lower() not in [x.lower() for x in brands]:
            brands.append(bn)
    days = [0] * 14
    for l in links:
        k = int((now - l.ts) // 86400)
        if 0 <= k < 14:
            days[13 - k] += 1
    from engine.storydna import FAMILIES
    return {"id": b.id, "name": b.name, "claim": b.claim, "action": b.action, "family": b.family,
            "family_label": FAMILIES.get(b.family, b.family), "first_ts": b.first_ts, "last_ts": b.last_ts,
            "stories": len(links), "brands": brands[:20], "brand_count": len(brands),
            "last_3d": d3, "prev_3d": p3, "trend": "new" if b.first_ts >= now - 3 * 86400 else
            ("growing" if d3 > p3 * 1.3 and d3 >= 2 else "fading" if d3 < p3 * 0.7 else "steady"),
            "per_day_14d": days, "epidemic": epidemic(days), "life": _life(session, ids), "emotion": _emotion(session, ids),
            "celebrity": _celeb(session, ids), "exposed": (latest_tick(session, b.id) or {}).get("exposed", []),
            "variants": [{"text": l.variant, "brand": l.brand, "ts": l.ts} for l in links if l.variant][:8],
            "carriers": [{"sid": l.sid, "title": l.title, "brand": l.brand, "ts": l.ts} for l in links[:12]]}


def _life(session, ids):
    """Phase C: behaviour (searches people make when they act on it) and the long history (engine/narrative_life)."""
    try:
        from engine.narrative_life import for_belief
        return for_belief(session, ids)
    except Exception:
        return {}


def _celeb(session, ids):
    """Reach and celebrities attached to the narrative (engine/celebrity)."""
    try:
        from engine.celebrity import for_belief
        return for_belief(session, ids)
    except Exception:
        return None


def _emotion(session, ids):
    """Emotion curve of the narrative (engine/emotion)."""
    try:
        from engine.emotion import for_belief
        return for_belief(session, ids)
    except Exception:
        return None


def board(session, days=14, now=None):
    now = now or time.time()
    bs = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - days * 86400).all()
    out = [_summary(session, b, now) for b in bs]
    out.sort(key=lambda x: (-x["last_3d"], -x["stories"]))
    read = session.query(func.count(BeliefLink.id)).scalar() or 0
    none = session.query(func.count(BeliefLink.id)).filter(BeliefLink.belief_id.is_(None)).scalar() or 0
    return {"narratives": out, "stories_read": read, "carry_none": none, "on": enabled(),
            "calls_today": _calls["n"] if _calls["day"] == time.strftime("%Y-%m-%d", time.gmtime(now)) else 0}


def board_live(session, now=None, days=14, max_n=12):
    """Narratives for the board (framework step 2): the live ones, most active first, each with the sids of its stories
    that are on the board now, so the page can nest their bets under it. A narrative shows when it has 2+ stories in
    the window or carries a listed story. Read-only: nothing here changes bets or scores."""
    from db.models import Narrative
    now = now or time.time()
    listed = {sid for (sid,) in session.query(Narrative.sid).filter(Narrative.status == "LISTED").all()}
    by_b = {}
    if listed:
        for sid, bid in session.query(BeliefLink.sid, BeliefLink.belief_id).filter(BeliefLink.sid.in_(list(listed)),
                                                                                    BeliefLink.belief_id.isnot(None)).all():
            r = _resolve(session, bid)
            if r:
                by_b.setdefault(r.id, []).append(sid)
    out = []
    for b in session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - days * 86400).all():
        x = _summary(session, b, now)
        if x["stories"] < 2 and b.id not in by_b:
            continue
        ep = x["epidemic"]
        out.append({k: x[k] for k in ("id", "name", "claim", "action", "family_label", "stories", "last_3d", "prev_3d",
                                      "trend", "brands", "brand_count", "exposed", "per_day_14d")}
                   | {"phase": ep.get("phase"), "r": ep.get("r"), "doubling_days": ep.get("doubling_days"),
                      "half_life_days": ep.get("half_life_days"), "listed_sids": by_b.get(b.id, []),
                      "emotion": (x.get("emotion") or {}).get("now") if isinstance(x.get("emotion"), dict) else None,
                      "latest": x["carriers"][:3]})
    rank = {"spreading": 0, "steady": 1, "fading": 2, "dormant": 3}
    out.sort(key=lambda n: (not n["listed_sids"], rank.get(n["phase"], 4), -n["last_3d"], -n["stories"]))
    return {"narratives": out[:max_n], "now": now, "more": max(0, len(out) - max_n)}


def detail(session, bid, now=None):
    """Everything the narrative page shows: the summary, its stories, and the narratives linked to it."""
    now = now or time.time()
    b = _resolve(session, int(bid))
    if not b:
        raise LookupError("Narrative not found")
    x = _summary(session, b, now)
    ids = _ids_into(session, b.id)
    links = _dedupe(session.query(BeliefLink.sid, BeliefLink.ts, BeliefLink.brand, BeliefLink.title, BeliefLink.variant,
                                  BeliefLink.weight).filter(BeliefLink.belief_id.in_(ids)).order_by(BeliefLink.ts.desc()).all())
    from db.models import Narrative
    sids = [l.sid for l in links]
    status = dict(session.query(Narrative.sid, Narrative.status).filter(Narrative.sid.in_(sids)).all()) if sids else {}
    x["carriers"] = [{"sid": l.sid, "title": l.title, "brand": l.brand, "ts": l.ts, "variant": l.variant,
                      "status": status.get(l.sid)} for l in links[:60]]
    try:
        c = constellation(session, now, days=30)
        names = {n["id"]: n["name"] for n in c["nodes"]}
        rel = {}
        for l in c["links"]:
            if b.id in (l["a"], l["b"]):
                o = l["b"] if l["a"] == b.id else l["a"]
                r = rel.setdefault(o, {"id": o, "name": names.get(o), "meaning": None, "brands": []})
                if l["kind"] == "meaning":
                    r["meaning"] = l["value"]
                else:
                    r["brands"] = l.get("brands", [])
        x["related"] = sorted(rel.values(), key=lambda r: -(r["meaning"] or 0) - 0.05 * len(r["brands"]))[:8]
    except Exception:
        x["related"] = []
    try:                                             # step 3: what it means to the people carrying it, and who they are
        from engine.meaning import for_belief as _m
        x["meaning"] = _m(session, ids, now=now)
    except Exception as e:
        print(f"⚠️ meaning for {b.id}: {e}")
        x["meaning"] = None
    try:
        from engine import communities as C
        who = C.for_belief(session, ids, now=now)
        if who:
            share = {r["id"]: r["share"] for r in who["communities"]}
            who["exposure"] = C.exposure(session, share, list(dict.fromkeys((x.get("exposed") or []) + x["brands"][:6])), now=now)
        x["carried_by"] = who
    except Exception as e:
        print(f"⚠️ communities for {b.id}: {e}")
        x["carried_by"] = None
    return x


def for_story(session, sid, now=None):
    now = now or time.time()
    l = session.query(BeliefLink).filter(BeliefLink.sid == sid[:16]).first()
    if not l:
        return {"read": False}
    if not l.belief_id:
        return {"read": True, "narrative": None}
    b = _resolve(session, l.belief_id)
    if not b:
        return {"read": True, "narrative": None}
    s = _summary(session, b, now)
    s["this_variant"] = l.variant
    return {"read": True, "narrative": s}


def links_for(session, sids):
    """{story sid: (narrative id, name, family)} for the network page."""
    out = {}
    if not sids:
        return out
    rows = session.query(BeliefLink.sid, BeliefLink.belief_id).filter(BeliefLink.sid.in_(list(sids)),
                                                                     BeliefLink.belief_id.isnot(None)).all()
    cache = {}
    for sid, bid in rows:
        if bid not in cache:
            b = _resolve(session, bid)
            cache[bid] = (b.id, b.name, b.family) if b else None
        if cache[bid]:
            out[sid] = cache[bid]
    return out


# ───────────────────────────── moderators ─────────────────────────────
def merge(session, from_id, into_id):
    """Two narratives are the same belief: from_id joins into_id (its stories count for into_id)."""
    a, b = _resolve(session, int(from_id)), _resolve(session, int(into_id))
    if not a or not b:
        raise LookupError("Narrative not found")
    if a.id == b.id:
        raise ValueError("Already the same narrative")
    a.merged_into = b.id
    b.first_ts, b.last_ts = min(a.first_ts, b.first_ts), max(a.last_ts, b.last_ts)
    if a.centroid and b.centroid:                     # the centre now averages both
        from engine.embed import norm
        na, nb = a.n_vec or 1, b.n_vec or 1
        _set_vec(b, norm([x * na + y * nb for x, y in zip(_vec(a), _vec(b))]), na + nb)
    session.commit()
    return {"merged": a.id, "into": b.id}


def detach(session, sid):
    """A story does not carry its narrative: it is marked as carrying none and not read again."""
    l = session.query(BeliefLink).filter(BeliefLink.sid == sid[:16]).first()
    if not l:
        raise LookupError("Story not read yet")
    l.belief_id, l.variant, l.assigned = None, None, 1      # never matched again
    session.commit()
    return {"detached": sid}


# ═════════════════════════ PHASE B (29 Nov 2026): the narrative epidemic — RECORDED ONLY ═════════════════════════
# Shiller's epidemic on the narrative, not on one story: how fast it is caught (growth, R), how fast it is forgotten
# (half-life), whether it jumps to new brands, and which brands are EXPOSED (in the same theme, not hit yet).
# Every TICK_EVERY_S a snapshot per live narrative is stored, so after 5 Dec we can test whether "exposed" really
# predicted the next brand (report()). Nothing here changes listing, bets, prices or the index.
import math

TICK_EVERY_S = 6 * 3600
EXPOSED_N = 6
FAMILY_THEME = {"prices": "greedflation", "shrinkflation": "greedflation", "safety": "safety", "boycott": "culture",
                "workers": "workers", "health": "ingredients", "service": "fees"}


class BeliefTick(Base):
    __tablename__ = "belief_ticks"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    belief_id   = Column(Integer, nullable=False, index=True)
    ts          = Column(Float, nullable=False, index=True)
    stories     = Column(Integer, nullable=True)
    stories_7d  = Column(Integer, nullable=True)
    brands      = Column(String(600), nullable=True)      # JSON list of carrier brands so far
    new_brands  = Column(Integer, nullable=True)          # brands reached for the first time in the last 7 days
    r           = Column(Float, nullable=True)
    growth      = Column(Float, nullable=True)            # per day, from a log-linear fit of the last 7 days
    exposed     = Column(String(600), nullable=True)      # JSON list: brands in the same theme, not hit yet


def epidemic(per_day):
    """per_day: carriers per day, oldest first (14 values). Growth per day from a log-linear fit over the last 7 days,
    doubling time or half-life in days, R = last 3 days / the 3 days before, the peak day."""
    last7 = per_day[-7:]
    xs, ys = list(range(len(last7))), [math.log(v + 0.5) for v in last7]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    var = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var if var else 0.0
    growth = round(math.exp(slope) - 1, 3)                 # +0.25 = 25% more carriers per day
    d3, p3 = sum(per_day[-3:]), sum(per_day[-6:-3])
    r = round((d3 + 0.5) / (p3 + 0.5), 2)
    peak_i = max(range(len(per_day)), key=lambda i: per_day[i]) if any(per_day) else None
    out = {"growth_per_day": growth, "r": r, "phase": "spreading" if growth > 0.05 and d3 >= 2 else
           "fading" if growth < -0.05 else "steady" if d3 else "dormant",
           "peak_days_ago": (len(per_day) - 1 - peak_i) if peak_i is not None else None}
    if slope > 0.01:
        out["doubling_days"] = round(math.log(2) / slope, 1)
    elif slope < -0.01:
        out["half_life_days"] = round(math.log(2) / -slope, 1)
    return out


def _theme_brands(session, now, days=14, per_day=4):
    """{theme: {brand: stories}} from the theme history, sampled a few readings a day (keeps database reads small)."""
    from db.models import ThemeTick
    tss = sorted({t for (t,) in session.query(ThemeTick.ts).filter(ThemeTick.ts >= now - days * 86400).all()})
    keep, last = [], None
    for t in tss:
        if last is None or t - last >= 86400 / per_day:
            keep.append(t)
            last = t
    out = {}
    if not keep:
        return out
    seen = set()
    for i in range(0, len(keep), 50):
        for ts, theme, top in session.query(ThemeTick.ts, ThemeTick.theme, ThemeTick.top).filter(ThemeTick.ts.in_(keep[i:i + 50])).all():
            for item in json.loads(top or "[]"):
                sid, b = item[1], (item[3] if len(item) > 3 else "") or ""
                if sid and b and (theme, sid) not in seen:
                    seen.add((theme, sid))
                    out.setdefault(theme, {})
                    out[theme][b] = out[theme].get(b, 0) + 1
    return out


def exposed_brands(carriers, family, theme_brands):
    """Brands in the narrative's theme that it has not reached yet, most-covered first."""
    pool = theme_brands.get(FAMILY_THEME.get(family or "", ""), {})
    have = {c.lower() for c in carriers}
    return [b for b, _ in sorted(pool.items(), key=lambda x: (-x[1], x[0])) if b.lower() not in have][:EXPOSED_N]


BIG_US = ["Walmart", "Kroger", "Costco", "Target", "Aldi", "Albertsons", "Whole Foods", "Trader Joe's", "Publix", "Dollar General",
          "Dollar Tree", "McDonald's", "Starbucks", "Taco Bell", "Chipotle", "Wendy's", "Burger King", "Domino's", "Subway",
          "Chick-fil-A", "KFC", "PepsiCo", "Coca-Cola", "Kraft Heinz", "General Mills", "Kellogg's", "Nestlé", "Mondelez",
          "Hershey", "Tyson", "DoorDash", "Instacart"]

_CONSOLIDATE = """These are the live economic narratives (beliefs people retell) we track in US food & drink:
{items}

For each narrative, which brands from this list are most exposed — the most likely next targets of the same belief — and are not
   carriers yet? Pick 0 to 4, only brands where the belief really fits their business (a grocery-price belief fits grocers, not burger chains).
   Brands: {brands}
Answer JSON only: {{"exposed": {{"id": ["Brand", "Brand"]}}}}"""


def consolidate(session, now, ask=None):
    """One AI call per snapshot: name the exposed brands for each narrative (merging is done by meaning, merge_close).
    Returns {belief id: [exposed brands]} or None (AI unavailable / over budget → the theme-based fallback is used)."""
    if _budget(now) <= 0:
        return None
    live = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - 30 * 86400).all()
    if not live:
        return {}
    summ = {b.id: _summary(session, b, now) for b in live}
    pool = list(BIG_US)
    for (br,) in session.query(BeliefLink.brand).filter(BeliefLink.ts >= now - 30 * 86400, BeliefLink.brand.isnot(None)).distinct().all():
        if br and br.lower() not in [x.lower() for x in pool]:
            pool.append(br)
    items = "\n".join(f'{b.id}: "{b.name}" — {b.claim} (family {b.family}; carriers: {", ".join(summ[b.id]["brands"]) or "no brand"})'
                       for b in live)
    if ask is None:
        from engine.narratives import ask_json as ask
    _calls["n"] += 1
    try:
        res = ask(_CONSOLIDATE.format(items=items, brands=", ".join(pool[:80])), max_tokens=120 + 40 * len(live))
    except Exception:
        res = None
    if not isinstance(res, dict):
        return None
    lower = {x.lower(): x for x in pool}
    out = {}
    for k, v in (res.get("exposed") or {}).items():
        try:
            bid = int(k)
        except Exception:
            continue
        have = {x.lower() for x in summ.get(bid, {}).get("brands", [])}
        out[bid] = [lower[x.lower()] for x in (v or []) if isinstance(x, str) and x.lower() in lower and x.lower() not in have][:4]
    return out


def tick(session, now=None, ask=None):
    """Snapshot of every live narrative every TICK_EVERY_S. Returns how many were stored."""
    now = now or time.time()
    try:                         # a newly calibrated threshold can bring two narratives together without new stories
        if merge_close(session, now):
            session.commit()
    except Exception as e:
        session.rollback()
        print(f"⚠️ narrative merge: {e}")
    last = session.query(func.max(BeliefTick.ts)).scalar()
    if last and now - last < TICK_EVERY_S - 300:
        return 0
    try:
        ai_exposed = consolidate(session, now, ask)
    except Exception as e:
        session.rollback()
        print(f"⚠️ narratives consolidate: {e}")
        ai_exposed = None
    tb = _theme_brands(session, now) if ai_exposed is None else {}
    n = 0
    for b in session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - 14 * 86400).all():
        s = _summary(session, b, now)
        ep = epidemic(s["per_day_14d"])
        ids = _ids_into(session, b.id)
        firsts = {}
        for br, ts in session.query(BeliefLink.brand, BeliefLink.ts).filter(BeliefLink.belief_id.in_(ids)).all():
            if br:
                firsts[br.lower()] = min(firsts.get(br.lower(), ts), ts)
        session.add(BeliefTick(belief_id=b.id, ts=now, stories=s["stories"], stories_7d=sum(s["per_day_14d"][-7:]),
                               brands=json.dumps(s["brands"])[:600], r=ep["r"], growth=ep["growth_per_day"],
                               new_brands=sum(1 for t in firsts.values() if t >= now - 7 * 86400),
                               exposed=json.dumps(ai_exposed.get(b.id, []) if ai_exposed is not None
                                                  else exposed_brands(s["brands"], b.family, tb))[:600]))
        n += 1
    if n:
        session.commit()
        print(f"🦠 narrative epidemic: {n} narratives measured")
    return n


def latest_tick(session, bid):
    t = session.query(BeliefTick).filter(BeliefTick.belief_id == bid).order_by(BeliefTick.ts.desc()).first()
    if not t:
        return None
    return {"ts": t.ts, "exposed": json.loads(t.exposed or "[]"), "new_brands_7d": t.new_brands}


def report(session, now=None, window_days=7):
    """Did 'exposed' predict the next brand? For snapshots older than the window: of the brands the narrative reached
    for the first time within the window, how many had been named as exposed."""
    now = now or time.time()
    ticks = session.query(BeliefTick).filter(BeliefTick.ts <= now - window_days * 86400).all()
    named = hit = joined = joined_named = 0
    for t in ticks:
        ids = _ids_into(session, t.belief_id)
        before = {b.lower() for b in json.loads(t.brands or "[]")}
        new = set()
        for br, ts in session.query(BeliefLink.brand, BeliefLink.ts).filter(BeliefLink.belief_id.in_(ids)).all():
            if br and t.ts < ts <= t.ts + window_days * 86400 and br.lower() not in before:
                new.add(br.lower())
        ex = {b.lower() for b in json.loads(t.exposed or "[]")}
        named += len(ex)
        hit += len(ex & new)
        joined += len(new)
        joined_named += len(new & ex)
    return {"snapshots": len(ticks), "exposed_named": named, "exposed_hit": hit,
            "hit_rate": round(hit / named, 3) if named else None, "brands_joined": joined,
            "joined_that_we_named": round(joined_named / joined, 3) if joined else None,
            "note": "Recorded only. 'hit_rate' = share of exposed brands the narrative reached within "
                    f"{window_days} days; 'joined_that_we_named' = share of new brands we had named. Read after a few weeks."}
