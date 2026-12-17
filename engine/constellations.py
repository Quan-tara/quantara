"""
Constellations — Shiller's proposition 3 (framework layer A/C, 12 Dec 2026): narratives that travel together.

One narrative rarely moves a brand on its own. "Chains shrink portions", "prices keep rising" and "value menus are a
rip-off" reinforce each other: the same brands, the same weeks, the same worry. A constellation is such a group.

  evidence    for every pair of live narratives (a story in the last LIVE_DAYS), three separate signs:
                brands    they reached the same brand(s) in the window
                meaning   their beliefs sit close in meaning, short of being one belief (engine/belief_space line)
                together  their daily story counts rise and fall together (correlation ≥ TOGETHER_R over the window)
              A pair is linked only with TWO of the three signs — one alone is too easily chance (two narratives both
              mention Walmart; two unrelated stories land on the same busy day).
  groups      linked narratives form a group; a group larger than MAX_SIZE is split at its weakest links.
  names       the AI says in plain words what wider worry a group shares (one call per new group, cached by its
              members); until then the group is called after its biggest narrative.
  pressure    stories in the group in the last 7 days, and against the 7 days before (growing / steady / fading).
  brands      per brand: the narratives carrying it, and those travelling with them that have not reached it yet —
              Shiller's "a brand's exposure is the sum of the narratives around it" (read by engine/impact.exposure).

The same function builds the groups at any past moment from data before it, so engine/predict_test checks on history
whether a constellation tells more than a narrative alone: do partners' stories come before a narrative's next stories,
and are the brands a narrative reaches next the ones its partners already carry? Recorded before trusted: nothing here
moves bets, scores or the index.
"""
import hashlib
import json
import math
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

DAY = 86400
LIVE_DAYS = 30
TOGETHER_R = 0.4
TOGETHER_MIN_DAYS = 4          # active days each narrative needs before "together" can be measured
MEANING_BELOW = 0.15           # meaning link: within this of the join line, short of the merge line
MAX_SIZE = 8
NAME_CALLS_RUN = 2
EVERY_S = 3 * 3600

_shown = {}                    # brand key → the brand as written, for the pages
_state = {"last_run": 0.0, "groups": 0, "named": 0, "last_error": None}


class ConstellationName(Base):
    __tablename__ = "constellation_names"

    key   = Column(String(16), primary_key=True)      # hash of the sorted member ids
    name  = Column(String(80), nullable=True)
    ts    = Column(Float, nullable=False)


class ConstellationTick(Base):
    __tablename__ = "constellation_ticks"

    id     = Column(Integer, primary_key=True, autoincrement=True)
    ts     = Column(Float, nullable=False, index=True)
    groups = Column(Text, nullable=True)               # JSON: [{key, name, members, stories_7d, prev_7d, brands}]


def _tables(session):
    for t in (ConstellationName, ConstellationTick):
        t.__table__.create(bind=session.get_bind(), checkfirst=True)


# ───────────────────────────── the core: groups at a moment ─────────────────────────────
def _corr(a, b):
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


def build(events, vecs, join, merge, end, days=LIVE_DAYS):
    """events: {narrative id: [(ts, brand key or "")]}, vecs: {id: centred vector or None}. Only events before `end`
    count. → {"links": [...], "groups": [[ids]], "brands": {id: set}, "daily": {id: [counts]}}"""
    t0 = end - days * DAY
    daily, brands = {}, {}
    for nid, evs in events.items():
        per = [0] * days
        for ts, br in evs:
            if t0 <= ts < end:
                per[min(days - 1, int((ts - t0) // DAY))] += 1
                if br:
                    brands.setdefault(nid, set()).add(br)
        if sum(per):
            daily[nid] = per
    ids = sorted(daily)
    lo = join - MEANING_BELOW
    links = []
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            shared = sorted((brands.get(a) or set()) & (brands.get(b) or set()))
            m = None
            va, vb = vecs.get(a), vecs.get(b)
            if va is not None and vb is not None:
                x = sum(p * q for p, q in zip(va, vb))
                if lo <= x < merge:
                    m = round(x, 3)
            r = None
            da, db_ = daily[a], daily[b]
            if sum(1 for v in da if v) >= TOGETHER_MIN_DAYS and sum(1 for v in db_ if v) >= TOGETHER_MIN_DAYS:
                c = _corr(da, db_)
                if c >= TOGETHER_R:
                    r = round(c, 3)
            signs = (1 if shared else 0) + (1 if m is not None else 0) + (1 if r is not None else 0)
            if signs >= 2:
                w = min(1.0, len(shared) / 3) + (((m - lo) / max(1e-6, merge - lo)) if m is not None else 0) + (r or 0)
                links.append({"a": a, "b": b, "brands": shared[:6], "meaning": m, "together": r, "w": round(w, 3)})
    return {"links": links, "groups": _groups(links), "brands": brands, "daily": daily}


def _components(nodes, links):
    adj = {n: set() for n in nodes}
    for l in links:
        adj[l["a"]].add(l["b"]); adj[l["b"]].add(l["a"])
    seen, out = set(), []
    for n in sorted(nodes):
        if n in seen:
            continue
        comp, todo = [], [n]
        seen.add(n)
        while todo:
            x = todo.pop()
            comp.append(x)
            for y in adj[x]:
                if y not in seen:
                    seen.add(y); todo.append(y)
        out.append(sorted(comp))
    return out


def _groups(links):
    nodes = {l["a"] for l in links} | {l["b"] for l in links}
    out = []
    todo = [(sorted(nodes), links)]
    while todo:
        ns, ls = todo.pop()
        for comp in _components(ns, ls):
            if len(comp) < 2:
                continue
            cl = [l for l in ls if l["a"] in comp and l["b"] in comp]
            if len(comp) <= MAX_SIZE or not cl:
                out.append(comp)
                continue
            cut = min(l["w"] for l in cl)                 # too big: drop the weakest links and look again
            todo.append((comp, [l for l in cl if l["w"] > cut]))
    return sorted(out, key=lambda g: (-len(g), g))


def gkey(members):
    return hashlib.sha1(",".join(str(m) for m in sorted(members)).encode()).hexdigest()[:16]


# ───────────────────────────── live ─────────────────────────────
def _live_inputs(session, now, days=LIVE_DAYS, extra_days=0):
    from engine import beliefs as B
    events, names, vecs = {}, {}, {}
    _shown.clear()
    every = {b.id: b for b in session.query(B.Belief).all()}       # one query; merges followed in memory

    def resolve(bid):
        for _ in range(10):
            b = every.get(bid)
            if b is None or not b.merged_into:
                return b
            bid = b.merged_into
        return None
    for bid, ts, br in (session.query(B.BeliefLink.belief_id, B.BeliefLink.ts, B.BeliefLink.brand)
                        .filter(B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= now - (days + extra_days) * DAY,
                                B.BeliefLink.ts < now).all()):
        r = resolve(bid)
        if r is None or r.retired is not None:
            continue
        if r.id not in names:
            names[r.id] = r.name
            vecs[r.id] = B._vec(r)
        k = B.bkey(br) if br else ""
        if k:
            _shown.setdefault(k, br)
        events.setdefault(r.id, []).append((ts, k))
    join, merge = B.thresholds(session)
    return events, names, vecs, join, merge


CACHE_S = 600
_cache = {"at": None, "val": None}


def current(session, now=None, fresh=False):
    """The constellations right now, for the pages: [{key, name, members: [{id, name, stories_7d}], stories_7d, prev_7d,
    trend, brands, links}] plus {id: key} and the brand map. Kept CACHE_S seconds (the board, every narrative page and
    every brand page read it)."""
    real = now is None or abs(now - time.time()) < 60     # "now" from a page: the cache serves it
    now = now or time.time()
    if real and not fresh and _cache["val"] is not None and now - _cache["at"] < CACHE_S:
        return _cache["val"]
    val = _current(session, now)
    if real:
        _cache.update(at=now, val=val)
    return val


def _current(session, now):
    _tables(session)
    events, names, vecs, join, merge = _live_inputs(session, now)
    g = build(events, vecs, join, merge, now)
    known = {r.key: r.name for r in session.query(ConstellationName).all() if (r.ts or 0) >= NAME_SINCE}
    try:                                   # 17 Dec 2026: people see a narrative by its headline, here too
        from engine.narrative_voice import for_ids
        heads = {i: v.get("belief_line") or v["headline"] for i, v in for_ids(session, list(names)).items()
                 if v.get("belief_line") or v.get("headline")}
        names = {i: heads.get(i) or n for i, n in names.items()}
    except Exception as e:
        session.rollback()
        print(f"⚠️ constellation headlines: {e}")
    out, of = [], {}
    for members in g["groups"]:
        k = gkey(members)
        s7 = {m: sum(g["daily"][m][-7:]) for m in members}
        prev = sum(sum(g["daily"][m][-14:-7]) for m in members)
        tot = sum(s7.values())
        trend = "growing" if tot > max(prev * 1.25, prev + 2) else "fading" if tot < prev * 0.75 else "steady"
        lead = max(members, key=lambda m: (s7[m], sum(g["daily"][m])))
        brands = sorted(_shown.get(b, b) for b in set().union(*[g["brands"].get(m, set()) for m in members]))
        out.append({"key": k, "name": known.get(k) or f"Around “{names.get(lead)}”", "named": bool(known.get(k)),
                    "members": sorted([{"id": m, "name": names.get(m), "stories_7d": s7[m]} for m in members],
                                      key=lambda x: -x["stories_7d"]),
                    "stories_7d": tot, "prev_7d": prev, "trend": trend, "brands": brands[:20],
                    "links": [l for l in g["links"] if l["a"] in members and l["b"] in members]})
        for m in members:
            of[m] = k
    out.sort(key=lambda c: (-c["stories_7d"], -len(c["members"])))
    return {"groups": out, "of": of, "brands": g["brands"]}


def for_belief(session, bid, now=None):
    """The constellation a narrative belongs to (or None): name, trend, its partners and why they are linked."""
    c = current(session, now)
    k = c["of"].get(int(bid))
    if not k:
        return None
    grp = next(x for x in c["groups"] if x["key"] == k)
    why = {}
    for l in grp["links"]:
        if int(bid) in (l["a"], l["b"]):
            o = l["b"] if l["a"] == int(bid) else l["a"]
            r = []
            if l["brands"]:
                r.append("same brands: " + ", ".join(_shown.get(x, x) for x in l["brands"][:3]))
            if l["meaning"] is not None:
                r.append("a similar belief")
            if l["together"] is not None:
                r.append("rise and fall together")
            why[o] = r
    return {"key": k, "name": grp["name"], "trend": grp["trend"], "stories_7d": grp["stories_7d"],
            "prev_7d": grp["prev_7d"],
            "partners": [m | {"why": why.get(m["id"], ["linked through the others"])}
                         for m in grp["members"] if m["id"] != int(bid)]}


def around_brand(session, brand_key, now=None, c=None):
    """Narratives travelling with the ones that carry this brand, that have not reached it yet: [(id, via id)]."""
    c = c or current(session, now)
    carrying = {nid for nid, bs in c["brands"].items() if brand_key in bs}
    out = []
    for grp in c["groups"]:
        ids = [m["id"] for m in grp["members"]]
        via = [i for i in ids if i in carrying]
        if via:
            out += [(i, via[0], grp["name"]) for i in ids if i not in carrying]
    return out


# ───────────────────────────── names ─────────────────────────────
_PROMPT = """These narratives about US food and drink companies tend to appear together — the same brands, the same weeks:
{lines}

Name the wider belief they share in 3 to 9 words, told as GOSSIP — the way people pass it on to each other ("Word is
they take more and give us less", "Everyone's saying it's all getting worse for us"). A "they" and an "us"/"you", the
feeling inside it. Not a slogan ("Corporate greed hurts everyday people"), not a report. No brand names, no jargon, no
exclamation marks, and never more than the narratives say.
Answer JSON only: {{"name": "…"}}"""
NAME_SINCE = 1797516000.0      # 17 Dec 2026 14:00 UTC: names written before (slogans) are written again as gossip


def name_groups(session, groups, now, ask=None):
    if ask is None:
        from engine.narratives import ask_json as ask
    done = 0
    for grp in groups:
        if grp["named"] or done >= NAME_CALLS_RUN:
            continue
        lines = "\n".join(f'- "{m["name"]}"' for m in grp["members"][:8] if m.get("name"))
        done += 1
        try:
            res = ask(_PROMPT.format(lines=lines), max_tokens=40)
        except Exception as e:
            res = None
            _state["last_error"] = str(e)[:120]
        nm = str((res or {}).get("name") or "").strip().strip('"')[:80]
        if nm:
            session.merge(ConstellationName(key=grp["key"], name=nm, ts=now))
            grp["name"], grp["named"] = nm, True
            _state["named"] += 1
    session.commit()


# ───────────────────────────── run / status ─────────────────────────────
def run(session=None, now=None, ask=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        if now - _state["last_run"] < EVERY_S:
            return None
        _state["last_run"] = now
        c = _current(session, now)
        name_groups(session, c["groups"], now, ask)
        _cache.update(at=None, val=None)
        session.add(ConstellationTick(ts=now, groups=json.dumps(
            [{"key": g["key"], "name": g["name"], "members": [m["id"] for m in g["members"]], "stories_7d": g["stories_7d"],
              "prev_7d": g["prev_7d"], "brands": g["brands"]} for g in c["groups"]])))
        session.commit()
        _state["groups"] = len(c["groups"])
        return c
    except Exception as e:
        session.rollback()
        _state["last_error"] = str(e)[:160]
        print(f"⚠️ constellations: {e}")
        return None
    finally:
        if own:
            session.close()


def status(session, now=None):
    try:
        c = current(session, now)
    except Exception as e:
        session.rollback()
        return {"error": str(e)[:160]}
    return {"groups": len(c["groups"]), "narratives_in_groups": len(c["of"]),
            "named": sum(1 for g in c["groups"] if g["named"]),
            "top": [{"name": g["name"], "narratives": len(g["members"]), "stories_7d": g["stories_7d"], "trend": g["trend"]}
                    for g in c["groups"][:6]],
            "last_error": _state["last_error"]}


# ───────────────────────────── the page (13 Dec 2026) ─────────────────────────────
ALONE_N = 8


def page(session, now=None):
    """/network: the groups of narratives travelling together, as cards (each with its narratives, brands, trend and why
    they are linked), and the busiest narratives not travelling with any other yet. Replaces the full map of every
    narrative, story and brand (still at /network/full, for the checks)."""
    from engine import beliefs as B
    now = now or time.time()
    c = current(session, now)
    in_group = set(c["of"])
    ids = list(in_group)
    fam = {}
    if ids:
        fam = dict(session.query(B.Belief.id, B.Belief.family).filter(B.Belief.id.in_(ids)).all())
    groups = []
    for g in c["groups"]:
        names = {m["id"]: m["name"] for m in g["members"]}
        links = []
        for l in g["links"]:
            why = []
            if l.get("brands"):
                why.append("same brands: " + ", ".join(_shown.get(x, x) for x in l["brands"][:3]))
            if l.get("meaning") is not None:
                why.append("a similar belief")
            if l.get("together") is not None:
                why.append("rise and fall together")
            links.append({"a": l["a"], "b": l["b"], "a_name": names.get(l["a"]), "b_name": names.get(l["b"]), "why": why})
        groups.append({"key": g["key"], "name": g["name"], "trend": g["trend"], "stories_7d": g["stories_7d"],
                       "prev_7d": g["prev_7d"], "brands": g["brands"],
                       "members": [m | {"family": fam.get(m["id"]) or "other",
                                        "brands": sorted(_shown.get(b, b) for b in c["brands"].get(m["id"], set()))[:8]}
                                   for m in g["members"]],
                       "links": links})
    # the busiest narratives not in any group: stories in the last 7 days, merged narratives counted under the one kept
    count = {}
    for bid, ts in session.query(B.BeliefLink.belief_id, B.BeliefLink.ts).filter(
            B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= now - 7 * DAY).all():
        count[bid] = count.get(bid, 0) + 1
    tops = {}
    for bid, n in count.items():
        b = B._resolve(session, bid)
        if b is None or b.retired is not None or b.id in in_group:
            continue
        t = tops.setdefault(b.id, {"id": b.id, "name": b.name, "family": b.family or "other", "stories_7d": 0})
        t["stories_7d"] += n
    alone = sorted(tops.values(), key=lambda x: -x["stories_7d"])[:ALONE_N]
    return {"ts": now, "groups": groups, "alone": alone}
