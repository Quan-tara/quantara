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

How: once per index reading (about every 30 min), the counting food stories that have not been read yet go to the
AI in batches of BATCH headlines, together with the live narratives. For each headline it answers: carries live
narrative X / starts a new one / carries none (store hours, recipes…). One call does extraction and matching.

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

from sqlalchemy import Column, Float, Integer, String, func

from db.database import Base

BATCH = 20
DAILY_CALLS = 40
MAX_CALLS_PER_RUN = 3
LIVE_DAYS = 30
PROMPT_V = 2          # bump when the prompt changes: everything read with an older prompt is read again (once)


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


_calls = {"day": None, "n": 0}


def enabled():
    return os.getenv("BELIEFS_ON", "1").strip().lower() not in ("0", "false", "off", "no")


def _budget(now):
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if _calls["day"] != day:
        _calls.update(day=day, n=0)
    return DAILY_CALLS - _calls["n"]


_PROMPT = """You map US food & drink news to the economic narratives (in Robert Shiller's sense) that people believe and retell.
A narrative is a belief about how things are, not about one company, that implies what people should do.
Example: name "Greedy price hikes", claim "Food companies use inflation as cover to raise prices more than costs", action "switch to store brands".

Live narratives:
{live}

Headlines:
{heads}

For each headline answer with:
- narrative: the key of the live narrative it carries (e.g. "b3"), or "new" if it carries a narrative not listed, or "none" if it carries none.
  "none" for: store hours, recipes, deals, menu news, plain business news, and ROUTINE recall or outbreak notices that only report
  a product, a pathogen or an allergen. A recall or outbreak carries a narrative only when the headline frames a belief about who is
  to blame or what it says about the system (e.g. "regulators let unsafe meat through", "toddler food is not safe", "big brands hide problems").
  "Food gets recalled" or "food can be contaminated" is NOT a narrative.
- if "new": name (2-4 words), claim (one sentence, about the industry or a kind of company, naming no brand), action (what it tells people to do,
  max 8 words), family (one of: prices, shrinkflation, safety, boycott, workers, change, health, service, other)
- variant: the new twist this headline adds to the narrative (max 10 words), or "" if none
A claim must be something people could argue about, not a neutral fact.
Use a live narrative whenever the belief is the same, even if the brand or the details differ. Two new headlines with the same belief get the same name.
Answer JSON only: {{"items": [{{"id": 1, "narrative": "b3", "variant": ""}}, {{"id": 2, "narrative": "new", "name": "", "claim": "", "action": "", "family": "", "variant": ""}}]}}"""


def _live(session, now):
    """Live narratives for the prompt: seen in the last LIVE_DAYS, most carriers first (max 40)."""
    rows = (session.query(Belief.id, Belief.name, Belief.claim, func.count(BeliefLink.id))
            .outerjoin(BeliefLink, BeliefLink.belief_id == Belief.id)
            .filter(Belief.merged_into.is_(None), Belief.last_ts >= now - LIVE_DAYS * 86400)
            .group_by(Belief.id, Belief.name, Belief.claim).order_by(func.count(BeliefLink.id).desc()).limit(40).all())
    return rows


def _words(t):
    return {w for w in re.findall(r"[a-z]{4,}", (t or "").lower())}


def _same(a, b):
    wa, wb = _words(a), _words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.5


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
    if session.query(BeliefLink.id).filter((BeliefLink.v.is_(None)) | (BeliefLink.v < PROMPT_V)).first():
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
        live = _live(session, now)
        keys = {f"b{b.id}": b.id for b in live}
        prompt = _PROMPT.format(
            live="\n".join(f'{key}: {b.name} — {b.claim}' for key, b in zip(keys, live)) or "(none yet)",
            heads="\n".join(f'{i + 1}. [{r.get("company") or "?"}] {r["title"][:200]}' for i, r in enumerate(batch)))
        _calls["n"] += 1
        try:
            res = ask(prompt, max_tokens=150 + 70 * len(batch))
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
        fresh = []                                   # new narratives made in this batch: [(Belief, name, claim)]
        for i, r in enumerate(batch):
            x = items.get(i + 1)
            if not isinstance(x, dict):
                continue
            nk = str(x.get("narrative") or "").strip().lower()
            bid = None
            if nk in keys:
                bid = keys[nk]
            elif nk == "new" and (x.get("claim") or "").strip():
                name, claim = str(x.get("name") or "").strip()[:60], str(x.get("claim")).strip()[:240]
                twin = next((b for b, nm, cl in fresh if nm.lower() == name.lower() or _same(cl, claim)), None)
                if twin is None:
                    fam = str(x.get("family") or "").strip().lower()
                    twin = Belief(name=name or claim[:40], claim=claim, action=str(x.get("action") or "").strip()[:140] or None,
                                  family=fam if fam in FAMILIES else "other", first_ts=now, last_ts=now)
                    session.add(twin)
                    session.flush()
                    fresh.append((twin, name, claim))
                bid = twin.id
            if bid:
                b_ = session.query(Belief).filter(Belief.id == bid).first()
                ts_ = float(r.get("ts") or now)
                b_.last_ts, b_.first_ts = max(b_.last_ts, ts_), min(b_.first_ts, ts_)
            ts = float(r.get("ts") or now)
            session.add(BeliefLink(sid=str(r["sid"])[:16], belief_id=bid, ts=ts, brand=(r.get("company") or "")[:80] or None,
                                   title=r["title"][:240], weight=round(float(r.get("weighted") or 0), 2),
                                   variant=(str(x.get("variant") or "").strip()[:140] or None), v=PROMPT_V))
            done += 1
        session.flush()
    if done:
        session.commit()
        print(f"💭 narratives: {done} stor{'y' if done == 1 else 'ies'} read")
    try:
        tick(session, now, ask)
    except Exception as e:
        session.rollback()
        print(f"⚠️ narrative epidemic: {e}")
    return done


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
    bs = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.last_ts >= now - days * 86400).all()
    out = [_summary(session, b, now) for b in bs]
    out.sort(key=lambda x: (-x["last_3d"], -x["stories"]))
    read = session.query(func.count(BeliefLink.id)).scalar() or 0
    none = session.query(func.count(BeliefLink.id)).filter(BeliefLink.belief_id.is_(None)).scalar() or 0
    return {"narratives": out, "stories_read": read, "carry_none": none, "on": enabled(),
            "calls_today": _calls["n"] if _calls["day"] == time.strftime("%Y-%m-%d", time.gmtime(now)) else 0}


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
    session.commit()
    return {"merged": a.id, "into": b.id}


def detach(session, sid):
    """A story does not carry its narrative: it is marked as carrying none and not read again."""
    l = session.query(BeliefLink).filter(BeliefLink.sid == sid[:16]).first()
    if not l:
        raise LookupError("Story not read yet")
    l.belief_id, l.variant = None, None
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

1. Which of them are the SAME belief told twice (same claim, maybe different words or examples)? Only pairs you are sure about.
2. For each narrative, which brands from this list are most exposed — the most likely next targets of the same belief — and are not
   carriers yet? Pick 0 to 4, only brands where the belief really fits their business (a grocery-price belief fits grocers, not burger chains).
   Brands: {brands}
Answer JSON only: {{"same": [[id, id]], "exposed": {{"id": ["Brand", "Brand"]}}}}"""


def consolidate(session, now, ask=None):
    """One AI call per snapshot: merge narratives that are the same belief, and name the exposed brands for each.
    Returns {belief id: [exposed brands]} or None (AI unavailable / over budget → the theme-based fallback is used)."""
    if _budget(now) <= 0:
        return None
    live = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.last_ts >= now - 30 * 86400).all()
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
    ids = {b.id for b in live}
    for pair in res.get("same") or []:
        try:
            a, c = int(pair[0]), int(pair[1])
        except Exception:
            continue
        if a in ids and c in ids and a != c:
            big, small = (a, c) if summ[a]["stories"] >= summ[c]["stories"] else (c, a)
            try:
                merge(session, small, big)
                print(f"💭 narratives: merged #{small} into #{big} (same belief)")
            except (LookupError, ValueError):
                pass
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
    for b in session.query(Belief).filter(Belief.merged_into.is_(None), Belief.last_ts >= now - 14 * 86400).all():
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
