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
   Nodes: the big themes, the brands, the stories; links: story → theme, story → brand, and brand ↔ brand
   when one headline names both. Hourly frames from the theme history (ThemeTick) let the page play the
   last days back: themes swell, stories appear and fade, brands get pulled in. "Spillover" = a brand that
   joins a theme where another brand is already in trouble.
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


def constellation(session, days=7, now=None):
    """Hourly frames of the theme world for the /network page (cached 10 min)."""
    from db.models import ThemeTick
    from engine.narratives import LABELS
    from engine.everyday import brand_in
    now = now or time.time()
    key = ("const", days)
    hit = _CACHE.get(key)
    if hit and now - hit[0] < 600:
        return hit[1]
    rows = (session.query(ThemeTick.ts, ThemeTick.theme, ThemeTick.strength, ThemeTick.top)
            .filter(ThemeTick.ts >= now - days * 86400).order_by(ThemeTick.ts).all())
    frames, cur, stories, brands, themes_seen = [], None, {}, {}, set()
    for ts, theme, strength, top in rows:
        if cur is None or ts - cur["ts"] > 600:          # one reading writes all themes within seconds
            cur = {"ts": ts, "themes": {}, "stories": {}}
            frames.append(cur)
        cur["themes"][theme] = strength or 0.0
        if strength:
            themes_seen.add(theme)
        for item in json.loads(top or "[]"):
            title, sid, w = item[0], item[1], item[2]
            b = (item[3] if len(item) > 3 else "") or brand_in([title or ""]) or ""
            if not sid:
                continue
            st = stories.setdefault(sid, {"id": "s:" + sid, "sid": sid, "title": title, "brand": b, "themes": [],
                                          "first": ts, "last": ts, "peak": 0.0})
            if theme not in st["themes"]:
                st["themes"].append(theme)
            st["last"], st["peak"] = max(st["last"], ts), max(st["peak"], w or 0)
            cur["stories"][sid] = max(cur["stories"].get(sid, 0), w or 0)
            if b:
                bk = b.lower().replace("’", "'")
                br = brands.setdefault(bk, {"id": "b:" + bk, "label": b, "first": ts, "stories": set()})
                br["stories"].add(sid)
    # brand ↔ brand: one headline naming both (boycott lists, "Dollar Tree and Dollar General…")
    from engine.everyday import FOOD_BRANDS
    co = {}
    for st in stories.values():
        low = (st["title"] or "").lower().replace("’", "'")
        named = sorted({b for b in brands if b in low})
        for i in range(len(named)):
            for j in range(i + 1, len(named)):
                co[(named[i], named[j])] = co.get((named[i], named[j]), 0) + 1
    nodes = [{"id": "t:" + k, "kind": "theme", "label": LABELS.get(k, k)} for k in sorted(themes_seen)]
    nodes += [{"id": b["id"], "kind": "brand", "label": b["label"], "first": b["first"], "stories": len(b["stories"])}
              for b in brands.values()]
    nodes += [{"id": s["id"], "kind": "story", "sid": s["sid"], "label": s["title"], "brand": s["brand"],
               "first": s["first"], "last": s["last"], "peak": round(s["peak"], 1)} for s in stories.values()]
    links = []
    for s in stories.values():
        for t in s["themes"]:
            if t in themes_seen:
                links.append({"source": s["id"], "target": "t:" + t, "kind": "theme"})
        if s["brand"]:
            links.append({"source": s["id"], "target": "b:" + s["brand"].lower().replace("’", "'"), "kind": "brand"})
    for (a, b), n in co.items():
        links.append({"source": "b:" + a, "target": "b:" + b, "kind": "co", "n": n})
    try:                                                  # narratives (beliefs) the stories carry — Shiller, phase A
        from engine.beliefs import links_for, enabled
        bl = links_for(session, list(stories)) if enabled() else {}
    except Exception:
        bl = {}
    seen_b = {}
    for sid, (bid, name, fam) in bl.items():
        if bid not in seen_b:
            seen_b[bid] = {"id": f"n:{bid}", "kind": "belief", "label": name, "family": fam, "stories": 0}
        seen_b[bid]["stories"] += 1
        links.append({"source": "s:" + sid, "target": f"n:{bid}", "kind": "belief"})
    nodes += list(seen_b.values())
    try:                                                  # constellations (6 Dec 2026): narratives close in meaning
        from engine.beliefs import constellation as _const
        for l in _const(session, days=days)["links"]:
            if l["kind"] == "meaning" and l["a"] in seen_b and l["b"] in seen_b:
                links.append({"source": f"n:{l['a']}", "target": f"n:{l['b']}", "kind": "related", "value": l["value"]})
    except Exception:
        pass
    out = {"days": days, "frames": [{"ts": f["ts"], "themes": f["themes"], "stories": f["stories"]} for f in frames],
           "nodes": nodes, "links": links, "spillover": spillover(frames, stories)}
    _CACHE[key] = (now, out)
    return out


def spillover(frames, stories):
    """Brands that joined a theme while another brand was already in it: [{theme, brand, after, at}]."""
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
