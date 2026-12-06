"""
Networks (29 Nov 2026) — how stories spread, and how they hang together
========================================================================
Three network views, all read from data the system already records. Nothing here changes scores, the index,
listing or bets.

1. Syndication (news network)
   Many "outlets" are reprints of one article (AP / Reuters copies, sister sites). Articles whose headlines are
   the same once normalised form one group; the earliest is the original, the rest are reprints.
   independent outlets = outlets that wrote their own headline. Shown next to the raw count.

2. Story spread graph (per story, animated on the story page)
   news layer   — every outlet as a node, reprints linked to their original, in time order
   people layer — the most engaged Bluesky accounts posting about it (engine/bridges.py): node size =
                  followers, colour = separate group (who-follows-whom clusters), links = follows,
                  appearing at their first post. Diffusion: cascade() rebuilds who passed it to whom and
                  measures structural virality — broadcast vs person-to-person spread. Private people stay anonymous: only accounts with
                  10k+ followers carry their handle.

3. Constellation (industry view, /network)
   Narrative economics: big shifts come from clusters of overlapping stories that reinforce each other.
   Nodes: the narratives (beliefs read by meaning, engine/beliefs), the brands, the stories; links: story → narrative,
   story → brand, brand ↔ brand when one headline names both, narrative ↔ narrative when close in meaning. Frames every
   FRAME_H hours rebuilt from the stories' own times let the page play the last days back: narratives swell, stories
   appear and fade, brands get pulled in. "Spillover" = a brand that joins a narrative another brand is already in.
"""
import json
import re
import time

_NORM_RX = re.compile(r"[^a-z0-9 ]+")
_CACHE = {}


def _norm_title(t):
    t = (t or "").lower().replace("’", "'")
    t = re.split(r"\s[-|–—]\s", t)[0]                     # drop " - Outlet name" endings
    return " ".join(_NORM_RX.sub(" ", t).split()[:12])


def syndication(articles):
    """{"outlets", "independent", "reprints", "groups": [{"original": art, "copies": [arts]}]}"""
    from engine.narrative_index import outlet_name
    arts = sorted([a for a in (articles or []) if a.get("title")], key=lambda a: a.get("ts") or 0)
    groups, seen_outlets = {}, set()
    for a in arts:
        o = outlet_name(a.get("source") or "")
        if not o or o.lower() in seen_outlets:
            continue                                    # one entry per outlet
        seen_outlets.add(o.lower())
        k = _norm_title(a["title"])
        groups.setdefault(k, []).append({**a, "source": o})
    out = [{"original": g[0], "copies": g[1:]} for g in groups.values()]
    reprints = sum(len(g["copies"]) for g in out)
    return {"outlets": len(seen_outlets), "independent": len(out), "reprints": reprints, "groups": out}


def independent_outlets(articles):
    """THE outlet count of the whole site (1 Dec 2026): outlets that wrote their own story. A reprint or an
    aggregator copy (Yahoo / NewsBreak / MSN republishing the same headline) counts once, with its original —
    one newsroom is one outlet, however many apps carry it. Used for listing, tipping, going viral, the score's
    reach and the pace of new outlets. → sorted outlet names of the originals."""
    return sorted({g["original"]["source"] for g in syndication(articles)["groups"]})


def independent_since(articles, since):
    """How many independent outlets wrote their first story after `since`."""
    return sum(1 for g in syndication(articles)["groups"] if (g["original"].get("ts") or 0) >= since)


# ─────────────────────────── diffusion: who passed it to whom ───────────────────────────
BROADCAST_MAX = 2.0       # structural virality of a star (one source, everyone hears it directly) ≈ 2
VIRAL_MIN = 2.5           # ≥ this, with 3+ generations: person-to-person spread


def cascade(graph):
    """Rebuild the spreading tree from the posting accounts and who follows whom (Goel, Anderson, Hofman & Watts 2016,
    "The structural virality of online diffusion"). Each account is attributed to the account it follows that posted
    most recently before it — the most likely way it heard. Accounts that follow no earlier poster are seeds: they got
    the story from outside (news, a feed, an account we did not sample).

    kind: "separately" (no chain of 3+: people found it on their own, from news or feeds) · "broadcast" · "mixed" ·
    "person to person".
    structural virality = the average number of steps between two accounts in the largest tree. A broadcast (one big
    account, everyone hears it directly) stays near 2; real person-to-person spread over many generations goes higher.
    Approximate: a sample of the most engaged accounts, one page of follows each."""
    nodes = sorted([n for n in (graph or {}).get("nodes", []) if n.get("ts") is not None], key=lambda n: n["ts"])
    if len(nodes) < 3:
        return None
    follows = {}
    for a, b in (graph or {}).get("edges", []):
        follows.setdefault(a, set()).add(b)
    ts = {n["i"]: n["ts"] for n in nodes}
    parent = {}
    for n in nodes:
        earlier = [b for b in follows.get(n["i"], ()) if b in ts and ts[b] < n["ts"]]
        if earlier:
            parent[n["i"]] = max(earlier, key=lambda b: ts[b])
    kids = {}
    for c, p in parent.items():
        kids.setdefault(p, []).append(c)
    roots = [n["i"] for n in nodes if n["i"] not in parent]

    def members(r):
        out, st = [], [(r, 0)]
        while st:
            x, d = st.pop()
            out.append((x, d))
            st.extend((k, d + 1) for k in kids.get(x, ()))
        return out
    trees = [members(r) for r in roots]
    big = max(trees, key=len)
    depth = max(d for t in trees for _, d in t)
    sv = _wiener(big, parent) if len(big) >= 3 else None
    share = round(len(parent) / len(nodes), 2)
    kind = ("separately" if len(big) < 3 else
            "person to person" if sv is not None and sv >= VIRAL_MIN and depth >= 3 else
            "broadcast" if (sv is None or sv <= BROADCAST_MAX + 0.2) and depth <= 2 else "mixed")
    hub = max(kids, key=lambda k: len(kids[k])) if kids else None
    return {"accounts": len(nodes), "seeds": len(roots), "passed_on": len(parent), "passed_share": share,
            "generations": depth + 1, "largest_tree": len(big), "structural_virality": sv, "kind": kind,
            "hub_reach": len(kids.get(hub, [])) if hub is not None else 0,
            "edges": [[c, p] for c, p in parent.items()]}


def _wiener(tree, parent):
    """Average shortest-path length between all pairs of a tree (given as [(node, depth)])."""
    ids = [x for x, _ in tree]
    adj = {x: set() for x in ids}
    for x in ids:
        p = parent.get(x)
        if p in adj:
            adj[x].add(p)
            adj[p].add(x)
    total, pairs = 0, 0
    for i, src in enumerate(ids):
        dist, q = {src: 0}, [src]
        while q:
            y = q.pop(0)
            for z in adj[y]:
                if z not in dist:
                    dist[z] = dist[y] + 1
                    q.append(z)
        for dst in ids[i + 1:]:
            total += dist.get(dst, 0)
            pairs += 1
    return round(total / pairs, 2) if pairs else None


def story_graph(session, sid, snap):
    """Nodes and links for the story page's spread animation."""
    from db.models import StoryBridges
    syn = syndication(snap.get("articles") or [])
    nodes, links = [], []
    for gi, g in enumerate(syn["groups"]):
        o = g["original"]
        oid = f"n{gi}"
        nodes.append({"id": oid, "layer": "news", "label": o.get("source"), "ts": o.get("ts"),
                      "title": o.get("title"), "url": o.get("url"), "size": 1 + len(g["copies"]), "kind": "original"})
        for ci, c in enumerate(g["copies"]):
            cid = f"n{gi}c{ci}"
            nodes.append({"id": cid, "layer": "news", "label": c.get("source"), "ts": c.get("ts"),
                          "title": c.get("title"), "url": c.get("url"), "size": 1, "kind": "reprint"})
            links.append({"source": cid, "target": oid, "kind": "reprint"})
    people = None
    br = (session.query(StoryBridges).filter(StoryBridges.sid == sid, StoryBridges.status == "OK",
                                             StoryBridges.graph.isnot(None))
          .order_by(StoryBridges.ts.desc()).first())
    if br:
        try:
            g = json.loads(br.graph or "{}")
            for p in g.get("nodes", []):
                nodes.append({"id": "p" + str(p["i"]), "layer": "people", "label": p.get("handle"),
                              "ts": p.get("ts"), "size": p.get("followers") or 0, "group": p.get("group"),
                              "eng": p.get("eng"), "big": bool(p.get("handle"))})
            cas = cascade(g)
            passed = {(c, p) for c, p in (cas or {}).get("edges", [])}
            for a, b in g.get("edges", []):
                if (a, b) not in passed:
                    links.append({"source": "p" + str(a), "target": "p" + str(b), "kind": "follows"})
            for c, p in passed:                          # drawn as arrows: p → c (c heard it from p)
                links.append({"source": "p" + str(p), "target": "p" + str(c), "kind": "passed"})
            people = {"accounts": len(g.get("nodes", [])), "groups": br.clusters, "largest_share": br.largest_share,
                      "checked": br.ts, "cascade": {k: v for k, v in cas.items() if k != "edges"} if cas else None}
        except Exception:
            people = None
    ts = [n["ts"] for n in nodes if n.get("ts")]
    return {"syndication": {k: syn[k] for k in ("outlets", "independent", "reprints")}, "people": people,
            "nodes": nodes, "links": links, "t0": min(ts) if ts else None, "t1": max(ts) if ts else None}


FRAME_H = 3                 # one frame every 3 hours
STRENGTH_D = 7              # a narrative's strength in a frame: the weight of its stories of the 7 days before
SHOWN_D = 3                 # a story is lit for 3 days after it was read


def constellation(session, days=7, now=None):
    """Frames of the narrative world for the /network page (cached 10 min). Kind "theme" = a narrative (the page's
    anchor nodes), keyed by its id."""
    from engine import beliefs as B
    now = now or time.time()
    key = ("const", days)
    hit = _CACHE.get(key)
    if hit and now - hit[0] < 600:
        return hit[1]
    since = now - days * 86400
    rows = (session.query(B.BeliefLink.sid, B.BeliefLink.belief_id, B.BeliefLink.ts, B.BeliefLink.title, B.BeliefLink.brand,
                          B.BeliefLink.weight)
            .filter(B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= since - STRENGTH_D * 86400).all())
    res, links_ = {}, []
    for sid, bid, ts, title, brand, w in rows:
        if bid not in res:
            rb = B._resolve(session, bid)
            res[bid] = rb if rb is not None and rb.retired is None else None
        if res[bid] is not None:
            links_.append((sid, res[bid].id, ts, title or "", (brand or "").replace("’", "'"), max(0.5, w or 1.0)))
    narr = {b.id: b for b in res.values() if b is not None}
    stories, brands = {}, {}
    for sid, bid, ts, title, brand, w in links_:
        if ts < since:
            continue
        stories[sid] = {"id": "s:" + sid, "sid": sid, "title": title, "brand": brand, "themes": [str(bid)], "first": ts,
                        "last": ts + SHOWN_D * 86400, "peak": w}
        if brand:
            bk = B.bkey(brand)
            br = brands.setdefault(bk, {"id": "b:" + bk, "label": brand, "first": ts, "stories": set()})
            br["first"] = min(br["first"], ts)
            br["stories"].add(sid)
    frames = []
    step = FRAME_H * 3600
    t = since - since % step + step
    while t <= now + step - 1:
        tt = min(t, now)
        f = {"ts": tt, "themes": {}, "stories": {}}
        for sid, bid, ts, title, brand, w in links_:
            if tt - STRENGTH_D * 86400 < ts <= tt:
                f["themes"][str(bid)] = round(f["themes"].get(str(bid), 0.0) + w, 2)
                if sid in stories and tt - SHOWN_D * 86400 < ts:
                    f["stories"][sid] = w
        frames.append(f)
        t += step
    shown = {k for f in frames for k, v in f["themes"].items() if v}
    co = {}
    for st in stories.values():
        low = (st["title"] or "").lower().replace("’", "'")
        named = sorted({b for b in brands if b in low})
        for i in range(len(named)):
            for j in range(i + 1, len(named)):
                co[(named[i], named[j])] = co.get((named[i], named[j]), 0) + 1
    nodes = [{"id": "t:" + k, "kind": "theme", "label": narr[int(k)].name, "family": narr[int(k)].family or "other",
              "nid": int(k)} for k in sorted(shown, key=int)]
    nodes += [{"id": b["id"], "kind": "brand", "label": b["label"], "first": b["first"], "stories": len(b["stories"])}
              for b in brands.values()]
    nodes += [{"id": s["id"], "kind": "story", "sid": s["sid"], "label": s["title"], "brand": s["brand"],
               "first": s["first"], "last": s["last"], "peak": round(s["peak"], 1)} for s in stories.values()]
    links = []
    for s in stories.values():
        for k in s["themes"]:
            if k in shown:
                links.append({"source": s["id"], "target": "t:" + k, "kind": "theme"})
        if s["brand"]:
            links.append({"source": s["id"], "target": "b:" + B.bkey(s["brand"]), "kind": "brand"})
    for (a, b), n in co.items():
        links.append({"source": "b:" + a, "target": "b:" + b, "kind": "co", "n": n})
    try:                                                  # constellations: narratives close in meaning
        for l in B.constellation(session, days=max(days, 7))["links"]:
            if l["kind"] == "meaning" and str(l["a"]) in shown and str(l["b"]) in shown:
                links.append({"source": f"t:{l['a']}", "target": f"t:{l['b']}", "kind": "related", "value": l["value"]})
    except Exception:
        pass
    out = {"days": days, "frames": frames, "nodes": nodes, "links": links, "spillover": spillover(frames, stories)}
    _CACHE[key] = (now, out)
    return out


def spillover(frames, stories):
    """Brands that joined a narrative while another brand was already in it: [{theme (narrative id), brand, after, at}]."""
    out, inside = [], {}
    for f in frames:
        for sid in f["stories"]:
            st = stories.get(sid)
            if not st or not st["brand"]:
                continue
            for t in st["themes"]:
                have = inside.setdefault(t, {})
                b = st["brand"]
                if b.lower() not in {x.lower() for x in have}:
                    if have:
                        first_b = min(have, key=have.get)
                        out.append({"theme": t, "brand": b, "after": first_b, "at": f["ts"],
                                    "hours_after": round((f["ts"] - have[first_b]) / 3600, 1)})
                    have[b] = f["ts"]
    return out[-20:]
