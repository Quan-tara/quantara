"""
The community map (framework step 3, 6 Dec 2026) — who carries which narrative, and when a narrative crosses over.

A standing map of the Bluesky accounts that carry food & drink narratives (engine/narrative_posts, gated posts only):

  accounts      every author of a kept narrative post; for each, who they follow (up to FOLLOW_PAGES pages), refreshed
                every REFRESH_D days
  similarity    two accounts are close when they follow the same accounts (shared follows weighted by how rare the
                followed account is, cosine), plus a direct follow between them. Each account keeps its TOP_K closest.
  communities   Leiden community detection on that graph (leidenalg; networkx Louvain if it is missing), every
                DETECT_EVERY_D days or when the map grew by GROW_SHARE. Ids stay stable across runs (membership overlap).
                Groups smaller than MIN_SIZE stay "scattered".
  labels        the AI names each community from the accounts its members follow far more than everyone else and a few
                of their posts; the second model (engine/audit) checks the name fits — if it does not, the community
                is shown as "Circle N" with its accounts, never with a wrong name.
  homophily     per community: the share of its members' direct follows (inside the map) that stay inside it, against
                what its size alone would give. High = an echo chamber.
  bridges       per account: how evenly its closest accounts spread over communities (participation coefficient).
  new accounts  between detections, placed in the community of their closest mapped accounts (majority of TOP_K),
                so a narrative's crossing is seen within hours, not a week later.

Read by the narrative page (who carries it, crossings, bridges, brand audiences), the network page (the map) and the
"Will it cross over?" bet. Private people stay anonymous: only accounts with BIG+ followers are shown by handle.
"""
import hashlib
import json
import math
import time
from collections import Counter, defaultdict

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

FOLLOW_PAGES = 3
FOLLOWS_PER_RUN = 40
REFRESH_D = 30
DETECT_EVERY_D = 7
GROW_SHARE = 0.25
MIN_ACCOUNTS = 40
TOP_K = 15
MIN_SIM = 0.04
MIN_SIZE = 5
RESOLUTION = 1.0
HUB_SHARE = 0.3            # followed by more than this share of the map: carries no information about groups
KEEP_ID_JACCARD = 0.3
LABELS_PER_RUN = 3
MIN_AUTHORS = 3            # a narrative has "reached" a community when this many of its members carried it
BIG = 10000
LABEL_V = 2                # 2 = the name also says whether the community is in the US (13 Dec 2026)


class CommunityAccount(Base):
    __tablename__ = "community_accounts"

    did        = Column(String(80), primary_key=True)
    handle     = Column(String(120), nullable=True)
    followers  = Column(Integer, nullable=True)
    first_ts   = Column(Float, nullable=False)          # first kept narrative post
    last_ts    = Column(Float, nullable=False)
    follows    = Column(Text, nullable=True)            # JSON list of followed dids
    follows_ts = Column(Float, nullable=True)
    community  = Column(Integer, nullable=True, index=True)
    placed_ts  = Column(Float, nullable=True)           # when it got its community
    placed_by  = Column(String(8), nullable=True)       # "detect" | "nearest"
    bridge     = Column(Float, nullable=True)           # participation coefficient 0–1


class Community(Base):
    __tablename__ = "communities"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    label      = Column(String(60), nullable=True)
    about      = Column(String(240), nullable=True)
    label_ok   = Column(Integer, nullable=True)         # second model: 1 fits, 0 does not, None not checked
    label_for  = Column(String(16), nullable=True)      # membership hash the label was made for
    size       = Column(Integer, nullable=False, default=0)
    homophily  = Column(Float, nullable=True)           # share of members' direct follows (inside the map) that stay inside
    lift       = Column(Float, nullable=True)           # homophily ÷ the share its size alone would give
    top        = Column(Text, nullable=True)            # JSON: the accounts members follow far more than others
    created_ts = Column(Float, nullable=False)
    updated_ts = Column(Float, nullable=False)
    active     = Column(Integer, nullable=False, default=1)
    us         = Column(Integer, nullable=True)         # 13 Dec 2026: 1 = mostly US people, 0 = another country (left out)
    world      = Column(String(60), nullable=True)      # 13 Dec 2026: the broad group of people it belongs to
    world_for  = Column(String(16), nullable=True)      # the set of communities the grouping was made for


class CommunityRun(Base):
    __tablename__ = "community_runs"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    ts          = Column(Float, nullable=False, index=True)
    accounts    = Column(Integer, nullable=True)
    edges       = Column(Integer, nullable=True)
    communities = Column(Integer, nullable=True)
    quality     = Column(Float, nullable=True)          # modularity of the partition
    method      = Column(String(12), nullable=True)
    detail      = Column(Text, nullable=True)           # JSON: sizes, kept ids, stability


# ───────────────────────────── Bluesky ─────────────────────────────
def _follows_api(did):
    from engine.bridges import _get
    out, cursor = [], None
    for _ in range(FOLLOW_PAGES):
        params = {"actor": did, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        d = _get("app.bsky.graph.getFollows", params)
        out += [x.get("did") for x in d.get("follows", []) if x.get("did")]
        cursor = d.get("cursor")
        if not cursor:
            break
    return out


def _profiles_api(dids):
    from engine.bridges import _get
    out = {}
    for i in range(0, len(dids), 25):
        d = _get("app.bsky.actor.getProfiles", [("actors", x) for x in dids[i:i + 25]])
        for p in d.get("profiles", []):
            out[p.get("did")] = {"handle": p.get("handle"), "name": p.get("displayName") or p.get("handle"),
                                 "bio": (p.get("description") or "")[:160], "followers": p.get("followersCount") or 0}
    return out


# ───────────────────────────── the graph ─────────────────────────────
def similarity_graph(follows, k=TOP_K, min_sim=MIN_SIM):
    """follows: {did: set(followed dids)} → {(a, b): weight} undirected, each account keeping its k closest."""
    accts = [a for a, f in follows.items() if f]
    n = len(accts)
    if n < 2:
        return {}
    df = Counter(t for a in accts for t in follows[a])
    idf = {t: math.log(n / c) for t, c in df.items() if c >= 2 and c <= max(2, HUB_SHARE * n)}
    vec = {a: {t: idf[t] for t in follows[a] if t in idf} for a in accts}
    nrm = {a: math.sqrt(sum(w * w for w in v.values())) or 1.0 for a, v in vec.items()}
    inv = defaultdict(list)
    for a, v in vec.items():
        for t in v:
            inv[t].append(a)
    dot = defaultdict(float)
    for t, members in inv.items():
        w2 = idf[t] * idf[t]
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                dot[(a, b) if a < b else (b, a)] += w2
    sim = {p: d / (nrm[p[0]] * nrm[p[1]]) for p, d in dot.items()}
    acc = set(accts)
    for a in accts:                                  # a direct follow inside the map is a strong tie
        for b in follows[a]:
            if b in acc and b != a:
                p = (a, b) if a < b else (b, a)
                sim[p] = sim.get(p, 0.0) + 0.5
    best = defaultdict(list)
    for (a, b), w in sim.items():
        if w >= min_sim:
            best[a].append((w, b))
            best[b].append((w, a))
    keep = {}
    for a, lst in best.items():
        for w, b in sorted(lst, reverse=True)[:k]:
            keep[(a, b) if a < b else (b, a)] = round(w, 4)
    return keep


def detect(nodes, edges, seed=42):
    """→ (list of sets of nodes, modularity, method)."""
    idx = {v: i for i, v in enumerate(nodes)}
    try:
        import igraph as ig
        import leidenalg as la
        g = ig.Graph(n=len(nodes), edges=[(idx[a], idx[b]) for a, b in edges], directed=False)
        g.es["weight"] = list(edges.values())
        part = la.find_partition(g, la.RBConfigurationVertexPartition, weights="weight",
                                 resolution_parameter=RESOLUTION, seed=seed, n_iterations=-1)
        groups = [{nodes[i] for i in c} for c in part]
        return groups, round(g.modularity(part.membership, weights="weight"), 4), "leiden"
    except ImportError:
        import networkx as nx
        G = nx.Graph()
        G.add_nodes_from(nodes)
        G.add_weighted_edges_from((a, b, w) for (a, b), w in edges.items())
        groups = [set(c) for c in nx.community.louvain_communities(G, weight="weight", resolution=RESOLUTION, seed=seed)]
        return groups, round(nx.community.modularity(G, groups, weight="weight"), 4), "louvain"


def _hash(members):
    return hashlib.sha1("|".join(sorted(members)).encode()).hexdigest()[:16]


def participation(edges, comm):
    """{node: participation coefficient} — 0 = all its closest accounts in one community, → 1 = spread evenly."""
    w = defaultdict(lambda: defaultdict(float))
    for (a, b), x in edges.items():
        if comm.get(b) is not None:
            w[a][comm[b]] += x
        if comm.get(a) is not None:
            w[b][comm[a]] += x
    out = {}
    for v, by in w.items():
        k = sum(by.values())
        out[v] = round(1 - sum((x / k) ** 2 for x in by.values()), 3) if k else 0.0
    return out


# ───────────────────────────── keeping the map ─────────────────────────────
def _sync_accounts(session, now):
    """Every author of a kept narrative post is on the map."""
    from engine.narrative_posts import NarrativePost
    have = {d: a for d, a in ((a.did, a) for a in session.query(CommunityAccount).all())}
    rows = (session.query(NarrativePost.did, NarrativePost.handle, NarrativePost.ts).filter(NarrativePost.about == 1)
            .order_by(NarrativePost.ts).all())
    added = 0
    for did, handle, ts in rows:
        a = have.get(did)
        if a is None:
            a = CommunityAccount(did=did, handle=handle, first_ts=ts, last_ts=ts)
            session.add(a)
            have[did] = a
            added += 1
        else:
            a.last_ts = max(a.last_ts, ts)
            if handle:
                a.handle = handle
    return added


def _fetch_follows(session, now, fetch, profiles):
    todo = (session.query(CommunityAccount)
            .filter((CommunityAccount.follows_ts.is_(None)) | (CommunityAccount.follows_ts < now - REFRESH_D * 86400))
            .order_by(CommunityAccount.follows_ts.isnot(None), CommunityAccount.first_ts).limit(FOLLOWS_PER_RUN).all())
    done = []
    for a in todo:
        try:
            a.follows, a.follows_ts = json.dumps(list(dict.fromkeys(fetch(a.did)))), now
            done.append(a)
        except Exception as e:
            print(f"⚠️ community follows: {e}")
            break
    if done:
        try:
            pr = profiles([a.did for a in done])
            for a in done:
                if a.did in pr:
                    a.followers, a.handle = pr[a.did]["followers"], pr[a.did]["handle"] or a.handle
        except Exception as e:
            print(f"⚠️ community profiles: {e}")
    return done


def _follow_map(session):
    return {a.did: set(json.loads(a.follows)) for a in session.query(CommunityAccount).filter(CommunityAccount.follows.isnot(None)).all()}


def nearest(follows, targets, k=TOP_K):
    """The k closest accounts of each account in `targets` (same similarity as similarity_graph, computed for those only)."""
    accts = [a for a, f in follows.items() if f]
    n = len(accts)
    df = Counter(t for a in accts for t in follows[a])
    idf = {t: math.log(n / c) for t, c in df.items() if c >= 2 and c <= max(2, HUB_SHARE * n)}
    inv = defaultdict(list)
    for a in accts:
        for t in follows[a]:
            if t in idf:
                inv[t].append(a)
    nrm = {a: math.sqrt(sum(idf[t] ** 2 for t in follows[a] if t in idf)) or 1.0 for a in accts}
    acc = set(accts)
    out = {}
    for x in targets:
        dot = defaultdict(float)
        for t in follows.get(x, ()):
            if t in idf:
                for b in inv[t]:
                    if b != x:
                        dot[b] += idf[t] ** 2
        sims = {b: d / (nrm.get(x, 1.0) * nrm[b]) for b, d in dot.items()}
        for b in follows.get(x, ()):
            if b in acc and b != x:
                sims[b] = sims.get(b, 0.0) + 0.5
        for b in acc:
            if b != x and x in follows.get(b, ()):
                sims[b] = sims.get(b, 0.0) + 0.5
        out[x] = sorted(((w, b) for b, w in sims.items() if w >= MIN_SIM), reverse=True)[:k]
    return out


def _place_new(session, now, accounts, follows):
    """Accounts that got their follows after the last detection: the community most of their closest accounts are in."""
    placed = {a.did: a.community for a in session.query(CommunityAccount).filter(CommunityAccount.community.isnot(None)).all()}
    todo = [a for a in accounts if a.community is None]
    if not placed or not todo:
        return 0
    near = nearest(follows, [a.did for a in todo])
    n = 0
    for acc in todo:
        votes = Counter()
        for w, b in near.get(acc.did, []):
            if placed.get(b) is not None:
                votes[placed[b]] += w
        if votes:
            c, v = votes.most_common(1)[0]
            if v >= 0.5 * sum(votes.values()):
                acc.community, acc.placed_ts, acc.placed_by = c, now, "nearest"
                n += 1
    return n


def _due_detect(session, now, ready):
    last = session.query(CommunityRun).order_by(CommunityRun.ts.desc()).first()
    if ready < MIN_ACCOUNTS:
        return False
    if not last:
        return True
    return now - last.ts >= DETECT_EVERY_D * 86400 or ready >= (last.accounts or 0) * (1 + GROW_SHARE)


def run_detect(session, now):
    follows = _follow_map(session)
    edges = similarity_graph(follows)
    nodes = sorted({x for p in edges for x in p})
    if len(nodes) < MIN_ACCOUNTS:
        return None
    groups, q, method = detect(nodes, edges)
    groups = [g for g in groups if len(g) >= MIN_SIZE]
    old = defaultdict(set)
    for a in session.query(CommunityAccount).filter(CommunityAccount.community.isnot(None),
                                                    CommunityAccount.placed_by == "detect").all():
        old[a.community].add(a.did)
    pairs = sorted(((len(g & m) / len(g | m), i, cid) for i, g in enumerate(groups) for cid, m in old.items() if g & m),
                   reverse=True)
    ids, used = {}, set()
    for j, i, cid in pairs:
        if j >= KEEP_ID_JACCARD and i not in ids and cid not in used:
            ids[i] = cid
            used.add(cid)
    for i, g in enumerate(groups):
        if i not in ids:
            c = Community(size=len(g), created_ts=now, updated_ts=now, active=1)
            session.add(c)
            session.flush()
            ids[i] = c.id
    comm = {d: ids[i] for i, g in enumerate(groups) for d in g}
    pc = participation(edges, comm)
    for a in session.query(CommunityAccount).all():
        c = comm.get(a.did)
        if c != a.community:
            a.placed_ts = now
        a.community, a.placed_by, a.bridge = c, "detect" if c is not None else None, pc.get(a.did)
    # homophily from direct follows inside the map
    total = sum(1 for c in comm.values())
    stats = {}
    for i, g in enumerate(groups):
        cid = ids[i]
        inside = out = 0
        for a in g:
            for b in follows.get(a, ()):
                if b in comm and b != a:
                    if comm[b] == cid:
                        inside += 1
                    else:
                        out += 1
        h = inside / (inside + out) if inside + out else None
        exp = len(g) / total if total else None
        stats[cid] = (h, round(h / exp, 2) if h is not None and exp else None)
    live = set(ids.values())
    for c in session.query(Community).all():
        if c.id in live:
            g = groups[[i for i in ids if ids[i] == c.id][0]]
            c.size, c.updated_ts, c.active = len(g), now, 1
            c.homophily = round(stats[c.id][0], 3) if stats[c.id][0] is not None else None
            c.lift = stats[c.id][1]
            c.top = json.dumps(_distinctive(g, follows))
        else:
            c.active = 0
    between = community_ties(groups, ids, follows)
    kept = sum(1 for i in ids if ids[i] in old)
    session.add(CommunityRun(ts=now, accounts=len(nodes), edges=len(edges), communities=len(groups), quality=q, method=method,
                             detail=json.dumps({"sizes": sorted((len(g) for g in groups), reverse=True),
                                                "kept_ids": kept, "scattered": len(nodes) - total,
                                                "links": between})))
    session.commit()
    print(f"🧭 communities: {len(groups)} found among {len(nodes)} accounts ({method}, modularity {q})")
    return {"communities": len(groups), "accounts": len(nodes), "quality": q, "method": method}


def community_ties(groups, ids, follows, min_tie=0.02):
    """How close two communities are: cosine of what their members follow (rare accounts weigh more).
    → [[id, id, tie], …] strongest first."""
    n = len(follows) or 1
    df = Counter(t for f in follows.values() for t in f)
    idf = {t: math.log(n / c) for t, c in df.items() if c >= 2}
    prof = {}
    for i, g in enumerate(groups):
        v = Counter()
        for a in g:
            for t in follows.get(a, ()):
                if t in idf:
                    v[t] += idf[t]
        nr = math.sqrt(sum(x * x for x in v.values())) or 1.0
        prof[ids[i]] = ({t: x / nr for t, x in v.items()})
    out = []
    keys = sorted(prof)
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            pa, pb = prof[a], prof[b]
            if len(pa) > len(pb):
                pa, pb = pb, pa
            tie = sum(x * pb.get(t, 0.0) for t, x in pa.items())
            if tie >= min_tie:
                out.append([a, b, round(tie, 3)])
    return sorted(out, key=lambda x: -x[2])[:80]


def _distinctive(members, follows, n=12):
    """The accounts these members follow far more than the rest of the map: [[did, count, lift], …]."""
    allc = Counter(t for f in follows.values() for t in f)
    N, m = len(follows) or 1, len(members) or 1
    inc = Counter(t for a in members for t in follows.get(a, ()))
    out = []
    for t, c in inc.items():
        if c >= max(3, 0.2 * m):
            lift = (c / m) / (allc[t] / N)
            out.append((c * min(lift, 10), t, c, round(lift, 2)))
    return [[t, c, l] for _, t, c, l in sorted(out, reverse=True)[:n]]


# ───────────────────────────── naming ─────────────────────────────
_LABEL = """These Bluesky accounts form one community: they follow the same accounts far more than everyone else, and they
post about food & drink companies. The accounts they follow most distinctively:
{follows}
Some of their posts:
{posts}
Name the community as people would describe it (2-4 words, e.g. "progressive politics", "parents & family", "fitness &
nutrition", "farm & ranch", "finance & markets", "food media & chefs") and say who they are in one sentence.
us: are they mostly people in the United States (true), or mostly in another country — UK, Australia, Canada… (false)?
Answer JSON only: {{"label": "", "about": "", "us": true}}"""

_CHECK = """A community of social media accounts was named "{label}" ({about}).
The accounts its members follow most distinctively:
{follows}
Some of their posts:
{posts}
Does the name fit this community? Answer JSON only: {{"fits": true|false}}"""


def label_pending(session, now, ask, judge, profiles):
    from engine.narrative_posts import NarrativePost
    done = 0
    for c in session.query(Community).filter(Community.active == 1).order_by(Community.size.desc()).all():
        members = [d for (d,) in session.query(CommunityAccount.did).filter(CommunityAccount.community == c.id,
                                                                            CommunityAccount.placed_by == "detect").all()]
        h = _hash(members + [f"label-v{LABEL_V}"])          # a new naming prompt names every community once again
        if c.label_for == h or done >= LABELS_PER_RUN:
            continue
        top = json.loads(c.top or "[]")
        try:
            pr = profiles([t[0] for t in top])
        except Exception:
            pr = {}
        top_full = [{"did": t[0], "members": t[1], "lift": t[2], **(pr.get(t[0]) or {})} for t in top]
        c.top = json.dumps(top_full)
        fl = "\n".join(f'- @{x.get("handle") or "?"} ({x.get("name") or ""}): {x.get("bio") or ""}' for x in top_full if x.get("handle"))
        texts = [t for (t,) in session.query(NarrativePost.text).filter(NarrativePost.did.in_(members[:200]), NarrativePost.about == 1)
                 .order_by(NarrativePost.eng.desc()).limit(8).all() if t]
        ps = "\n".join(f"- {t.replace(chr(10), ' ')[:200]}" for t in texts)
        if not fl and not ps:
            continue
        res = ask(_LABEL.format(follows=fl or "(none known)", posts=ps or "(none)"), max_tokens=80)
        done += 1
        if not isinstance(res, dict) or not res.get("label"):
            continue
        c.label, c.about = str(res["label"])[:60], str(res.get("about") or "")[:240]
        c.us = 0 if res.get("us") is False else 1
        c.label_ok = None
        if judge is not None:
            v = judge(_CHECK.format(label=c.label, about=c.about, follows=fl or "(none known)", posts=ps or "(none)"), max_tokens=20)
            if isinstance(v, dict) and "fits" in v:
                c.label_ok = 1 if v.get("fits") else 0
        c.label_for = h
    if done:
        session.commit()
    return done


# ───────────────────────────── broad groups (13 Dec 2026) ─────────────────────────────
# Leiden splits one broad crowd into neighbouring circles ("progressive food politics", "progressive politics",
# "progressive food & politics"), so "reached 8 communities" overstated how far a narrative travelled. The AI puts the
# communities into a few broad groups of people, reading their names, who they are and how close they sit on the map;
# pages count the broad groups a narrative reached and show the circles inside each.
WORLD_V = 1
_WORLDS = """Communities of social media accounts that post about US food & drink companies. Each: its id, its name, who they
are, and the communities it sits closest to on the map (they follow the same accounts):
{items}

Put them into broad groups of people. Communities that are the same kind of people go together, even when their names
differ a little ("progressive politics" and "progressive food boycotts" are one group). A community unlike the others
stays alone. Name each group in 2-4 plain words anyone understands (e.g. "Progressive politics", "Cost of living",
"Food lovers & chefs", "Farmers & ranchers"). Every id exactly once.
Answer JSON only: {{"groups": [{{"name": "…", "ids": [1, 2]}}]}}"""


def _ties(session):
    run_ = session.query(CommunityRun).order_by(CommunityRun.ts.desc()).first()
    try:
        return (json.loads(run_.detail or "{}").get("links") or []) if run_ else []
    except Exception:
        return []


def group_worlds(session, ask, now=None):
    """One AI call whenever the set of named communities changed. → how many communities were placed."""
    cs = [c for c in session.query(Community).filter(Community.active == 1).all() if c.us != 0]
    if len(cs) < 2:
        return 0
    key = _hash([f"{c.id}:{name(c)}" for c in sorted(cs, key=lambda c: c.id)] + [f"w{WORLD_V}"])
    if all(c.world_for == key for c in cs):
        return 0
    near = defaultdict(list)
    for a, b, t in _ties(session):
        near[a].append((t, b))
        near[b].append((t, a))
    byid = {c.id: c for c in cs}
    lines = []
    for c in sorted(cs, key=lambda c: -(c.size or 0)):
        close = [byid[b] for _, b in sorted(near.get(c.id, []), reverse=True) if b in byid][:3]
        if c.label and c.label_ok != 0:
            who = f'"{c.label}" — {c.about or ""}'
        else:
            top = [x.get("handle") for x in json.loads(c.top or "[]") if isinstance(x, dict) and x.get("handle")][:5]
            who = "(no name) — they follow " + (", ".join("@" + h for h in top) or "accounts we could not read")
        lines.append(f"{c.id}: {who}" + (f" · closest: {', '.join(str(x.id) for x in close)}" if close else ""))
    res = ask(_WORLDS.format(items="\n".join(lines)), max_tokens=60 + 30 * len(cs))
    groups = (res or {}).get("groups") if isinstance(res, dict) else None
    if not isinstance(groups, list):
        return 0
    seen = {}
    for g in groups:
        nm = str((g or {}).get("name") or "").strip()[:60]
        for i in (g or {}).get("ids") or []:
            try:
                i = int(i)
            except (TypeError, ValueError):
                continue
            if i in byid and i not in seen and nm:
                seen[i] = nm
    if len(seen) < len(cs) - max(1, len(cs) // 5):    # a partial answer is not used: asked again next run
        return 0
    for c in cs:
        c.world = seen.get(c.id) or name(c)           # one the AI left out stands alone, under its own name
        c.world_for = key
    session.commit()
    return len(cs)


def world_of(c):
    if c is None:
        return "scattered"
    return c.world or name(c)


def name(c):
    """What a page shows: the AI name only when the second model did not reject it."""
    if c is None:
        return "scattered"
    return c.label if c.label and c.label_ok != 0 else f"Circle {c.id}"


# ───────────────────────────── the run ─────────────────────────────
def run(session=None, now=None, fetch=None, profiles=None, ask=None, judge="default"):
    from engine import social as S
    if fetch is None:
        if not S.configured() or time.time() < S._state.get("blocked_until", 0):
            return {}
        fetch, profiles = _follows_api, _profiles_api
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        added = _sync_accounts(session, now)
        session.commit()
        got = _fetch_follows(session, now, fetch, profiles)
        session.commit()
        out = {"added": added, "follows": len(got)}
        ready = session.query(CommunityAccount).filter(CommunityAccount.follows.isnot(None)).count()
        if _due_detect(session, now, ready):
            out["detect"] = run_detect(session, now)
        elif got:
            out["placed"] = _place_new(session, now, got, _follow_map(session))
            session.commit()
        if ask is None:
            from engine.narratives import ask_json as ask
        if judge == "default":
            from engine.audit import judge as _j, configured
            judge = _j if configured() else None
        out["labelled"] = label_pending(session, now, ask, judge, profiles or _profiles_api)
        try:
            out["grouped"] = group_worlds(session, ask, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ community groups: {e}")
        return out
    finally:
        if own:
            session.close()


# ───────────────────────────── reading the map ─────────────────────────────
def _communities(session):
    return {c.id: c for c in session.query(Community).all()}


def placements(session, dids):
    return {a.did: a for a in session.query(CommunityAccount).filter(CommunityAccount.did.in_(list(dids) or ["-"])).all()}


def reached(posts, acc, before=None):
    """{community: ts it was reached} — the time its MIN_AUTHORS-th member carried the narrative. Only accounts
    placed in their community before `before` count (so accounts made to win a bet never do)."""
    seen, out = defaultdict(set), {}
    for p in posts:                                  # oldest first
        a = acc.get(p.did)
        if not a or a.community is None or (before and (a.placed_ts or 0) >= before):
            continue
        s = seen[a.community]
        if p.did not in s:
            s.add(p.did)
            if len(s) == MIN_AUTHORS:
                out[a.community] = p.ts
    return out


def for_belief(session, ids, days=14, now=None):
    """Who carries the narrative: communities, crossings, bridges, unmapped share."""
    from engine.narrative_posts import posts as gated
    now = now or time.time()
    ps = gated(session, ids, now - days * 86400, now + 1)
    if not ps:
        return None
    authors = list(dict.fromkeys(p.did for p in ps))
    cm = _communities(session)
    # 13 Dec 2026: Quantara is US only — accounts in a community outside the US are left out of footprints and crossings
    abroad = {c.id for c in cm.values() if c.us == 0}
    allp = placements(session, authors)
    acc = {d: a for d, a in allp.items() if a.community not in abroad}
    by = Counter(acc[d].community for d in authors if d in acc and acc[d].community is not None)
    mapped = sum(by.values())
    reach_at = reached(ps, acc)
    rows = [{"id": c, "name": name(cm.get(c)), "about": (cm.get(c).about if cm.get(c) and cm.get(c).label_ok != 0 else None),
             "world": world_of(cm.get(c)), "named": bool(cm.get(c) and cm.get(c).label and cm.get(c).label_ok != 0),
             "authors": k, "share": round(k / mapped, 3), "reached_at": reach_at.get(c),
             "homophily": cm.get(c).homophily if cm.get(c) else None}
            for c, k in by.most_common()]
    # 13 Dec 2026: the broad groups of people it reached (circles of the same crowd counted once)
    wd = {}
    for r in rows:
        w = wd.setdefault(r["world"], {"name": r["world"], "authors": 0, "circles": [], "reached_at": None})
        w["authors"] += r["authors"]
        w["circles"].append(r["id"])
        if r["reached_at"] and (w["reached_at"] is None or r["reached_at"] < w["reached_at"]):
            w["reached_at"] = r["reached_at"]
    worlds = sorted(wd.values(), key=lambda w: -w["authors"])
    for w in worlds:
        w["share"] = round(w["authors"] / mapped, 3) if mapped else 0
    # for the animation: each mapped person's first post carrying it, oldest first (no names)
    first = {}
    for p in ps:
        if p.did in acc and acc[p.did].community is not None and p.did not in first:
            first[p.did] = (p.ts, acc[p.did].community)
    timeline = [{"t": t, "c": c} for t, c in sorted(first.values())]
    bridges = sorted((acc[d] for d in authors if d in acc and (acc[d].bridge or 0) >= 0.5), key=lambda a: -(a.bridge or 0))
    return {"posts": len(ps), "authors": len(authors), "mapped": mapped, "communities": rows,
            "worlds": worlds, "reached_worlds": sum(1 for w in worlds if w["reached_at"]), "timeline": timeline,
            "ties": [[a, b, t] for a, b, t in _ties(session) if a in by and b in by],
            "outside_us_left_out": len(allp) - len(acc),
            "reached": len(reach_at), "concentration": rows[0]["share"] if rows else None,
            "crossings": sorted(({"id": c, "name": name(cm.get(c)), "ts": t} for c, t in reach_at.items()), key=lambda x: x["ts"]),
            "bridges": {"count": len(bridges),
                        "public": [{"handle": a.handle, "followers": a.followers} for a in bridges if (a.followers or 0) >= BIG][:5]},
            "map_ready": session.query(CommunityRun.id).first() is not None}


def brand_audience(session, brand, days=30, now=None):
    """{community: share} of the mapped accounts whose kept narrative posts name the brand."""
    from engine.narrative_posts import NarrativePost
    import re
    now = now or time.time()
    rx = re.compile(r"(?<![\w])" + re.escape(brand.lower().replace("’", "'")) + r"(?![\w])")
    dids = {d for d, t in session.query(NarrativePost.did, NarrativePost.text)
            .filter(NarrativePost.about == 1, NarrativePost.ts >= now - days * 86400).all()
            if t and rx.search(t.lower().replace("’", "'"))}
    acc = placements(session, dids)
    by = Counter(a.community for a in acc.values() if a.community is not None)
    n = sum(by.values())
    return ({c: k / n for c, k in by.items()}, n) if n else ({}, 0)


def exposure(session, narrative_share, brands, min_accounts=10, now=None):
    """How much of each brand's audience sits in the communities carrying the narrative (0–1, overlap of the two)."""
    out = []
    for b in brands:
        aud, n = brand_audience(session, b, now=now)
        if n < min_accounts:
            continue
        out.append({"brand": b, "overlap": round(sum(min(aud.get(c, 0), s) for c, s in narrative_share.items()), 3),
                    "audience_accounts": n})
    return sorted(out, key=lambda x: -x["overlap"])


def overview(session, days=14, now=None):
    """The map for the network page: communities, how they link, and which narratives each carries."""
    from engine.narrative_posts import NarrativePost
    from engine.beliefs import _resolve
    now = now or time.time()
    run_ = session.query(CommunityRun).order_by(CommunityRun.ts.desc()).first()
    cs = session.query(Community).filter(Community.active == 1).order_by(Community.size.desc()).all()
    acc = {a.did: a.community for a in session.query(CommunityAccount.did, CommunityAccount.community)
           .filter(CommunityAccount.community.isnot(None)).all()}
    carry = defaultdict(Counter)
    names = {}
    for bid, did in set(session.query(NarrativePost.belief_id, NarrativePost.did)
                        .filter(NarrativePost.about == 1, NarrativePost.ts >= now - days * 86400).all()):
        if did in acc:
            b = _resolve(session, bid)
            if b:
                carry[acc[did]][b.id] += 1
                names[b.id] = b.name
    links = [{"a": x, "b": y, "ties": wt} for x, y, wt in (json.loads(run_.detail or "{}").get("links") or [])] if run_ else []
    total = session.query(CommunityAccount).count()
    return {"ready": run_ is not None, "accounts": total,
            "last_run": {"ts": run_.ts, "accounts": run_.accounts, "communities": run_.communities, "quality": run_.quality,
                         "method": run_.method} if run_ else None,
            "communities": [{"id": c.id, "name": name(c), "about": c.about if c.label_ok != 0 else None, "size": c.size,
                             "outside_us": c.us == 0,
                             "homophily": c.homophily, "lift": c.lift, "label_checked": c.label_ok,
                             "follows": [{"handle": x.get("handle"), "name": x.get("name")} for x in json.loads(c.top or "[]")
                                         if isinstance(x, dict) and x.get("handle") and (x.get("followers") or 0) >= BIG][:6],
                             "narratives": [{"id": b, "name": names[b], "authors": k} for b, k in carry[c.id].most_common(5)]}
                            for c in cs],
            "links": links}


def known_check(seed=7):
    """Automatic check: a planted graph (4 groups that follow their own accounts) must come back as 4 communities.
    → (n, agree, bad): agree = accounts put with their own group (best match per found community)."""
    import random
    rnd = random.Random(seed)
    follows = {}
    for g in range(4):
        pool = [f"t{g}_{i}" for i in range(60)]
        shared = [f"s{i}" for i in range(30)]
        for m in range(25):
            follows[f"a{g}_{m}"] = set(rnd.sample(pool, 25) + rnd.sample(shared, 8))
    edges = similarity_graph(follows)
    nodes = sorted({x for p in edges for x in p})
    groups, q, method = detect(nodes, edges)
    agree = 0
    for g in groups:
        c = Counter(x.split("_")[0] for x in g)
        agree += c.most_common(1)[0][1]
    n = len(follows)
    bad = [] if len(groups) == 4 else [{"expected": 4, "found": len(groups), "method": method}]
    return n, agree if not bad else min(agree, n - 1), bad
