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
DAILY_CALLS = 150     # 6 Dec 2026: was 40 — re-reading every story after a prompt change ran out of calls mid-evening
MAX_CALLS_PER_RUN = 3
LIVE_DAYS = 30
DORMANT_DAYS = 400    # quiet narratives a returning belief can still find (engine/narrative_archive)
PROMPT_V = 6          # 3 = extracted + assigned by meaning (6 Dec 2026); 4 = + stance: spreads or corrects the belief;
                      # 5 = + is it about the US at all (an English-language Turkish story about bag fees sat in a narrative)
                      # 6 = + is it about food & drink at all (Spotify, sports betting and the Fed had narratives), and the
                      #     food or drink company it is about, read by the AI (12 Dec 2026: word matching tagged a senator's
                      #     letter "Post", a wine bar "Nestlé", and "House", "Drugstore" as brands)
REREAD_BATCHES_RUN = 3   # older stories read again per run (each batch one AI call, within the day's budget)
REREAD_DAYS = 45      # stories read with an older prompt in this window are read once more with the current one
REREAD_KEEP = 10      # …only while at least this many of the day's AI calls are left for new stories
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
    url       = Column(String(400), nullable=True)
    us        = Column(Integer, nullable=True)      # 1 = about the US, 0 = another country (no narrative), None = not asked yet  # the article (6 Dec 2026: a story that was never listed still links to it)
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
- us: true if the story is about the United States — a US company, US shoppers, a US place, US prices or US rules; false if
  it is about another country (Turkey, the UK, Finland, India…), even when written in English. A story with us false carries
  no narrative.
- food: true if the story is about food or drink — a food, drink, grocery, restaurant or food-delivery company, food
  prices, food safety, food workers, farming that feeds people, or rules on what people eat and drink; false for anything
  else (music, tech, sports, health care, drinking water, interest rates, politics with no food in it…). A story with food
  false carries no narrative.
- brand: the food or drink company or brand the story is about, in its short common name ("Roscoe's", "McDonald's",
  "Uncrustables"), or null if the story is not about one company. Never a news outlet, a place, a person, a government body or
  a word that only looks like a brand.
- carries: false for store hours, recipes, deals, menu news, plain business news, and ROUTINE recall or outbreak notices that only
  report a product, a pathogen or an allergen. A recall or outbreak carries a narrative only when the headline frames a belief about
  who is to blame or what it says about the system (e.g. "regulators let unsafe meat through", "big brands hide problems").
- if carries is true:
  belief: one sentence, the belief as people would retell it, about the industry or a kind of company, naming NO brand.
          Something people could argue about, not a neutral fact. Write it in general words, so that headlines with the same belief
          get nearly the same sentence.
  name: the belief as ordinary people would say it — a short plain sentence, max 9 words and under 60 characters, no jargon,
        no brand (e.g. "Companies charge you more when you have no choice"); action: what it tells people to do (max 8 words);
  family: one of prices, shrinkflation, safety, boycott, workers, change, health, service, other;
  variant: the new twist this headline adds (max 10 words), or "".
  stance: "spreads" if the headline tells or supports the belief; "corrects" if it debunks, fact-checks, disproves or denies it
          (then belief is the claim being corrected, written as its believers retell it — NOT "people spread false claims").
Answer JSON only: {{"items": [{{"id": 1, "us": true, "food": true, "brand": "Wendy's", "carries": true, "belief": "", "name": "", "action": "", "family": "", "variant": "", "stance": "spreads"}}, {{"id": 2, "us": true, "food": true, "brand": null, "carries": false}}, {{"id": 3, "us": false, "food": true, "brand": null, "carries": false}}]}}"""


def _brand_of(x, fallback=None):
    """The AI's brand for the story (None when it says none); the old guess only when the AI gave no answer at all."""
    if "brand" not in x:
        return fallback
    b = x.get("brand")
    b = str(b).strip().replace("’", "'")[:80] if b else ""
    return None if not b or b.lower() in ("null", "none", "n/a") else b


HISTORY_DAYS = 14         # stories of the past readings that were never read (or were lost) are read too
HISTORY_MAX = 400         # at most this many of them, the strongest first
_hist_rows = {"ts": 0.0, "rows": []}


def _history_rows(session, now):
    """7 Dec 2026: every story of the past HISTORY_DAYS (from the stored readings of every arena, one every ~3 hours),
    so a story that was never read — or whose reading was lost — is read again instead of disappearing from its
    narrative. Cached for an hour."""
    if now - _hist_rows["ts"] < 3600:
        return _hist_rows["rows"]
    import sqlalchemy as sa
    best = {}
    t0 = now - HISTORY_DAYS * 86400

    def take(stories):
        for x in stories or []:
            sid, sc = x.get("sid"), x.get("score") or 0
            if sid and x.get("title") and sc > 0 and sc >= (best.get(sid) or {}).get("weighted", 0):
                best[sid] = {"sid": sid, "title": x["title"], "weighted": round(sc, 1), "company": x.get("company"),
                             "url": x.get("url"), "ts": x.get("first_seen") or x.get("ts")}
    try:
        # the food-safety readings (index_ticks) …
        ids = [r[0] for r in session.execute(sa.text("SELECT id FROM index_ticks WHERE ts >= :t AND headlines LIKE :p ORDER BY ts"),
                                             {"t": t0, "p": '%"story_index"%'}).fetchall()]
        for i in sorted(set(ids[::12] + ids[-1:])):
            h = (session.execute(sa.text("SELECT headlines FROM index_ticks WHERE id = :i"), {"i": i}).fetchone() or (None,))[0]
            take(((json.loads(h) or {}).get("story_index") or []) if h else [])
        # … and the brand and everyday readings (arena_readings: where the Target, Subway, Kroger stories live)
        for (arena,) in session.execute(sa.text("SELECT DISTINCT arena FROM arena_readings")).fetchall():
            ids = [r[0] for r in session.execute(sa.text("SELECT id FROM arena_readings WHERE arena = :a AND ts >= :t ORDER BY ts"),
                                                 {"a": arena, "t": t0}).fetchall()]
            for i in sorted(set(ids[::12] + ids[-1:])):
                h = (session.execute(sa.text("SELECT story_index FROM arena_readings WHERE id = :i"), {"i": i}).fetchone() or (None,))[0]
                take(json.loads(h) if h else [])
    except Exception as e:
        session.rollback()
        print(f"⚠️ narratives: past readings not loaded ({e})")
    _hist_rows.update(ts=now, rows=sorted(best.values(), key=lambda r: -r["weighted"])[:HISTORY_MAX])
    return _hist_rows["rows"]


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
    rows = [r for r in rows or [] if r.get("sid") and r.get("title") and (r.get("weighted") or 0) > 0]
    rows = rows + _history_rows(session, now)
    try:
        rows = rows + _listed_rows(session)
    except Exception as e:
        print(f"⚠️ beliefs listed: {e}")
    if not rows:
        return 0
    uniq = {}
    for r in rows:
        uniq.setdefault(str(r["sid"])[:16], r)
    seen = {s for (s,) in session.query(BeliefLink.sid).filter(BeliefLink.sid.in_(list(uniq))).all()}
    # listed stories first (players see them), then the heaviest index stories
    todo = sorted([r for s, r in uniq.items() if s not in seen], key=lambda r: (not r.get("listed"), -(r.get("weighted") or 0)))
    if not todo:
        try:
            assign(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ narrative matching: {e}")
        try:
            reread(session, now, ask)
        except Exception as e:
            session.rollback()
            print(f"⚠️ narrative re-read: {e}")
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
        prompt = _PROMPT.format(heads="\n".join(f'{i + 1}. {r["title"][:200]}' for i, r in enumerate(batch)))
        _calls["n"] += 1
        try:
            res = ask(prompt, max_tokens=150 + 120 * len(batch))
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
            ext = _extract_of(x, FAMILIES)
            belief = json.loads(ext)["belief"] if ext else ""
            session.add(BeliefLink(sid=str(r["sid"])[:16], belief_id=None, ts=float(r.get("ts") or now),
                                   brand=_brand_of(x, (r.get("company") or "").replace("’", "'")[:80] or None), title=r["title"][:240],
                                   weight=round(float(r.get("weighted") or 0), 2),
                                   variant=(str(x.get("variant") or "").strip()[:140] or None) if belief else None,
                                   v=PROMPT_V, extract=ext, assigned=None if ext else 1, url=(r.get("url") or "")[:400] or None,
                                   us=0 if x.get("us") is False else 1))
            done += 1
        session.flush()
    if done:
        session.commit()
        print(f"💭 narratives: {done} stor{'y' if done == 1 else 'ies'} read")
    try:
        n_as = assign(session, now)
        if n_as:
            print(f"💭 narratives: {n_as} stor{'y' if n_as == 1 else 'ies'} matched by meaning")
        if n_as >= BATCH:                          # many at once (e.g. past stories read back): group all together again
            from engine.belief_space import regroup
            regroup(session, now, force=True)
            session.commit()
    except Exception as e:
        session.rollback()
        print(f"⚠️ narrative matching: {e}")
    try:
        reread(session, now, ask)
    except Exception as e:
        session.rollback()
        print(f"⚠️ narrative re-read: {e}")
    try:
        tick(session, now, ask)
    except Exception as e:
        session.rollback()
        print(f"⚠️ narrative epidemic: {e}")
    return done


def _extract_of(x, families):
    """The AI's item → the stored extract (JSON) or None when the headline carries no belief."""
    if x.get("us") is False:
        return None                                   # not about the US: no narrative here
    if x.get("food") is False:
        return None                                   # not about food & drink: no narrative here
    belief = str(x.get("belief") or "").strip()[:240] if x.get("carries") else ""
    if not belief:
        return None
    fam = str(x.get("family") or "").strip().lower()
    return json.dumps({"belief": belief, "name": str(x.get("name") or "").strip()[:60] or belief[:40],
                       "action": str(x.get("action") or "").strip()[:140] or None,
                       "family": fam if fam in families else "other",
                       "stance": "corrects" if str(x.get("stance") or "").lower().startswith("correct") else "spreads"})


def _corrects(link):
    try:
        return bool(link.extract) and json.loads(link.extract).get("stance") == "corrects"
    except Exception:
        return False


_reread = {"last": None}


def reread_status(session, now=None):
    now = now or time.time()
    left = session.query(BeliefLink.id).filter((BeliefLink.v.is_(None)) | (BeliefLink.v < PROMPT_V),
                                               BeliefLink.ts >= now - REREAD_DAYS * 86400).count()
    calls = _calls["n"] if _calls["day"] == time.strftime("%Y-%m-%d", time.gmtime(now)) else 0
    waiting = left and DAILY_CALLS - calls < REREAD_KEEP
    return {"older_stories_left": left, "ai_calls_today": calls, "of": DAILY_CALLS,
            "last_problem": _reread["last"] or ("waiting for tomorrow's AI calls (the day's share is used up)" if waiting else None)}


def reread(session, now=None, ask=None):
    """Stories read with an older prompt (REREAD_DAYS, newest first, one batch per run while the day's budget allows) are
    read once more with the current one:
      prompt 2 (narratives matched by the AI, no belief sentence kept): their belief sentence is read, so they can be
        grouped by MEANING like every new story — until then they sat in their narrative without one, outside the space;
      prompt 3: their stance — a story that CORRECTS a belief leaves the narrative and is recorded as a correction
        against it (engine/impact, Shiller #5).
    After a batch the narratives are grouped again by meaning (same ids where most stories stay). → how many were read."""
    now = now or time.time()
    if ask is None:
        from engine.narratives import ask_json as ask
    from engine.storydna import FAMILIES
    moved = changed = foreign = read = 0
    for _ in range(REREAD_BATCHES_RUN):
        if _budget(now) < REREAD_KEEP:
            break
        batch = (session.query(BeliefLink).filter((BeliefLink.v.is_(None)) | (BeliefLink.v < PROMPT_V),
                                                  BeliefLink.ts >= now - REREAD_DAYS * 86400)
                 .order_by(BeliefLink.ts.desc()).limit(BATCH).all())
        if not batch:
            break
        _calls["n"] += 1
        try:
            res = ask(_PROMPT.format(heads="\n".join(f'{i + 1}. {(l.title or "")[:200]}' for i, l in enumerate(batch))),
                      max_tokens=150 + 120 * len(batch))
        except Exception:
            res = None
        items = {}
        for x in (res or {}).get("items") or []:
            try:
                items[int(x.get("id"))] = x
            except Exception:
                continue
        if not items:
            try:
                from engine.narratives import _ask_state
                _reread["last"] = f"the AI gave no usable answer ({_ask_state.get('last_error') or '?'}) — tried again next run"
            except Exception:
                pass
            break
        _reread["last"] = None
        for i, l in enumerate(batch):
            x = items.get(i + 1)
            if not isinstance(x, dict):
                continue
            read += 1
            old_v, l.v = l.v, PROMPT_V
            l.us = 0 if x.get("us") is False else 1
            l.brand = _brand_of(x, l.brand)
            ext = _extract_of(x, FAMILIES)
            if not l.us or x.get("food") is False:           # another country, or not food & drink: out of every narrative
                if l.belief_id is not None or l.extract:
                    foreign += 1
                l.extract, l.belief_id, l.assigned, l.sim = None, None, 1, None
            elif ext and json.loads(ext)["stance"] == "corrects":
                l.extract, l.belief_id, l.assigned, l.sim = ext, None, None, None    # placed again by assign(), as a correction
                moved += 1
            elif (old_v or 0) < 3:                          # no belief sentence before: take the one just read
                if ext:
                    l.extract = ext
                    l.variant = l.variant or (str(x.get("variant") or "").strip()[:140] or None)
                    if l.belief_id is None:
                        l.assigned = None                      # read as carrying none before: placed by meaning now
                else:
                    l.extract, l.belief_id, l.assigned = None, None, 1      # carries no belief after all
                changed += 1
        session.commit()
    if foreign:
        print(f"💭 narratives: {foreign} stor{'y' if foreign == 1 else 'ies'} about another country or not about food taken out")
    if moved:
        print(f"💭 narratives: {moved} stor{'y' if moved == 1 else 'ies'} turned out to correct a belief, not spread it")
    if changed:
        print(f"💭 narratives: {changed} older stor{'y' if changed == 1 else 'ies'} read for their belief sentence")
    if moved or changed or foreign:
        try:
            from engine.belief_space import regroup, measure_mu
            assign(session, now)
            measure_mu(session)
            session.flush()
            regroup(session, now, force=True)            # by meaning, same ids where most stories stay; empty ones retire
        except Exception as e:
            session.rollback()
            print(f"⚠️ narratives regroup after re-read: {e}")
    return read


def place_corrections(session, now=None, links=None):
    """Corrections (stance "corrects") are not members of a narrative: each is placed against the nearest narrative by
    meaning (within the join line) and recorded there as a correction (engine/impact.ResponseEvent)."""
    from engine import belief_space as BS
    from engine.embed import embed
    from engine.impact import ResponseEvent
    now = now or time.time()
    if links is None:
        links = [l for l in session.query(BeliefLink).filter(BeliefLink.extract.isnot(None), BeliefLink.belief_id.is_(None),
                                                             BeliefLink.ts >= now - LIVE_DAYS * 86400).all() if _corrects(l)]
    if not links:
        return 0
    j, _, _ = BS.line(session)
    m = BS.mu(session)
    live = [(b, _vec(b)) for b in session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None),
                                                               Belief.centroid.isnot(None)).all()]
    sents = {l.id: json.loads(l.extract)["belief"] for l in links}
    vec = embed(session, list(set(sents.values())))
    n = 0
    for l in links:
        v = vec.get(sents[l.id])
        if v is None:
            continue                                   # not embedded yet: next run
        v = BS.centre(v, m)
        best, sim = None, -1.0
        for b, c in live:
            x = BS.sim(v, c)
            if x > sim:
                best, sim = b, x
        target = best.id if best is not None and sim >= j else None
        l.belief_id, l.assigned, l.sim = None, 1, round(sim, 4) if best is not None else None
        ev = session.get(ResponseEvent, l.sid)
        if ev is None:
            session.add(ResponseEvent(sid=l.sid, belief_id=target, brand=l.brand, kind="correction", strategy=None,
                                      title=(l.title or "")[:240], ts=l.ts))
        elif ev.belief_id != target:
            ev.belief_id, ev.before7, ev.after7 = target, None, None     # measured again against the right narrative
        n += 1
    session.flush()
    return n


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
    corr = [l for l in waiting if _corrects(l)]
    if corr:
        place_corrections(session, now, corr)
        waiting = [l for l in waiting if l.assigned is None]
    if not waiting:
        session.commit()
        return len(corr)
    join, _ = thresholds(session)
    m_ = BS.mu(session)
    live = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - LIVE_DAYS * 86400).all()
    _seed_centroids(session, live)
    # 12 Dec 2026: narratives that went quiet (up to DORMANT_DAYS) are candidates too — a belief that comes back joins its
    # old self (its life and earlier spells stay with it, engine/narrative_archive) instead of starting over as a new one
    dormant = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.centroid.isnot(None),
                                           Belief.last_ts < now - LIVE_DAYS * 86400,
                                           Belief.last_ts >= now - DORMANT_DAYS * 86400).all()
    cands = [(b, _vec(b)) for b in live + dormant if b.centroid]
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


def bkey(name):
    """One key per brand however it is written: "McDonald’s", "McDonald's", "mcdonalds" → "mcdonald's"."""
    k = (name or "").lower().replace("’", "'").replace("‘", "'").strip()
    if not k:
        return ""
    try:
        from engine.reality import brand_key
        return brand_key(k) or k
    except Exception:
        return k


def _summary(session, b, now, links=None):
    ids = _ids_into(session, b.id)
    links = links if links is not None else session.query(BeliefLink.sid, BeliefLink.ts, BeliefLink.brand, BeliefLink.title,
                                                          BeliefLink.variant, BeliefLink.weight) \
        .filter(BeliefLink.belief_id.in_(ids)).order_by(BeliefLink.ts.desc()).all()
    links = _dedupe(links)
    d3 = sum(1 for l in links if l.ts >= now - 3 * 86400)
    p3 = sum(1 for l in links if now - 6 * 86400 <= l.ts < now - 3 * 86400)
    order, spell, brandless = [], {}, 0
    for l in links:
        bn = (l.brand or "").replace("’", "'").strip()      # the brand the AI read from the story (prompt 6), or none
        if not bn:
            brandless += 1
            continue
        k = bkey(bn)
        if k not in spell:
            order.append(k)
            spell[k] = {}
        spell[k][bn] = spell[k].get(bn, 0) + 1
    # each brand once, written the way it is written most (a properly capitalised spelling wins over a lower-case one)
    brands = [_display(max(spell[k], key=lambda w: (w != w.lower(), spell[k][w]))) for k in order]
    days = [0] * 14
    for l in links:
        k = int((now - l.ts) // 86400)
        if 0 <= k < 14:
            days[13 - k] += 1
    from engine.storydna import FAMILIES
    return {"id": b.id, "name": b.name, "claim": b.claim, "action": b.action, "family": b.family,
            "family_label": FAMILIES.get(b.family, b.family), "first_ts": b.first_ts, "last_ts": b.last_ts,
            "stories": len(links), "brands": brands[:20], "brand_count": len(brands),
            # separate places it showed up: each brand once, each story without a brand on its own (two outlets
            # reporting one Denny's settlement are one place, not two)
            "places": len(brands) + brandless,
            "last_3d": d3, "prev_3d": p3, "trend": "new" if b.first_ts >= now - 3 * 86400 else
            ("growing" if d3 > p3 * 1.3 and d3 >= 2 else "fading" if d3 < p3 * 0.7 else "steady"),
            "per_day_14d": days, "epidemic": (ep := epidemic(days, (now - b.first_ts) / 86400)),
            "life_curve": life_curve([l.ts for l in links], now, b.first_ts, ep.get("phase")), "life": _life(session, ids), "emotion": _emotion(session, ids),
            "celebrity": _celeb(session, ids),
            "exposed": (latest_tick(session, b.id) or {}).get("exposed", []) if exposure_proven(session, now) else [],
            "exposed_guess": (latest_tick(session, b.id) or {}).get("exposed", []),     # recorded, tested, not shown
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


MIN_PLACES = 2


def board_live(session, now=None, days=14, max_n=12):
    """Narratives for the board (framework step 2): the live ones, most active first, each with the sids of its stories
    that are on the board now, so the page can nest their bets under it. Read-only: nothing here changes bets or scores.
    6 Dec 2026: a narrative is bigger than one company — it is shown only once it showed up in MIN_PLACES places (two
    brands, or a brand and a story without one).
    13 Dec 2026: stories live inside their narrative — a narrative with one brand so far is shown too when one of its
    stories is on the board (flagged one_brand), and every narrative holding a listed story is on the board. Listed stories
    not read yet are listed as waiting; those that carry no narrative go to the checks page (stories_without_narrative)."""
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
        if x["places"] < MIN_PLACES and not by_b.get(b.id):
            continue
        ep = x["epidemic"]
        out.append({k: x[k] for k in ("id", "name", "claim", "action", "family_label", "stories", "last_3d", "prev_3d",
                                      "trend", "brands", "brand_count", "places", "exposed", "per_day_14d")}
                   | {"phase": ep.get("phase"), "r": ep.get("r"), "reliable": ep.get("reliable"), "doubling_days": ep.get("doubling_days"),
                      "half_life_days": ep.get("half_life_days"), "listed_sids": by_b.get(b.id, []),
                      "one_brand": x["places"] < MIN_PLACES,
                      "emotion": (x.get("emotion") or {}).get("now") if isinstance(x.get("emotion"), dict) else None,
                      "latest": x["carriers"][:3]})
    try:                                  # 12 Dec 2026: the wider wave each narrative travels in (engine/constellations)
        from engine.constellations import current as _k
        kc = _k(session, now)
        gby = {g["key"]: g for g in kc["groups"]}
        for n in out:
            g = gby.get(kc["of"].get(n["id"]))
            n["wave"] = ({"key": g["key"], "name": g["name"], "trend": g["trend"], "others": len(g["members"]) - 1}
                         if g else None)
    except Exception as e:
        session.rollback()
        print(f"⚠️ board waves: {e}")
    rank = {"spreading": 0, "steady": 1, "fading": 2, "dormant": 3}
    out.sort(key=lambda n: (not n["listed_sids"], n["one_brand"], rank.get(n["phase"], 4), -n["last_3d"], -n["stories"]))
    keep = max(max_n, sum(1 for n in out if n["listed_sids"]))       # a narrative with a story on the board is always shown
    shown, rest = out[:keep], out[keep:]
    _voice(session, shown)
    placed = {sid for n in shown for sid in n["listed_sids"]}
    waiting = sorted(sid for sid in listed - placed if story_state(session, sid) == "waiting")
    return {"narratives": shown, "now": now, "more": len(rest), "waiting_sids": waiting,
            "more_list": [{"id": n["id"], "name": n.get("belief_line") or n.get("headline") or n["name"], "stories": n["stories"]} for n in rest[:40]]}


def story_state(session, sid):
    """"narrative" (carries one), "none" (read: carries no narrative, or not about US food) or "waiting" (not read yet)."""
    l = session.query(BeliefLink.belief_id, BeliefLink.assigned, BeliefLink.us).filter(BeliefLink.sid == sid).first()
    if l is None:
        return "waiting"
    if l.belief_id is not None:
        return "narrative"
    return "waiting" if l.assigned is None and l.us is None else "none"


def story_outcome(snap, status):
    """How a story on the board ended, in plain words (None while it is live)."""
    if status == "LISTED":
        return None
    if status == "DELISTED":
        return "removed, stakes returned"
    b = (snap or {}).get("bet") or {}
    if b.get("kind") == "tip":
        return ("went viral" if b.get("viral") else "tipped") if b.get("tipped") else ("blew over" if b.get("viral") else "faded")
    if b.get("kind") == "cave":
        return "the brand backed down" if b.get("caved") else "the brand did not back down"
    if b.get("kind") == "outlets":
        return "reached its outlets" if (b.get("final_outlets") or 0) >= (b.get("target") or 10 ** 9) else "did not reach its outlets"
    return "closed"


def stories_without_narrative(session, now=None, days=14):
    """For the checks page: stories on the board now or closed in the last days that carry no narrative (or are not
    read yet), with how each ended."""
    from db.models import Narrative
    now = now or time.time()
    out = []
    for n in session.query(Narrative).filter(Narrative.status.in_(["LISTED", "CLOSED", "DELISTED"]),
                                             (Narrative.status == "LISTED") | (Narrative.closed_at >= now - days * 86400)).all():
        st = story_state(session, n.sid)
        if st == "narrative":
            continue
        snap = json.loads(n.snapshot or "{}")
        out.append({"sid": n.sid, "title": n.title, "status": n.status, "state": st, "listed_at": n.listed_at,
                    "closed_at": n.closed_at, "outcome": story_outcome(snap, n.status),
                    "viral": bool((snap.get("bet") or {}).get("viral"))})
    out.sort(key=lambda x: (x["status"] != "LISTED", -(x["closed_at"] or x["listed_at"] or 0)))
    return out


def _voice(session, rows):
    """What people see (engine/narrative_voice): headline, what's new, one real post. Missing until written."""
    try:
        from engine.narrative_voice import for_ids
        v = for_ids(session, [r["id"] for r in rows])
    except Exception:
        v = {}
    for r in rows:
        r.update(v.get(r["id"]) or {"headline": None, "new": None, "quote": None, "belief_line": None, "ask": None, "case": None})
        try:                                            # the players' view (engine/crowd_heat): shown as theirs, recorded
            from engine.crowd_heat import heat_now, label
            r["crowd"] = label(heat_now(session, r["id"]))
        except Exception:
            r["crowd"] = None


def detail(session, bid, now=None):
    """Everything the narrative page shows: the summary, its stories, and the narratives linked to it."""
    now = now or time.time()
    b = _resolve(session, int(bid))
    if not b:
        raise LookupError("Narrative not found")
    x = _summary(session, b, now)
    try:                                             # 12 Dec 2026: its life over time (engine/narrative_archive)
        from engine.narrative_archive import for_belief as _life
        x["history"] = _life(session, b.id, asked=int(bid))
    except Exception as e:
        session.rollback()
        x["history"] = None
        print(f"⚠️ narrative life for {b.id}: {e}")
    ids = _ids_into(session, b.id)
    links = _dedupe(session.query(BeliefLink.sid, BeliefLink.ts, BeliefLink.brand, BeliefLink.title, BeliefLink.variant,
                                  BeliefLink.weight).filter(BeliefLink.belief_id.in_(ids)).order_by(BeliefLink.ts.desc()).all())
    from db.models import Narrative
    sids = [l.sid for l in links[:60]]
    status, ended = {}, {}
    for sid, st, snap in (session.query(Narrative.sid, Narrative.status, Narrative.snapshot)
                          .filter(Narrative.sid.in_(sids)).all() if sids else []):
        status[sid] = st
        try:
            ended[sid] = story_outcome(json.loads(snap or "{}"), st)
        except Exception:
            ended[sid] = None
    # 13 Dec 2026: the narrative's stories, live and finished, with how each one on the board ended
    x["carriers"] = [{"sid": l.sid, "title": l.title, "brand": l.brand, "ts": l.ts, "variant": l.variant,
                      "status": status.get(l.sid), "outcome": ended.get(l.sid)} for l in links[:60]]
    try:                                             # 13 Dec 2026: how far it has reached, and how fast (engine/reach)
        from engine.reach import curve as _reach
        # facts only (reach, fastest burst, the last 3 days); the page's phase badge stays the one reading of "now"
        x["reach_curve"] = _reach(session, [(l.sid, l.ts) for l in links], b.first_ts, now)
    except Exception as e:
        session.rollback()
        x["reach_curve"] = None
        print(f"⚠️ narrative reach for {b.id}: {e}")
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
    try:                                             # 12 Dec 2026: the constellation it travels in (engine/constellations)
        from engine.constellations import for_belief as _k
        x["constellation"] = _k(session, b.id, now)
    except Exception as e:
        session.rollback()
        x["constellation"] = None
        print(f"⚠️ constellation for {b.id}: {e}")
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
    _voice(session, [x])
    return x


def story_card(session, sid):
    """A story read for its narrative but never listed (or no longer in the news): what it was, where to read it, and
    the narrative it carries. None when we never read it."""
    l = session.query(BeliefLink).filter(BeliefLink.sid == sid).first()
    if not l:
        return None
    url = l.url
    if not url:
        try:
            from db.models import Narrative
            url = session.query(Narrative.url).filter(Narrative.sid == sid).scalar()
        except Exception:
            url = None
    b = _resolve(session, l.belief_id) if l.belief_id else None
    return {"sid": sid, "title": l.title, "brand": l.brand, "ts": l.ts, "url": url,
            "narrative": {"id": b.id, "name": b.name} if b else None}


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
# (half-life), whether it jumps to new brands, and which brands are EXPOSED (brands that similar beliefs reached before, not hit yet).
# Every TICK_EVERY_S a snapshot per live narrative is stored, so after 5 Dec we can test whether "exposed" really
# predicted the next brand (report()). Nothing here changes listing, bets, prices or the index.
import math

TICK_EVERY_S = 6 * 3600
EXPOSED_N = 6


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
    exposed     = Column(String(600), nullable=True)      # JSON list: brands similar beliefs reached before, not hit yet


EPI_MIN_AGE_D = 6        # R compares the last 3 days with the 3 before: a narrative younger than 6 days has no "before"
EPI_MIN_STORIES = 4      # …and 1–3 stories in those 6 days are noise
EPI_SHRINK = 6           # growth from few stories is pulled towards 0: × n / (n + EPI_SHRINK), n = stories in the last 7 days


def life_curve(tss, now=None, first_ts=None, phase=None):
    """13 Dec 2026 — the narrative's whole life as one curve (Shiller #1): stories per day from its first story to today
    (per week once it is older than 90 days), with its peak, how fast it rose and faded, and its returns (Shiller #6:
    a narrative that went quiet for 7+ days and came back with 2+ stories within 3 days). → dict or None."""
    now = now or time.time()
    if not tss:
        return None
    day0 = math.floor(min(tss + ([first_ts] if first_ts else [])) / 86400)
    today = math.floor(now / 86400)
    n_days = today - day0 + 1
    daily = [0] * n_days
    for t in tss:
        k = math.floor(t / 86400) - day0
        if 0 <= k < n_days:
            daily[k] += 1
    unit = "day" if n_days <= 90 else "week"
    step = 1 if unit == "day" else 7
    if step == 1:
        counts, starts = daily, [(day0 + i) * 86400 for i in range(n_days)]
    else:                                   # weeks counted back from today, so the last bar is the current week
        off = n_days % 7
        counts = ([sum(daily[:off])] if off else []) + [sum(daily[i:i + 7]) for i in range(off, n_days, 7)]
        starts = ([day0 * 86400] if off else []) + [(day0 + i) * 86400 for i in range(off, n_days, 7)]
    pk = max(range(len(counts)), key=lambda i: counts[i])
    # rise and fall on the daily series, smoothed over 3 days
    sm = [sum(daily[max(0, i - 1):i + 2]) / len(daily[max(0, i - 1):i + 2]) for i in range(n_days)]
    pd = max(range(n_days), key=lambda i: sm[i])
    half = None
    for i in range(pd + 1, n_days):
        if sm[i] <= sm[pd] / 2:
            half = i - pd
            break
    returns, quiet = [], 0
    for i in range(n_days):
        if daily[i] == 0:
            quiet += 1
            continue
        if quiet >= 7 and i > 0 and sum(daily[i:i + 3]) >= 2:
            returns.append((day0 + i) * 86400)
        quiet = 0
    last7, prev7 = sum(daily[-7:]), sum(daily[-14:-7])
    # a peak counts only when it clearly stands out: its 3-day level at least twice the narrative's usual level
    span = sm[next(i for i in range(n_days) if daily[i]):]
    usual = sorted(span)[len(span) // 2] if span else 0
    clear = daily[pd] >= 3 and sm[pd] >= 2 * max(usual, 0.34)
    if n_days <= 7:
        now_is = "new"
    elif last7 == 0:
        now_is = "quiet"
    elif clear and pd >= n_days - 7 and last7 >= 3:
        now_is = "at its peak"
    elif last7 >= 3 and last7 >= prev7 * 1.5 and last7 - prev7 >= 2:
        now_is = "rising again" if returns else "rising"
    elif prev7 >= 3 and last7 <= prev7 * 0.6:
        now_is = "fading"
    else:
        now_is = "steady"
    if phase:                       # one voice on the page: "now" is the same reading as the board's (epidemic phase)
        now_is = {"spreading": "spreading again" if returns and n_days > 14 else "spreading", "fading": "fading",
                  "steady": "steady", "dormant": "quiet", "new": "new"}.get(phase, now_is)
    fmt = lambda t: time.strftime("%-d %b", time.gmtime(t))
    parts = [f"Started {fmt(day0 * 86400)}."]
    if n_days > 1 and clear:
        rise = "Peaked on its first day" if pd == 0 else f"Rose for {pd} day{'s' if pd != 1 else ''} to its peak"
        parts.append(f"{rise} around {fmt((day0 + pd) * 86400)}"
                     + (f", then halved in about {half} day{'s' if half != 1 else ''}." if half else
                        ", and has not halved since." if pd < n_days - 1 else "."))
    elif n_days > 7:
        wk = sum(daily) / (n_days / 7)
        parts.append(f"No single peak: about {wk:.0f} stor{'y' if round(wk) == 1 else 'ies'} a week since it started.")
    if returns:
        parts.append(f"Came back {len(returns)} time{'s' if len(returns) != 1 else ''} after going quiet for a week or more"
                     f" (last: {fmt(returns[-1])}).")
    parts.append(f"Now: {now_is}.")
    return {"unit": unit, "counts": counts, "starts": starts, "peak_i": pk if clear else None, "peak": counts[pk],
            "days_alive": n_days, "rise_days": pd if clear else None, "half_life_days": half if clear else None,
            "returns": returns,
            "returns_i": [next((j for j in range(len(starts)) if starts[j] <= r < starts[j] + step * 86400), None)
                          for r in returns],
            "now": now_is, "reading": " ".join(parts), "stories": len(tss)}


def epidemic(per_day, age_days=None):
    """per_day: carriers per day, oldest first (14 values); age_days: how long the narrative has existed.
    Growth per day from a log-linear fit over the last 7 days (pulled towards 0 when the stories are few), doubling time
    or half-life, R = last 3 days / the 3 days before, the peak day. reliable=False (no R, no growth, phase "new")
    until the narrative is EPI_MIN_AGE_D days old with EPI_MIN_STORIES stories in the last 6 days."""
    last7 = per_day[-7:]
    d3, p3 = sum(per_day[-3:]), sum(per_day[-6:-3])
    peak_i = max(range(len(per_day)), key=lambda i: per_day[i]) if any(per_day) else None
    out = {"peak_days_ago": (len(per_day) - 1 - peak_i) if peak_i is not None else None}
    if (age_days is not None and age_days < EPI_MIN_AGE_D) or d3 + p3 < EPI_MIN_STORIES:
        young = age_days is not None and age_days < EPI_MIN_AGE_D
        return out | {"reliable": False, "growth_per_day": 0.0, "r": None, "phase": "new" if young else "dormant"}
    xs, ys = list(range(len(last7))), [math.log(v + 0.5) for v in last7]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    var = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var if var else 0.0
    n7 = sum(last7)
    slope *= n7 / (n7 + EPI_SHRINK)
    growth = round(math.exp(slope) - 1, 3)                 # +0.25 = 25% more carriers per day
    out |= {"reliable": True, "growth_per_day": growth, "r": round((d3 + 1) / (p3 + 1), 2),
            "phase": "spreading" if growth > 0.05 and d3 >= 2 else "fading" if growth < -0.05 else "steady" if d3 else "dormant"}
    if slope > 0.01:
        out["doubling_days"] = round(math.log(2) / slope, 1)
    elif slope < -0.01:
        out["half_life_days"] = round(math.log(2) / -slope, 1)
    return out


EXPOSED_NEAR = 0.15       # "close in meaning": within this of the narrative line (the constellation's own distance)


def _display(brand):
    """How to write a brand: as seen, or — for a lower-case key from the history — its Wikipedia name."""
    b = (brand or "").replace("’", "'").strip()
    if b and b == b.lower():
        try:
            from engine.reality import BRANDS, brand_key
            k = brand_key(b)
            if k:
                return re.sub(r"\s*\(.*\)$", "", BRANDS[k][0].replace("_", " "))
        except Exception:
            pass
    return b


def exposed_by_meaning(session, b, carriers, now=None):
    """Brands most exposed to a narrative = brands that have carried beliefs close to it in meaning before — in other live or
    past narratives, and in the past trouble episodes since 2023 (engine/impact). Each such story counts its similarity.
    → [(brand, score)] best first, carriers left out. No popularity, no fixed themes: only what similar beliefs reached.
    6 Dec 2026: summing similarities made every narrative's guess the same (the brands with the most stories overall —
    Starbucks, Skittles, Uncrustables — were "close" to everything). Now a story counts only by how far it is above the
    closeness line, and a brand's total is divided by the square root of all its stories in the pool: a brand ranks high
    when beliefs close to THIS one reached it, not because it is in the news a lot."""
    from engine import belief_space as BS
    if not b.centroid:
        return []
    j, _, _ = BS.line(session)
    near = j - EXPOSED_NEAR
    c = _vec(b)
    have = {bkey(x) for x in carriers}
    score, shown, base = {}, {}, {}

    def add(brand, sim):
        k = bkey(brand)
        if not k:
            return
        base[k] = base.get(k, 0) + 1                          # every story of the brand in the pool, close or not
        if sim >= near and k not in have:
            score[k] = score.get(k, 0.0) + (sim - near)
            if brand != brand.lower() or k not in shown:      # keep a properly written name when one is seen
                shown[k] = _display(brand)
    others = session.query(Belief).filter(Belief.id != b.id, Belief.merged_into.is_(None), Belief.centroid.isnot(None)).all()
    sims = {o.id: BS.sim(c, _vec(o)) for o in others}
    if sims:
        for bid, br in (session.query(BeliefLink.belief_id, BeliefLink.brand)
                        .filter(BeliefLink.belief_id.in_(list(sims))).all()):
            if br:
                add(br, sims[bid])
    try:
        from engine.impact import _space_items
        for v, r in _space_items(session):
            add(r[4], BS.sim(v, c))
    except Exception as e:
        print(f"⚠️ exposed (history): {e}")
    ranked = {k: v / math.sqrt(base[k]) for k, v in score.items()}
    return [(shown[k], round(v, 3)) for k, v in sorted(ranked.items(), key=lambda kv: -kv[1])][:EXPOSED_N]


BIG_US = sorted(["Walmart", "Kroger", "Costco", "Target", "Aldi", "Albertsons", "Whole Foods", "Trader Joe's", "Publix",
                 "Dollar General", "Dollar Tree", "McDonald's", "Starbucks", "Taco Bell", "Chipotle", "Wendy's", "Burger King",
                 "Domino's", "Subway", "Chick-fil-A", "KFC", "PepsiCo", "Coca-Cola", "Kraft Heinz", "General Mills", "Kellogg's",
                 "Nestlé", "Mondelez", "Hershey", "Tyson", "DoorDash", "Instacart"])   # alphabetical: no "biggest first" cue

_CONSOLIDATE = """These are the live economic narratives (beliefs people retell) we track in US food & drink:
{items}

For each narrative, which brands from this list are most exposed — the most likely next targets of the same belief — and are not
   carriers yet? Pick 0 to 4, only brands where the belief really fits their business (a grocery-price belief fits grocers, not burger chains).
   Do not pick a brand just because it is big: pick it only if this belief specifically fits what it sells or how it operates.
   Brands: {brands}
Answer JSON only: {{"exposed": {{"id": ["Brand", "Brand"]}}}}"""


def consolidate(session, now, ask=None, only=None):
    """One AI call per snapshot, for narratives whose meaning reached no brand before (`only`: their ids): name the exposed
    brands. Returns {belief id: [exposed brands]} or None (AI unavailable / over budget → none named)."""
    if _budget(now) <= 0:
        return None
    live = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - 30 * 86400).all()
    if only is not None:
        live = [b for b in live if b.id in only]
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
    live = session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - 14 * 86400).all()
    summ = {b.id: _summary(session, b, now) for b in live}
    by_meaning = {}
    for b in live:
        try:
            by_meaning[b.id] = [x for x, _ in exposed_by_meaning(session, b, summ[b.id]["brands"], now)]
        except Exception as e:
            session.rollback()
            print(f"⚠️ exposed by meaning: {e}")
            by_meaning[b.id] = []
    ai_exposed = None
    lacking = {bid for bid, v in by_meaning.items() if not v}
    if lacking:
        try:
            ai_exposed = consolidate(session, now, ask, only=lacking)
        except Exception as e:
            session.rollback()
            print(f"⚠️ narratives consolidate: {e}")
    n = 0
    for b in live:
        s = summ[b.id]
        ep = s["epidemic"]
        ids = _ids_into(session, b.id)
        firsts = {}
        for br, ts in session.query(BeliefLink.brand, BeliefLink.ts).filter(BeliefLink.belief_id.in_(ids)).all():
            if br:
                firsts[bkey(br)] = min(firsts.get(bkey(br), ts), ts)
        exposed = by_meaning[b.id] or (ai_exposed or {}).get(b.id, [])
        session.add(BeliefTick(belief_id=b.id, ts=now, stories=s["stories"], stories_7d=sum(s["per_day_14d"][-7:]),
                               brands=json.dumps(s["brands"])[:600], r=ep["r"], growth=ep["growth_per_day"],
                               new_brands=sum(1 for t in firsts.values() if t >= now - 7 * 86400),
                               exposed=json.dumps(exposed)[:600]))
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


EXPOSED_MIN_NAMED = 40       # brand guesses checked against what followed before they may be shown or bet on
EXPOSED_MIN_HITS = 5
EXPOSED_MIN_LIFT = 3.0       # …and they must come true at least 3× as often as a brand picked at random
EXPOSED_SINCE = 1796583600   # 6 Dec 2026 19:00 UTC: the guess changed (no popularity) — only guesses from then on are judged
_proven = {"ts": 0.0, "value": None}


def exposure_proven(session, now=None):
    """'Recorded before trusted': the guess of which brands a narrative reaches next is shown and bet on only once it has
    proven itself — enough guesses checked, and they came true clearly more often than chance. Cached for an hour."""
    now = now or time.time()
    if _proven["value"] is not None and now - _proven["ts"] < 3600:
        return _proven["value"]
    r = report(session, now)
    ok = bool(r["exposed_named"] >= EXPOSED_MIN_NAMED and r["exposed_hit"] >= EXPOSED_MIN_HITS and r["chance_rate"]
              and r["hit_rate"] is not None and r["hit_rate"] >= EXPOSED_MIN_LIFT * r["chance_rate"])
    _proven.update(ts=now, value=ok)
    return ok


def report(session, now=None, window_days=7):
    """Did 'exposed' predict the next brand? For snapshots older than the window: of the brands the narrative reached
    for the first time within the window, how many had been named as exposed."""
    now = now or time.time()
    ticks = session.query(BeliefTick).filter(BeliefTick.ts <= now - window_days * 86400, BeliefTick.ts >= EXPOSED_SINCE).all()
    named = hit = joined = joined_named = 0
    chance_sum = 0.0
    pool = {bkey(b) for (b,) in session.query(BeliefLink.brand).filter(BeliefLink.brand.isnot(None)).distinct().all() if b}
    for t in ticks:
        ids = _ids_into(session, t.belief_id)
        before = {b.lower() for b in json.loads(t.brands or "[]")}
        new = set()
        for br, ts in session.query(BeliefLink.brand, BeliefLink.ts).filter(BeliefLink.belief_id.in_(ids)).all():
            if br and t.ts < ts <= t.ts + window_days * 86400 and br.lower() not in before:
                new.add(br.lower())
        ex = {b.lower() for b in json.loads(t.exposed or "[]")}
        # chance: a brand picked at random among those not reached yet would have been reached this often
        chance_sum += len(ex) * (len(new) / max(1, len(pool) - len(before)))
        named += len(ex)
        hit += len(ex & new)
        joined += len(new)
        joined_named += len(new & ex)
    return {"snapshots": len(ticks), "exposed_named": named, "exposed_hit": hit,
            "hit_rate": round(hit / named, 3) if named else None,
            "chance_rate": round(chance_sum / named, 4) if named else None, "brands_joined": joined,
            "joined_that_we_named": round(joined_named / joined, 3) if joined else None,
            "proven_rule": f"shown and bet on once {EXPOSED_MIN_NAMED}+ guesses are checked, {EXPOSED_MIN_HITS}+ came true and the hit "
                           f"rate is {EXPOSED_MIN_LIFT}× the chance rate",
            "note": "Recorded only. 'hit_rate' = share of exposed brands the narrative reached within "
                    f"{window_days} days; 'joined_that_we_named' = share of new brands we had named. Read after a few weeks."}
