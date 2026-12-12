"""
How close two beliefs are, and when they are one narrative (6 Dec 2026, after the first live check).

What the live check showed: in the raw meaning numbers almost any two complaints about food companies look alike —
"prices are greedy" vs "workers are underpaid" scored 0.875, so at the 0.80 line unrelated stories piled into one
narrative ("Event Gouging Tactics" held a collectible-socks complaint, Kroger pricing errors and a table-turnover story).

The fix, all automatic:
  space      every belief sentence shares a common part ("something about food companies being bad"). It is the mean
             of all belief sentences read (MU), taken away before comparing, so what is left is what makes a belief
             different. Similarity = cosine of (a − MU) and (b − MU), "centred".
  the line   set by the second model (engine/audit judges pairs of beliefs as same / different; the lowest similarity at
             which at least 85% of pairs above it are the same belief). Until enough pairs are judged, the line sits halfway
             between the closest known-different pair and the typical known-same pair (engine/audit.KNOWN_PAIRS), so
             beliefs known to differ can never share a narrative. Splitting is the safer mistake: a split narrative is
             merged later, a mixed one misleads.
  calibrate  while fewer than TARGET_PAIRS pairs are judged, more are judged every collector run (not once a day), so
             the line is set within a day of the Groq key being added.
  regroup    when the space or the line moves, every story is grouped again from the beliefs already read from it (no
             AI call repeated). Narratives keep their ids when most of their stories stay together, so bets, pages and
             community data stay attached; a narrative left with no story is retired and its open bets are refunded.
  names      a narrative that changed a lot is named again by the AI from its stories' beliefs; if the AI says they are
             not one belief, that is counted on the audit page (a check on the grouping that needs no person).
"""
import json
import math
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

JOIN_FALLBACK = 0.80          # only if there is nothing to set the line from at all
FLOOR_GAP = 0.03              # the line sits this far above the closest known-different pair
MERGE_GAP = 0.06
TARGET_PAIRS = 120
PAIRS_PER_RUN = 2             # second-model calls per collector run while calibrating (30 pairs each)
MU_GROW = 0.5                 # the common part is measured again when the beliefs read grew by half
REGROUP_MOVE = 0.02
RENAME_GROW = 1.6             # a narrative is named again when it has grown to this many times its stories at naming


class BeliefSpace(Base):
    __tablename__ = "belief_space"

    id        = Column(Integer, primary_key=True)
    mu        = Column(Text, nullable=True)            # the common part (base64 float32)
    n         = Column(Integer, nullable=True)         # belief sentences it was measured on
    version   = Column(Integer, nullable=False, default=0)
    join_at   = Column(Float, nullable=True)           # the line the current grouping was made with
    join_by   = Column(String(24), nullable=True)      # "second model" | "known pairs" | "fallback"
    grouped_v = Column(Integer, nullable=True)         # the space version the current grouping was made in
    ts        = Column(Float, nullable=True)
    detail    = Column(Text, nullable=True)            # JSON: last regroup, renames, mixed narratives found


class NarrativeSame(Base):
    """The AI's verdict on two narratives that sit close in meaning: one belief or two (12 Dec 2026). Stored against one
    central story of each, so a regroup keeps the verdict: two stories the AI put in one narrative stay together."""
    __tablename__ = "narrative_same"

    id    = Column(Integer, primary_key=True, autoincrement=True)
    a     = Column(Integer, nullable=False, index=True)    # BeliefLink id: the most central story of one narrative
    b     = Column(Integer, nullable=False, index=True)    # … of the other
    same  = Column(Integer, nullable=False)
    sim   = Column(Float, nullable=True)
    ts    = Column(Float, nullable=False)


SAME_FLOOR = 0.25             # narratives closer than (line − this) are asked about
SAME_NEIGHBOURS = 3           # each narrative: its nearest few only
SAME_PAIRS_CALL = 10
SAME_CALLS_RUN = 2
SAME_DAYS = 60                # a verdict is used this long

_mem = {"mu": None, "v": None}


def row(session):
    r = session.get(BeliefSpace, 1)
    if r is None:
        r = BeliefSpace(id=1, version=0)
        session.add(r)
        session.flush()
    return r


def mu(session):
    r = row(session)
    if r.mu is None:
        return None
    if _mem["v"] != r.version:
        from engine.embed import _unpack
        _mem.update(mu=_unpack(r.mu), v=r.version)
    return _mem["mu"]


def centre(v, m):
    """The belief minus the common part, normalised."""
    if m is None:
        return v
    d = [a - b for a, b in zip(v, m)]
    n = math.sqrt(sum(x * x for x in d)) or 1.0
    return [x / n for x in d]


def sim(a, b):
    """Cosine of two centred, normalised vectors."""
    return sum(x * y for x, y in zip(a, b))


def sentences(session, days=120, limit=3000):
    from engine.beliefs import BeliefLink
    out = []
    for (e,) in (session.query(BeliefLink.extract).filter(BeliefLink.extract.isnot(None), BeliefLink.ts >= time.time() - days * 86400)
                 .order_by(BeliefLink.ts.desc()).limit(limit).all()):
        try:
            out.append(json.loads(e)["belief"])
        except Exception:
            pass
    return list(dict.fromkeys(out))


def measure_mu(session, force=False):
    """Measure the common part again when the beliefs read grew by MU_GROW (or never measured). → True if it changed."""
    from engine.embed import embed, mean, _pack
    r = row(session)
    sents = sentences(session)
    if len(sents) < 20:
        return False
    if not force and r.n and len(sents) < r.n * (1 + MU_GROW):
        return False
    vec = embed(session, sents)
    vs = [vec[s] for s in sents if s in vec]
    if len(vs) < 20:
        return False
    m = [sum(c) / len(vs) for c in zip(*vs)]            # not normalised: the plain mean is what is shared
    r.mu, r.n, r.version, r.ts = _pack(m), len(vs), (r.version or 0) + 1, time.time()
    session.flush()
    return True


# ───────────────────────────── the line ─────────────────────────────
def known_sims(session, with_text=False):
    """[(similarity, same?)] of the known pairs in the current space ([(a, b, similarity, same?)] with with_text)."""
    from engine.audit import KNOWN_PAIRS
    from engine.embed import embed
    m = mu(session)
    vec = embed(session, [x for a, b, _ in KNOWN_PAIRS for x in (a, b)])
    out = []
    for a, b, same in KNOWN_PAIRS:
        if a in vec and b in vec:
            x = sim(centre(vec[a], m), centre(vec[b], m))
            out.append((a, b, x, same) if with_text else (x, same))
    return out


def line(session):
    """(join, merge, how): the second model's line if calibrated, else just above every known-different pair."""
    try:
        from engine.audit import calibrated_join
        j = calibrated_join(session)
    except Exception:
        j = None
    if j is not None:
        how = "second model"
    else:
        ks = known_sims(session)
        diff = sorted(s for s, same in ks if not same)
        same = sorted(s for s, same in ks if same)
        if diff and same and same[len(same) // 2] > diff[-1]:
            j, how = (diff[-1] + same[len(same) // 2]) / 2, "known pairs"      # halfway: the widest margin to both
        elif diff:
            j, how = min(0.97, diff[-1] + FLOOR_GAP), "known pairs"
        else:
            j, how = JOIN_FALLBACK, "fallback"
    return round(j, 4), round(min(0.98, j + MERGE_GAP), 4), how


# ───────────────────────────── regrouping ─────────────────────────────
def _cluster(items, join, mrg):
    """items: [(link, centred vector)] oldest first → list of clusters [{"links": [...], "c": centre, "n": k}]."""
    clusters = []
    for l, v in items:
        best, bs = None, -2.0
        for c in clusters:
            x = sim(v, c["c"])
            if x > bs:
                best, bs = c, x
        if best is None or bs < join:
            clusters.append({"links": [(l, 1.0)], "c": v, "n": 1, "vecs": {l.id: v}})
        else:
            n = best["n"]
            m = [a * n + b for a, b in zip(best["c"], v)]
            nr = math.sqrt(sum(x * x for x in m)) or 1.0
            best["c"], best["n"] = [x / nr for x in m], n + 1
            best["links"].append((l, round(bs, 4)))
            best["vecs"][l.id] = v
    changed = True
    while changed:                                     # clusters whose centres came close are one belief
        changed = False
        for i in range(len(clusters)):
            for k in range(i + 1, len(clusters)):
                a, b = clusters[i], clusters[k]
                if sim(a["c"], b["c"]) >= mrg:
                    na, nb = a["n"], b["n"]
                    m = [x * na + y * nb for x, y in zip(a["c"], b["c"])]
                    nr = math.sqrt(sum(x * x for x in m)) or 1.0
                    a["c"], a["n"], a["links"] = [x / nr for x in m], na + nb, a["links"] + b["links"]
                    a["vecs"].update(b["vecs"])
                    del clusters[k]
                    changed = True
                    break
            if changed:
                break
    return _refine(clusters, join)


def _refine(clusters, join, rounds=3):
    """6 Dec 2026: a story joined the nearest centre as it was at that moment, and the centre then drifted — a broad
    "charging extra" centre kept collecting loosely related stories. Every story is now placed again against the final
    centres: it stays only where it is within the line of the centre, otherwise it starts its own group. Repeated until
    nothing moves (at most `rounds` times)."""
    for _ in range(rounds):
        cents = [c["c"] for c in clusters]
        new = [{"links": [], "vecs": {}, "sum": None} for _c in clusters]
        loose = []
        moved = 0
        for ci, c in enumerate(clusters):
            for l, _x in c["links"]:
                v = c["vecs"][l.id]
                best, bs = None, -2.0
                for k, cc in enumerate(cents):
                    x = sim(v, cc)
                    if x > bs:
                        best, bs = k, x
                if bs < join:
                    loose.append((l, v))
                    moved += 1
                    continue
                if best != ci:
                    moved += 1
                new[best]["links"].append((l, round(bs, 4)))
                new[best]["vecs"][l.id] = v
        out = []
        for c in new:
            if not c["links"]:
                continue
            vs = list(c["vecs"].values())
            m = [sum(col) for col in zip(*vs)]
            nr = math.sqrt(sum(x * x for x in m)) or 1.0
            out.append({"links": c["links"], "vecs": c["vecs"], "c": [x / nr for x in m], "n": len(vs)})
        for l, v in loose:                              # a story far from every centre is a narrative of its own
            out.append({"links": [(l, 1.0)], "vecs": {l.id: v}, "c": v, "n": 1})
        clusters = out
        if not moved:
            break
    return clusters


def regroup(session, now=None, force=False):
    """Group every story again when the space or the line moved. → summary dict, or None when nothing needed doing."""
    from engine import beliefs as B
    from engine.embed import embed, _pack
    now = now or time.time()
    r = row(session)
    j, mrg, how = line(session)
    if not force and r.grouped_v == r.version and r.join_at is not None and abs(r.join_at - j) < REGROUP_MOVE:
        return None
    # 6 Dec 2026: stories matched by the old method (the AI picked a narrative name, no belief sentence was read) sat in
    # their narrative untouched by every regroup — bag fees, olive portions, a no-tipping pizzeria and boycott lists stayed
    # in one narrative because three old narratives had been joined. A narrative now holds ONLY stories placed by meaning:
    # those leave it here and are read again (engine/beliefs.reread) before they are placed.
    old_way = (session.query(B.BeliefLink).filter(B.BeliefLink.extract.is_(None), B.BeliefLink.belief_id.isnot(None)).all())
    for l in old_way:
        l.belief_id, l.assigned, l.sim, l.v = None, None, None, None
    if old_way:
        session.flush()
        print(f"💭 narratives: {len(old_way)} stories matched the old way taken out until they are read by meaning")
    # every story with a belief read from it — except those a moderator detached (no narrative, marked placed)
    links = [l for l in session.query(B.BeliefLink).filter(B.BeliefLink.extract.isnot(None)).order_by(B.BeliefLink.ts).all()
             if (l.belief_id is not None or l.assigned is None) and not B._corrects(l)]   # corrections are not members
    ex = {l.id: json.loads(l.extract) for l in links}
    vec = embed(session, [e["belief"] for e in ex.values()])
    m = mu(session)
    items = [(l, centre(vec[ex[l.id]["belief"]], m)) for l in links if ex[l.id]["belief"] in vec]
    if not items:
        return None
    clusters = _cluster(items, j, mrg)
    clusters = _join_same(session, clusters, now)          # narratives the AI read as one belief stay one
    # keep ids: each new cluster takes the old narrative most of its stories came from (overlap), once
    old_of = {}
    for l, _ in items:
        rb = B._resolve(session, l.belief_id) if l.belief_id else None
        old_of[l.id] = rb.id if rb else None
    pairs = []
    for ci, c in enumerate(clusters):
        cnt = {}
        for l, _ in c["links"]:
            o = old_of.get(l.id)
            if o:
                cnt[o] = cnt.get(o, 0) + 1
        for o, k in cnt.items():
            pairs.append((k / len(c["links"]), k, ci, o))
    keep, used = {}, set()
    for share, k, ci, o in sorted(pairs, reverse=True):
        if share >= 0.5 and ci not in keep and o not in used:
            keep[ci] = o
            used.add(o)
    kept_n = new_n = 0
    for ci, c in enumerate(clusters):
        ls = [l for l, _ in c["links"]]
        if ci in keep:
            b = session.get(B.Belief, keep[ci])
            b.merged_into, b.retired = None, None
            kept_n += 1
        else:
            e = ex[ls[0].id]
            b = B.Belief(name=e["name"], claim=e["belief"], action=e.get("action"), family=e.get("family") or "other",
                         first_ts=ls[0].ts, last_ts=ls[-1].ts)
            session.add(b)
            session.flush()
            new_n += 1
        b.first_ts, b.last_ts = min(l.ts for l in ls), max(l.ts for l in ls)
        b.centroid, b.n_vec = _pack(c["c"]), c["n"]
        for l, x in c["links"]:
            l.belief_id, l.sim, l.assigned = b.id, x, 1
    live_ids = {session.get(B.Belief, keep[ci]).id for ci in keep}
    retired = 0
    for b in session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None)).all():
        if b.id not in live_ids and not session.query(B.BeliefLink.id).filter(B.BeliefLink.belief_id == b.id).first():
            b.retired = now
            retired += 1
    r.join_at, r.join_by, r.grouped_v = j, how, r.version
    d = json.loads(r.detail or "{}")
    d["last_regroup"] = {"ts": now, "stories": len(items), "narratives": len(clusters), "kept_ids": kept_n, "new": new_n,
                         "retired": retired, "join": j, "join_by": how}
    r.detail = json.dumps(d)
    session.commit()
    try:                                                  # corrections: placed again against the regrouped narratives
        B.place_corrections(session, now)
        session.commit()
    except Exception as e:
        session.rollback()
        print(f"⚠️ corrections after regroup: {e}")
    print(f"💭 narratives regrouped: {len(items)} stories → {len(clusters)} narratives (line {j}, {how}; "
          f"{kept_n} kept their id, {new_n} new, {retired} retired)")
    return d["last_regroup"]


# ───────────────────────────── one belief or two: the AI decides close calls ─────────────────────────────
def _table(session):
    try:
        NarrativeSame.__table__.create(bind=session.get_bind(), checkfirst=True)
    except Exception:
        session.rollback()


def _join_same(session, clusters, now):
    """Clusters holding the two stories of a "same" verdict become one (no split afterwards: the AI's verdict wins
    over the number line)."""
    _table(session)
    try:
        rows = session.query(NarrativeSame.a, NarrativeSame.b).filter(NarrativeSame.same == 1,
                                                                    NarrativeSame.ts >= now - SAME_DAYS * 86400).all()
    except Exception:
        session.rollback()
        return clusters
    if not rows:
        return clusters
    where = {}
    for ci, c in enumerate(clusters):
        for l, _ in c["links"]:
            where[l.id] = ci
    parent = list(range(len(clusters)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for a, b in rows:
        if a in where and b in where:
            ra, rb = root(where[a]), root(where[b])
            if ra != rb:
                parent[rb] = ra
    groups = {}
    for ci in range(len(clusters)):
        groups.setdefault(root(ci), []).append(ci)
    out = []
    for members in groups.values():
        if len(members) == 1:
            out.append(clusters[members[0]])
            continue
        links, vecs = [], {}
        for ci in members:
            links += clusters[ci]["links"]
            vecs.update(clusters[ci]["vecs"])
        m = [sum(col) for col in zip(*vecs.values())]
        nr = math.sqrt(sum(x * x for x in m)) or 1.0
        c = [x / nr for x in m]
        out.append({"links": [(l, round(sim(vecs[l.id], c), 4)) for l, _ in links], "vecs": vecs, "c": c, "n": len(vecs)})
    return out


_SAME = """Pairs of narratives — beliefs people retell about US food & drink, each read from news stories. For each pair: is it
the SAME narrative, the one belief an ordinary person would recognise in both ("restaurants everywhere are closing" and
"beloved local spots are shutting down" are one), or TWO different beliefs (different blame, different thing people are upset
about, different thing they would do)? When they are only on a similar topic, answer different.

{pairs}

Answer JSON only: {{"same": [numbers of the pairs that are the same narrative]}}"""


def _central(session, bid):
    """(the most central story's link id, up to 4 belief sentences) of a live narrative."""
    from engine import beliefs as B
    ls = (session.query(B.BeliefLink).filter(B.BeliefLink.belief_id == bid, B.BeliefLink.extract.isnot(None))
          .order_by(B.BeliefLink.sim.desc()).limit(4).all())
    sents = []
    for l in ls:
        try:
            sents.append(json.loads(l.extract)["belief"])
        except Exception:
            pass
    return (ls[0].id if ls else None), list(dict.fromkeys(sents))


def same_check(session, now=None, ask=None):
    """Live narratives that sit close in meaning (each with its nearest few) go to the AI, a few pairs a run; "same" →
    the smaller narrative joins the bigger now, and the verdict is kept for every later regroup. → pairs read."""
    from engine import beliefs as B
    from engine.embed import cos
    now = now or time.time()
    _table(session)
    j, _m, _h = line(session)
    live = [b for b in session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None),
                                                      B.Belief.last_ts >= now - B.LIVE_DAYS * 86400,
                                                      B.Belief.centroid.isnot(None)).all()]
    if len(live) < 2:
        return 0
    vec = {b.id: B._vec(b) for b in live}
    cand = {}
    for a in live:
        near = sorted(((cos(vec[a.id], vec[o.id]), o) for o in live if o.id != a.id), key=lambda x: -x[0])[:SAME_NEIGHBOURS]
        for x, o in near:
            if x >= j - SAME_FLOOR:
                cand[tuple(sorted((a.id, o.id)))] = x
    if not cand:
        return 0
    judged = {(r.a, r.b) for r in session.query(NarrativeSame.a, NarrativeSame.b)
              .filter(NarrativeSame.ts >= now - SAME_DAYS * 86400).all()}
    info = {}
    todo = []
    for (ia, ib), x in sorted(cand.items(), key=lambda kv: -kv[1]):
        for i in (ia, ib):
            if i not in info:
                info[i] = _central(session, i)
        ca, cb = info[ia][0], info[ib][0]
        if not ca or not cb or (min(ca, cb), max(ca, cb)) in judged:
            continue
        todo.append((ia, ib, x))
    if not todo:
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    names = {b.id: b for b in live}
    read = merged = 0
    for k in range(SAME_CALLS_RUN):
        chunk = todo[k * SAME_PAIRS_CALL:(k + 1) * SAME_PAIRS_CALL]
        if not chunk:
            break
        lines = []
        for n, (ia, ib, _x) in enumerate(chunk, 1):
            for tag, i in (("A", ia), ("B", ib)):
                b = names[i]
                lines.append(f"{n}{tag}. {b.claim}" + "".join(f"\n     · {t}" for t in info[i][1][:3] if t != b.claim))
            lines.append("")
        try:
            res = ask(_SAME.format(pairs="\n".join(lines)), max_tokens=200)
        except Exception:
            res = None
        if not isinstance(res, dict) or not isinstance(res.get("same"), list):
            break
        yes = set()
        for v in res["same"]:
            try:
                yes.add(int(v))
            except (TypeError, ValueError):
                pass
        for n, (ia, ib, x) in enumerate(chunk, 1):
            ca, cb = info[ia][0], info[ib][0]
            session.add(NarrativeSame(a=min(ca, cb), b=max(ca, cb), same=1 if n in yes else 0, sim=round(x, 4), ts=now))
            read += 1
            if n in yes:
                merged += _merge(session, names, ia, ib)
        session.commit()
    if merged:
        print(f"💭 narratives: {merged} merged — the AI read them as one belief")
    return read


def _merge(session, names, ia, ib):
    """The smaller narrative (fewer stories) joins the bigger one now; its open bets are refunded by engine/narrative_bets."""
    from engine import beliefs as B
    a, b = names.get(ia), names.get(ib)
    if not a or not b or a.merged_into or b.merged_into:
        return 0
    na = session.query(B.BeliefLink.id).filter(B.BeliefLink.belief_id == a.id).count()
    nb = session.query(B.BeliefLink.id).filter(B.BeliefLink.belief_id == b.id).count()
    big, small = (a, b) if na >= nb else (b, a)
    for l in session.query(B.BeliefLink).filter(B.BeliefLink.belief_id == small.id).all():
        l.belief_id = big.id
    n1, n2 = big.n_vec or 1, small.n_vec or 1
    from engine.embed import norm
    B._set_vec(big, norm([x * n1 + y * n2 for x, y in zip(B._vec(big), B._vec(small))]), n1 + n2)
    big.first_ts, big.last_ts = min(big.first_ts, small.first_ts), max(big.last_ts, small.last_ts)
    small.merged_into = big.id
    session.flush()
    return 1


# ───────────────────────────── names ─────────────────────────────
_NAME = """These belief sentences were read from news headlines and grouped together as ONE narrative (a belief people retell
about US food & drink companies):
{items}
1. Are they really one belief? (true / false)
2. If yes:
   claim: the belief in one sentence, naming no brand;
   name: its title for ordinary people — how they would say it themselves, a short plain sentence, max 9 words and under
         60 characters, no jargon or labels (good: "Companies charge you more when you have no choice", "Food companies hide
         what made people sick"; bad: "Event Gouging Tactics", "Hidden Outbreak Details");
   action: what it tells people to do (max 8 words).
Answer JSON only: {{"one": true, "claim": "", "name": "", "action": ""}}"""
NAME_V = 2      # 2 = plain-sentence titles (6 Dec 2026): every live narrative is named again once


def rename(session, now=None, ask=None, max_calls=3):
    """Name narratives again that grew a lot since they were named (or were never named from their stories). The title is
    a plain sentence people would say, not a label."""
    from engine import beliefs as B
    now = now or time.time()
    r = row(session)
    d = json.loads(r.detail or "{}")
    mixed = d.get("mixed") or {}
    if d.get("name_v") != NAME_V:                       # a new way of naming: every narrative is named again once
        session.query(B.Belief).update({B.Belief.named_n: None}, synchronize_session=False)
        d["name_v"] = NAME_V
        r.detail = json.dumps(d)
        session.commit()
    done = 0
    for b in (session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None),
                                             B.Belief.last_ts >= now - 30 * 86400).all()):
        if done >= max_calls:
            break
        ls = session.query(B.BeliefLink.extract).filter(B.BeliefLink.belief_id.in_(B._ids_into(session, b.id)),
                                                        B.BeliefLink.extract.isnot(None)).all()
        n = len(ls)
        if n < 1 or (b.named_n and (n < 3 or n < b.named_n * RENAME_GROW)):
            continue                                  # never named from its stories → named now; else when it grew
        sents = list(dict.fromkeys(json.loads(e)["belief"] for (e,) in ls))[:14]
        if ask is None:
            from engine.narratives import ask_json as ask
        done += 1
        try:
            res = ask(_NAME.format(items="\n".join(f"- {s}" for s in sents)), max_tokens=160)
        except Exception:
            res = None
        if not isinstance(res, dict):
            continue
        b.named_n = n
        if res.get("one") is False:
            mixed[str(b.id)] = {"ts": now, "name": b.name, "stories": n}
            continue
        mixed.pop(str(b.id), None)
        if res.get("claim") and res.get("name"):
            changed = str(res["claim"])[:240] != b.claim
            b.claim, b.name = str(res["claim"])[:240], str(res["name"])[:60]
            b.action = str(res.get("action") or b.action or "")[:140] or None
            if changed:                               # its search phrases were made for the old belief: made again
                try:
                    from engine.narrative_life import BeliefTerms
                    session.query(BeliefTerms).filter(BeliefTerms.belief_id == b.id).delete(synchronize_session=False)
                except Exception:
                    pass
    d["mixed"] = mixed
    r.detail = json.dumps(d)
    session.commit()
    return done


def calibrate(session, now=None, ask=None):
    """While fewer than TARGET_PAIRS pairs are judged, judge more every run (needs the second model)."""
    from engine import audit as AU
    now = now or time.time()
    if ask is None:
        if not AU.configured():
            return 0
        ask = AU.judge
    n = session.query(AU.AuditPair).filter(AU.AuditPair.ts >= now - AU.PAIR_DAYS * 86400).count()
    done = 0
    for _ in range(PAIRS_PER_RUN):
        if n >= TARGET_PAIRS:
            break
        k, _a, _b = AU.check_pairs(session, now, ask)
        if not k:
            break
        n += k
        done += k
    session.commit()
    return done


def run(session=None, now=None, ask=None, judge=None):
    """Called from the collector: measure the common part when due, calibrate the line, regroup if it moved, rename."""
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        out = {"mu": measure_mu(session)}
        session.commit()
        out["pairs"] = calibrate(session, now, judge)
        out["regroup"] = regroup(session, now)
        try:
            out["same"] = same_check(session, now, ask)
        except Exception as e:
            session.rollback()
            print(f"⚠️ narratives same-check: {e}")
        out["renamed"] = rename(session, now, ask)
        return out
    finally:
        if own:
            session.close()


def _headline_status(session):
    try:
        from engine.narrative_voice import status
        return status(session)
    except Exception as e:
        return {"error": str(e)[:120]}


def _reread_status(session):
    try:
        from engine.beliefs import reread_status
        return reread_status(session)
    except Exception as e:
        return {"error": str(e)[:120]}


def status(session, now=None):
    r = row(session)
    j, mrg, how = line(session)
    d = json.loads(r.detail or "{}")
    return {"join": j, "merge": mrg, "line_from": how, "grouped_with": r.join_at, "space_version": r.version,
            "space_from_sentences": r.n, "last_regroup": d.get("last_regroup"), "reread": _reread_status(session),
            "headlines": _headline_status(session),
            "mixed_narratives": list((d.get("mixed") or {}).values()),
            "known_pairs_now": [{"sim": round(s, 3), "same": same} for s, same in known_sims(session)],
            "same_check": _same_status(session)}


def _same_status(session):
    """Close pairs of narratives the AI read: how many, how many were one belief, the latest ones."""
    try:
        _table(session)
        rows = session.query(NarrativeSame).order_by(NarrativeSame.ts.desc()).all()
        return {"pairs_read": len(rows), "same": sum(r.same for r in rows),
                "latest": [{"sim": r.sim, "same": bool(r.same)} for r in rows[:8]]}
    except Exception as e:
        session.rollback()
        return {"error": str(e)[:120]}
