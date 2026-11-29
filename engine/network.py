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
                  appearing at their first post. Private people stay anonymous: only accounts with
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
            for a, b in g.get("edges", []):
                links.append({"source": "p" + str(a), "target": "p" + str(b), "kind": "follows"})
            people = {"accounts": len(g.get("nodes", [])), "groups": br.clusters, "largest_share": br.largest_share,
                      "checked": br.ts}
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
