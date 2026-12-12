"""
Story listing
=============
A story becomes LISTED when, in a collector run,
    story score >= LIST_SCORE   and   outlets >= LIST_MIN_OUTLETS.
It stays listed for LIST_WINDOW_H hours (72 h), then CLOSES with a final score —
the number grow/fade positions will settle on in the next step.

While listed the score is recomputed every run:
  • story still in the news  → score from this run's articles (story_score)
  • story dropped out        → same formula on the stored article list, so the
                               score fades with freshness instead of jumping to 0
Every run adds a point to the story's score history (narrative_points).
A story is listed at most once (same sid never relists).

Only outside news sources feed this. Nothing users do on the site is an input.
"""

import json
import time

import sqlalchemy as sa

from db.models import Narrative, NarrativePoint

LIST_SCORE       = 30.0
LIST_MIN_OUTLETS = 4
LIST_WINDOW_H    = 48          # 2 days: quicker answers, more reasons to come back
BACKFILL_H       = 72      # history copied from earlier readings when a story lists
MAX_ARTICLES     = 200     # 12 Dec 2026: outlets are counted from the kept (AI-read) articles only


_KEEP = ("bet", "short_title", "title_by", "title_v", "delisted", "merged_into", "lead_brand",
         "origin", "follows", "escalated_from", "escalated_to", "listed_title", "judged", "pending", "judged_v", "also")


def _lead_brand(title):
    try:
        from engine.everyday import brand_in
        return brand_in([title or ""])
    except Exception:
        return None


def _same_brand(a, b):
    return (a or "").lower().replace("’", "'") == (b or "").lower().replace("’", "'")


def _clean_snapshot(snap, lead):
    """Drop articles that name a different brand from a stored story (also when the story is
    no longer in the news), and fix its outlet list and brand. Returns True if anything changed."""
    if not lead:
        return False
    arts = snap.get("articles", [])
    keep = [a for a in arts if not (_lead_brand(a.get("title")) and not _same_brand(_lead_brand(a.get("title")), lead))]
    changed = len(keep) != len(arts) or not _same_brand(snap.get("company"), lead) or snap.get("lead_brand") != lead
    if changed:
        snap["articles"] = keep
        if len(keep) != len(arts):
            from engine.network import independent_outlets
            snap["outlet_names"] = independent_outlets(keep)
            snap["outlets"] = len(snap["outlet_names"])
            if any(a.get("region") for a in keep):
                snap["regions"] = sorted({a["region"] for a in keep if a.get("region")})
            si = snap.get("score_inputs")
            if isinstance(si, dict):
                si["outlets"] = snap["outlets"]
                if "outlets_eff" in si:
                    si["outlets_eff"] = min(si.get("outlets_eff") or 0, snap["outlets"])
            if snap.get("outlets_eff") is not None:
                snap["outlets_eff"] = min(snap["outlets_eff"], snap["outlets"])
        snap["company"], snap["lead_brand"] = lead, lead
    return changed


def _snapshot(s, old=None, lead=None):
    """What we keep about a story so its page and its score survive after it leaves the news.
    Keys set once (the bet line, the short title, moderator flags, the story's brand) are carried over.
    `lead`: the brand the story is about. Articles that name a DIFFERENT brand are never kept."""
    kept = {k: (old or {})[k] for k in _KEEP if k in (old or {})}
    lead = kept.get("lead_brand") or lead or _lead_brand(s.get("title"))
    if lead:
        kept["lead_brand"] = lead
    from engine.story_articles import h as _h
    jd = (old or {}).get("judged") or {}
    # 12 Dec 2026: an article the AI read as this story, or one from a story folded into it, is never dropped for naming
    # another brand first (one recall names Waffle House, Wendy's and Dairy Queen)
    other = lambda a: (not a.get("_also") and jd.get(_h(a.get("title"))) != 1 and lead and _lead_brand(a.get("title"))
                       and not _same_brand(_lead_brand(a.get("title")), lead))
    arts = {(a["title"], a["source"]): a for a in (old or {}).get("articles", []) if not other(a)}
    for a in s.get("members", []):
        if not other(a):
            arts[(a["title"], a["source"])] = a
    dropped = any(other(a) for a in (old or {}).get("articles", []) + list(s.get("members", [])))
    arts = sorted(arts.values(), key=lambda a: a["ts"], reverse=True)[:MAX_ARTICLES]
    # independent outlets only (1 Dec 2026): from the articles we keep, plus this reading's own count (it may see
    # older articles than the MAX_ARTICLES we store). Old lists are not carried over: they counted reprints.
    from engine.network import independent_outlets
    outlets = independent_outlets(arts)
    if not dropped:
        outlets = sorted(set(outlets) | set(s.get("all_outlets") or []))
    return {
        **kept,
        "outlets": len(outlets),
        "outlet_names": outlets,
        "articles": arts,
        # current regions only (older readings may carry tags from before the outlet-based fix)
        "regions": sorted(s.get("regions") or (old or {}).get("regions", [])),
        "categories": sorted(set((old or {}).get("categories", [])) | set(s.get("categories") or [])),
        "severity": max(float((old or {}).get("severity", 0)), float(s.get("severity") or 0)),
        "tokens": list(s.get("tokens") or (old or {}).get("tokens", []))[:40],
        "hazards": list(s.get("hazards") or (old or {}).get("hazards", [])),
        "ts": max(float((old or {}).get("ts", 0)), float(s.get("ts") or 0)),
        # the brand named in the story's own main headline wins (a group can contain other brands' articles)
        "company": lead or _lead_brand(s.get("title")) or s.get("company") or (old or {}).get("company"),
        "sector": s.get("sector") or (old or {}).get("sector"),
        "trending": s.get("trending") or (old or {}).get("trending"),
        "outlets_eff": s.get("outlets_eff", (old or {}).get("outlets_eff")),
        "first_ts": min(x for x in [(old or {}).get("first_ts"), s.get("first_ts")] if x) if (s.get("first_ts") or (old or {}).get("first_ts")) else None,
    }


def _inputs_from_snapshot(snap, now):
    recent = sum(1 for a in snap.get("articles", []) if a["ts"] >= now - 12 * 3600)
    return {"outlets": snap.get("outlets", 0), "outlets_eff": snap.get("outlets_eff"),
            "regions": snap.get("regions", []), "severity": snap.get("severity", 0),
            "recent_12h": recent, "ts": snap.get("ts") or now}


def _inputs_from_live(s):
    return {k: s.get(k) for k in ("outlets", "outlets_eff", "regions", "severity", "recent_12h", "ts")}


def _score_from_snapshot(snap, now):
    """Score of a listed story that isn't in this run's news: same formula, stored articles."""
    from engine.narrative_index import story_score
    return story_score(_inputs_from_snapshot(snap, now), now)


# Per-arena listing rules. Brand scandals get far wider coverage than food recalls,
# so the bar is higher; DAILY_CAP stops a flood on a busy news day (highest scores first).
# "listing": False → the arena still updates and closes what it already listed, but lists
# nothing new. The game now lists only relatable everyday stories; food-safety recalls and
# formal brand scandals (court filings, fines) stay out of it. Food still feeds the FSNI.
ARENA_RULES = {
    "food":     {"score": LIST_SCORE, "outlets": LIST_MIN_OUTLETS, "daily_cap": None, "listing": False},
    "brands":   {"score": 40.0, "outlets": 6, "daily_cap": 5, "listing": False},
    # 22 Nov 2026 — the backbone model: a brand story is listed the moment it starts SPREADING
    # (engine/tipping.py), with one question: "Will this story tip within 5 days?". No score bar.
    "everyday": {"score": 0.0, "outlets": 3, "daily_cap": 6, "listing": True,
                 "stakes": True, "bet": "tip"},
}


def rules_for(arena):
    return ARENA_RULES.get(arena or "food", ARENA_RULES["food"])


def _arena_filter(q, arena):
    if (arena or "food") == "food":
        return q.filter(sa.or_(Narrative.arena == "food", Narrative.arena.is_(None)))
    return q.filter(Narrative.arena == arena)


def history_from_readings(session, sid, since_ts, arena="food"):
    """Score points for a story from the per-reading story_index (before it was listed)."""
    if (arena or "food") != "food":
        rows = session.execute(sa.text(
            "SELECT ts, story_index FROM arena_readings WHERE arena = :ar AND ts >= :a "
            "AND story_index LIKE :pat ORDER BY ts"
        ), {"ar": arena, "a": since_ts, "pat": f'%"sid": "{sid}"%'}).fetchall()
        out = []
        for ts, h in rows:
            try:
                for x in json.loads(h) or []:
                    if x.get("sid") == sid:
                        out.append((float(ts), float(x.get("score") or 0)))
                        break
            except Exception:
                continue
        return out
    rows = session.execute(sa.text(
        "SELECT ts, headlines FROM index_ticks WHERE ts >= :a AND headlines LIKE :pat ORDER BY ts"
    ), {"a": since_ts, "pat": f'%"sid": "{sid}"%'}).fetchall()
    out = []
    for ts, h in rows:
        try:
            for x in (json.loads(h) or {}).get("story_index") or []:
                if x.get("sid") == sid:
                    out.append((float(ts), float(x.get("score") or 0)))
                    break
        except Exception:
            continue
    return out


def _price_point(session, n, now):
    """Market price at this reading = base (score, or the line-bet chance in %) + crowd lean."""
    sid = n.sid
    try:
        from db.models import StoryMarket, StoryPricePoint
        from engine.story_market import grow_price, base_for
        m = session.query(StoryMarket).filter(StoryMarket.sid == sid).first()
        if m and m.status != "OPEN":
            return
        session.add(StoryPricePoint(sid=sid, ts=now, price=round(grow_price(base_for(n), m.crowd_offset if m else 0), 2)))
    except Exception as e:
        print(f"⚠️ price point error {sid}: {e}")


def _settle(session, sid, final=None, refund=False):
    try:
        from engine.story_market import settle
        k = settle(session, sid, final=final, refund=refund)
        if k:
            print(f"💰 {'Refunded' if refund else 'Settled'} {k} position(s) on story {sid}"
                  + ("" if refund else f" at final score {final:.1f}"))
    except Exception as e:
        print(f"⚠️ story settlement error {sid}: {e}")


def listed_for_matching(session, arena="food"):
    """LISTED stories of one arena in the shape assign_story_ids matches against."""
    out = []
    for n in _arena_filter(session.query(Narrative).filter(Narrative.status.in_(["LISTED", "DELISTED"])), arena).all():
        snap = json.loads(n.snapshot or "{}")
        out.append({"sid": n.sid, "first_seen": n.first_seen, "score": n.last_score,
                    "tokens": snap.get("tokens", []), "hazards": snap.get("hazards", []),
                    "company": snap.get("lead_brand") or _lead_brand(n.title) or snap.get("company"),
                    "title": n.title})
    return out


TALK_MIN_VIDEOS = 6


def talk_level(session, sid, company=None):
    """Are people actually talking about this story? (posts, videos, rising) from the latest
    social checks: Bluesky posts about it (24 h), YouTube videos about it (3 days), and whether
    the brand is spiking on Bluesky right now."""
    from db.models import SocialSignal
    posts = videos = None
    for r in (session.query(SocialSignal).filter(SocialSignal.sid == sid, SocialSignal.status == "OK",
                                                 SocialSignal.ts >= time.time() - 6 * 3600)
              .order_by(SocialSignal.ts).all()):
        if r.source == "youtube":
            videos = r.posts
        else:
            posts = r.posts
    rising = False
    if company:
        try:
            from engine.discovery import rising as _rising
            c = company.lower().replace("’", "'")
            rising = any(x["brand"] == c or x["brand"] in c for x in _rising(session))
        except Exception:
            pass
    return posts, videos, rising


def talked_about(session, sid, company, min_talk):
    posts, videos, rising = talk_level(session, sid, company)
    return rising or (posts or 0) >= min_talk or (videos or 0) >= TALK_MIN_VIDEOS


def _group_of(n, snap, live):
    """This reading's news group for a listed story — together with the groups of the stories folded into it
    (engine/story_articles.merge_duplicates). Their articles are marked, so no brand-word rule drops them: the AI reads
    each against the story's headline."""
    base = live.get(n.sid) or live.get(snap.get("follows") or "")
    extra = [live[x] for x in (snap.get("also") or []) if x in live]
    if not extra:
        return base
    out = dict(base) if base else {**extra[0], "title": n.title, "url": n.url, "source": n.source}
    seen = {(a.get("title"), a.get("source")) for a in out.get("members") or []}
    mem = list(out.get("members") or [])
    for g in extra:
        for a in g.get("members") or []:
            if (a.get("title"), a.get("source")) not in seen:
                seen.add((a.get("title"), a.get("source")))
                mem.append({**a, "_also": True})
    out["members"] = mem
    out["all_outlets"] = sorted(set(out.get("all_outlets") or []).union(*[set(g.get("all_outlets") or []) for g in extra]))
    return out


def update_listings(stories, session, now=None, arena="food"):
    """Call once per collector run of an arena, after assign_story_ids. Marks stories with
    listed / closes_at and keeps the narratives tables up to date. Only touches that arena."""
    now = now or time.time()
    arena = arena or "food"
    rules = rules_for(arena)
    if rules.get("bet") == "tip":
        try:
            from db.database import SessionLocal as _SL
            from engine.tipping import maybe_calibrate
            maybe_calibrate(_SL)
        except Exception as e:
            print(f"⚠️ tip calibration start error: {e}")
    live = {s["sid"]: s for s in stories if s.get("sid")}
    known = {n.sid: n for n in session.query(Narrative).filter(Narrative.sid.in_(list(live) or ["-"])).all()}
    active = _arena_filter(session.query(Narrative).filter(Narrative.status == "LISTED"), arena).all()
    for n in active:
        known.setdefault(n.sid, n)

    # 0) a listed story that is no longer separate in the news but has been absorbed by
    #    another listed story (same event, different words) → MERGED into that story
    from engine.narrative_index import same_event
    listed_live = [s for s in stories if s["sid"] in known and known[s["sid"]].status == "LISTED"]
    for n in list(active):
        if n.sid in live:
            continue
        snap = json.loads(n.snapshot or "{}")
        if snap.get("follows") or (snap.get("bet") or {}).get("viral"):
            continue
        tk, hz = set(snap.get("tokens", [])), set(snap.get("hazards", []))
        mine = (snap.get("company") or "").lower()
        into = next((s for s in listed_live if s["sid"] != n.sid
                     and not (mine and (s.get("company") or "").lower() and mine != (s.get("company") or "").lower())
                     and (same_event(tk, hz, set(s["tokens"]), set(s["hazards"]))
                          or (mine and mine == (s.get("company") or "").lower() and len(tk & set(s["tokens"])) >= 3))), None)
        if into:
            snap["merged_into"] = into["sid"]
            n.snapshot = json.dumps(snap)
            n.status, n.closed_at = "MERGED", now
            n.final_score = n.last_score
            active.remove(n)
            _settle(session, n.sid, refund=True)
            print(f"🔗 Story merged  {n.sid} → {into['sid']}  {n.title[:60]}")

    # 0b) social-first stories pick up their brand's news coverage; then every article a listed story picks up is
    #     read by the AI against its listing headline (engine/story_articles)
    if rules.get("bet") == "tip":
        from engine.social_first import absorb
        for n in active:
            try:
                absorb(n, stories)
            except Exception as e:
                print(f"⚠️ social story {n.sid}: {e}")
    try:
        from engine import story_articles as SA
        snaps, jobs = {}, []
        for n in active:
            sn = json.loads(n.snapshot or "{}")
            s_ = _group_of(n, sn, live)
            snaps[n.sid] = sn
            jobs.append((n.sid, sn, sn.get("lead_brand") or sn.get("company"), (s_ or {}).get("members") or []))
        if SA.judge(jobs):
            for n in active:
                n.snapshot = json.dumps(snaps[n.sid])
    except Exception as e:
        print(f"⚠️ story articles: {e}")

    # 1) update / close what is already listed
    for n in active:
        snap = json.loads(n.snapshot or "{}")
        s = _group_of(n, snap, live)
        lead = snap.get("lead_brand") or _lead_brand(n.title) or snap.get("company")
        if s and lead and _lead_brand(s.get("title")) and not _same_brand(_lead_brand(s.get("title")), lead):
            s = None                       # this reading's group is about another brand — keep our own record
        if not s and _clean_snapshot(snap, lead):    # not in the news right now: still clean the record
            n.snapshot = json.dumps(snap)
            print(f"🧹 Story {n.sid}: kept only {lead} articles ({snap['outlets']} outlets)")
        from engine import story_articles as SA
        anchor = _anchor(snap, n)
        if s:
            snap = _snapshot(s, snap, lead)
            dropped = SA.apply(snap)
            if anchor and (dropped or snap.get("pending")):
                # the news group holds articles that are not this story: score from the kept articles only
                inputs = _inputs_from_snapshot(snap, now)
                score = _score_from_snapshot(snap, now)
            else:
                score = s["story_score"]
                inputs = _inputs_from_live(s)
            n.last_seen = now
        else:
            SA.apply(snap)
            inputs = _inputs_from_snapshot(snap, now)
            score = _score_from_snapshot(snap, now)
        # a listed story keeps the topic it was listed on: its headline only moves to an article the AI read as the
        # same story (12 Dec 2026 — before, one shared word was enough and an outbreak letter took over a breach story)
        if anchor and not snap.get("follows"):
            if s and SA.on_topic(snap, s["title"], anchor):
                n.title, n.url, n.source = s["title"], s["url"], s["source"]
            elif not SA.on_topic(snap, n.title, anchor):
                best = next((a for a in snap.get("articles", []) if SA.on_topic(snap, a.get("title"), anchor)), None)
                best = best or {"title": anchor}
                print(f"⚓ Story {n.sid}: headline back to its own story — {best['title'][:70]}")
                n.title, n.url, n.source = best["title"], best.get("url") or n.url, best.get("source") or n.source
        elif s and not anchor and not snap.get("follows"):
            n.title, n.url, n.source = s["title"], s["url"], s["source"]
        # "Will they cave?": flag a headline that looks like the brand backing down
        b_ = snap.get("bet") or {}
        if b_.get("kind") == "cave" and not b_.get("caved") and b_.get("hint"):
            from engine.story_market import cave_hint
            if not cave_hint([b_["hint"]], b_.get("company"), topic=_anchor(snap, n) or n.title):
                print(f"🏳️ Dropped cave hint on {n.sid}: not about this story — {b_['hint'][:80]}")
                b_.pop("hint", None)      # an older, looser hint about another topic
                snap["bet"] = b_
        if b_.get("kind") == "cave" and not b_.get("caved") and not b_.get("hint"):
            from engine.story_market import cave_hint
            seen = set(b_.get("dismissed") or [])
            h = cave_hint([a.get("title") for a in snap.get("articles", []) if a.get("title") not in seen], b_.get("company"),
                          topic=_anchor(snap, n) or n.title)
            if h:
                b_["hint"] = h
                snap["bet"] = b_
                print(f"🏳️ Possible cave on {n.sid} ({b_.get('company')}): {h[:80]} — waiting for a moderator")
        # "Will this story tip?": seen beyond the news yet, and has it tipped?
        tipped_now = False
        if b_.get("kind") == "tip" and not b_.get("tipped"):
            from engine.tipping import beyond_news
            from engine.story_market import outlets_now as _on
            snap["bet"] = b_
            n.snapshot = json.dumps(snap)
            # re-judged every run until the story tips (1 Dec 2026: an old ✅ from unrelated posts is taken back)
            # (a story born on Bluesky keeps its ✅: people talking is how it started)
            b_["talk"] = bool((b_.get("talk") and snap.get("origin") == "bluesky") or
                              beyond_news(session, n.sid, b_.get("company") or lead, n.listed_at or now,
                                          title=_anchor(snap, n) or n.title))
            cur = _on(n)
            if b_.get("talk") and cur >= b_["target"]:
                b_.update({"tipped": True, "tipped_at": now, "tipped_outlets": cur, "tipped_by": "news",
                           "tipped_why": f"{cur} news outlets and people talking about it"})
                tipped_now = True
            else:
                from engine.tipping import social_tip
                why = social_tip(session, n, snap, b_, now)
                if why:
                    b_.update({"tipped": True, "tipped_at": now, "tipped_outlets": cur, "tipped_by": "people",
                               "tipped_why": why})
                    tipped_now = True
            snap["bet"] = b_
        # exactly what this score was computed from — the story page's breakdown uses it,
        # and it stays frozen once the story closes
        snap["score_inputs"] = {**inputs, "at": now}
        n.snapshot = json.dumps(snap)
        n.last_score = score
        n.peak_score = max(n.peak_score or 0, score)
        session.add(NarrativePoint(sid=n.sid, ts=now, score=score))
        _price_point(session, n, now)
        if tipped_now:
            n.status, n.final_score, n.closed_at = "CLOSED", score, now
            _settle(session, n.sid, final=score)
            print(f"🔥 Story TIPPED  {n.sid}  {b_.get('tipped_why')} — YES wins  {n.title[:60]}")
        elif now >= n.closes_at:
            n.status, n.final_score, n.closed_at = "CLOSED", score, now
            _settle(session, n.sid, final=score)
            print(f"🔒 Story closed  {n.sid}  final {score:.1f}  {n.title[:70]}")

    # 2) list new stories that crossed the threshold (highest first, within the daily cap)
    room = None
    if not rules.get("listing", True):
        room = 0
    elif rules["daily_cap"]:
        # delisted stories (removed by a moderator) don't use up the day's places
        today = _arena_filter(session.query(Narrative).filter(Narrative.listed_at >= now - 86400,
                                                              Narrative.status.notin_(["DELISTED", "SPOTTED", "CONFIRMED", "EXPIRED"])), arena).count()
        room = max(0, rules["daily_cap"] - today)
    def listing_score(s):
        if not rules.get("stakes"):
            return s["story_score"]
        from engine.everyday import stakes
        return s["story_score"] * stakes([m["title"] for m in s.get("members", [])] or [s["title"]])[1]

    # a near-empty board lowers the bar a little, so there is always something to play
    bar = rules["score"]
    if rules.get("score_low") and len([n for n in active if n.status == "LISTED"]) < rules.get("few_open", 3):
        bar = rules["score_low"]
    for s in sorted(stories, key=listing_score, reverse=True):
        if s["sid"] in known:
            continue
        eff = s.get("outlets_eff", s["outlets"])
        if rules.get("bet") == "tip":
            # the backbone model: list the moment a brand story starts spreading
            from engine.tipping import is_spreading
            from engine.social_first import is_list as _sf_is_list
            if not (_lead_brand(s.get("title")) or s.get("company")) or not is_spreading(s, now):
                continue
            # the same story under a new id (headlines regroup) is never listed twice
            br = _lead_brand(s.get("title")) or s.get("company")
            twin = False
            for o in _arena_filter(session.query(Narrative).filter(Narrative.listed_at >= now - 7 * 86400), arena).all():
                osnap = json.loads(o.snapshot or "{}")
                if (osnap.get("bet") or {}).get("viral"):
                    continue                      # a viral story never blocks a trouble story (it escalates instead)
                if _same_brand(osnap.get("lead_brand") or osnap.get("company"), br) and \
                        ((osnap.get("origin") == "bluesky" and not _sf_is_list(osnap) or
                          osnap.get("origin") == "bluesky" and "boycott" in (s.get("title") or "").lower())
                         or _same_topic(s.get("title"), _anchor(osnap, o) or o.title, br)):
                    # (a brand already listed from Bluesky: its news coverage is absorbed into that story)
                    twin = True
                    break
            if twin:
                continue
        # damage potential: price / safety / trust / boycott stories count ×1.25, nostalgia / novelty ×0.75
        elif listing_score(s) < bar or eff < rules["outlets"]:
            continue
        # fresh only: new coverage in the last hours, or the brand is spiking on Bluesky right now —
        # a story that is already fading makes a one-sided bet and a late warning
        if rules.get("fresh_h") and not rules.get("bet") == "tip":
            newest = max([m.get("ts") or 0 for m in s.get("members", [])] or [s.get("ts") or 0])
            if newest < now - rules["fresh_h"] * 3600 and not talk_level(session, s["sid"], s.get("company"))[2]:
                continue
        # nobody is asking the brand for anything → nothing to cave to, and usually fluff
        if rules.get("demand"):
            from engine.everyday import gate
            if not gate(s.get("title"), [m.get("title") for m in s.get("members", [])], s.get("company"))[0]:
                continue
        # nobody talking about it → not listed, however many news sites wrote it up
        if rules.get("min_talk") and not talked_about(session, s["sid"], s.get("company"), rules["min_talk"]):
            continue
        clean = None
        ai_co = None
        if rules.get("bet") == "tip":
            from engine import story_articles as SA
            from engine.tipping import SPREAD_MIN_OUTLETS
            # 12 Dec 2026: trouble for a US food or drink company at all? and which one — read by the AI, not a brand word
            # (the MTA's subway, a Ford crash, Instagram and analyst upgrades were listed on a word)
            fc = SA.food_trouble(session, s)
            if fc is None or not fc["ok"]:
                continue                          # not read yet (next run), or not food & drink trouble
            ai_co = fc["company"]
            s = {**s, "company": ai_co}
            # only the articles the AI reads as this story count toward its start (12 Dec 2026)
            clean = SA.for_listing(s, ai_co)
            if clean is None or clean["outlets"] < SPREAD_MIN_OUTLETS:
                continue                          # not read yet (AI busy: next run), or spreading only by unrelated articles
        if room is not None:
            if room <= 0:
                break
            room -= 1
        cave = rules.get("bet") == "cave" and bool(_lead_brand(s.get("title")) or s.get("company"))
        tip = rules.get("bet") == "tip"
        if tip:
            from engine.tipping import rule as _tip_rule, make_bet as _tip_bet
            rl = _tip_rule(session)
            closes = now + rl["days"] * 86400
        else:
            closes = now + (rules.get("cave_days", 7) * 86400 if cave else LIST_WINDOW_H * 3600)
        try:
            from engine.story_market import make_line, make_outlets_bet, make_cave_bet
            if tip:
                bet = _tip_bet({**s, "outlets": clean["outlets"], "all_outlets": clean["outlet_names"],
                                "company": ai_co or _lead_brand(s.get("title")) or s.get("company")}, closes, rl)
            elif cave:
                bet = make_cave_bet({**s, "company": _lead_brand(s.get("title")) or s.get("company")}, closes)
            elif rules.get("bet") in ("outlets", "cave"):
                bet = make_outlets_bet(s, closes, now)        # no company to cave → the outlets question
            else:
                bet = make_line(session, s, closes)
        except Exception as e:
            print(f"⚠️ line error {s['sid']}: {e}")
            bet = None
        snap0 = {**_snapshot(s), "score_inputs": {**_inputs_from_live(s), "at": now},
                 "listed_title": s["title"]}            # the topic this story was listed on — kept for its life
        if clean:
            snap0["judged"] = clean["judged"]
            snap0["judged_v"] = SA.JUDGE_V
            from engine import story_articles as SA
            SA.apply(snap0)
        if ai_co:
            snap0["lead_brand"] = snap0["company"] = ai_co
        if bet:
            snap0["bet"] = bet
        n = Narrative(sid=s["sid"], title=s["title"], url=s["url"], source=s["source"], arena=arena,
                      status="LISTED", first_seen=s.get("first_seen"), listed_at=now,
                      closes_at=closes, list_score=s["story_score"],
                      last_score=s["story_score"], peak_score=s["story_score"],
                      last_seen=now, snapshot=json.dumps(snap0))
        session.add(n)
        for ts, sc in history_from_readings(session, s["sid"], now - BACKFILL_H * 3600, arena):
            session.add(NarrativePoint(sid=s["sid"], ts=ts, score=sc))
        session.add(NarrativePoint(sid=s["sid"], ts=now, score=s["story_score"]))
        _price_point(session, n, now)
        known[s["sid"]] = n
        try:
            from engine.reality import log_listed
            log_listed(session, s["sid"], s["title"], (bet or {}).get("company") or s.get("company"))
        except Exception:
            pass
        print(f"📌 Story listed  {s['sid']}  score {s['story_score']:.1f}  "
              f"[{clean['outlets'] if clean else s['outlets']} outlets]  {s['title'][:70]}")

    if rules.get("bet") == "tip" and rules.get("listing", True):
        try:                                      # 24 Nov 2026: stories that start on Bluesky (engine/social_first)
            from engine.social_first import list_new
            list_new(session, now, room, arena)
        except Exception as e:
            print(f"⚠️ social-first listing error: {e}")
        try:                                      # 29 Nov 2026: old 🔥 listings the current rule would not make
            recheck_tip(session, now, arena)
        except Exception as e:
            session.rollback()
            print(f"⚠️ tip recheck error: {e}")
        try:                                      # 1 Dec 2026: listings made while reprints counted as outlets
            recheck_outlets(session, now, arena)
        except Exception as e:
            session.rollback()
            print(f"⚠️ outlet recheck error: {e}")
        try:                                      # 6 Dec 2026: "Will it go viral?" is retired — open ones are refunded once
            retire_viral(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ viral retire error: {e}")
        try:                                      # 6 Dec 2026: US only — a story read as being about another country
            retire_foreign(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ foreign story retire error: {e}")
        try:                                      # 12 Dec 2026: food & drink trouble only — read once by the AI
            from engine.story_articles import retire_not_food
            retire_not_food(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ not-food story retire error: {e}")
        try:                                      # 12 Dec 2026: the same event listed twice → one story
            from engine.story_articles import merge_duplicates
            merge_duplicates(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ duplicate listing merge error: {e}")
        try:                                      # 12 Dec 2026: bets whose start counted unrelated articles
            from engine.story_articles import retire_inflated
            retire_inflated(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ inflated bet retire error: {e}")

    if rules.get("bet") == "tip":
        try:                                      # phase 2: timelines + company responses (recorded only)
            from engine.measures import record_run
            listed_now = _arena_filter(session.query(Narrative).filter(Narrative.status == "LISTED"), arena).all()
            record_run(session, stories, listed_now, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ timeline error: {e}")
        try:                                      # 29 Nov 2026: what kind of story it is (Shiller, recorded only)
            from engine.storydna import label_run
            label_run(session, listed_now, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ story make-up error: {e}")

    session.commit()

    for s in stories:
        n = known.get(s["sid"])
        s["listed"] = bool(n and n.status == "LISTED")
        s["list_status"] = n.status if n else None
        s["closes_at"] = n.closes_at if n else None


def _anchor(snap, n):
    """The topic a listed story is about: its listing headline (stories listed from 21 Nov 2026 on),
    else the short title written when it was listed."""
    if snap.get("listed_title"):
        return snap["listed_title"]
    if snap.get("short_title"):
        return snap["short_title"]
    return None


def _same_topic(title, anchor, company):
    from engine.story_market import _topic_words
    return bool(_topic_words(title or "", company) & _topic_words(anchor or "", company))


def confirm_cave(sid, moderator_id, caved):
    """Moderator: caved=True → YES wins now (story closes and settles); caved=False → the
    flagged headline wasn't a cave (hint dismissed, the bet runs on)."""
    from db.database import SessionLocal
    from engine.story_comments import is_moderator
    if not is_moderator(moderator_id):
        raise PermissionError("Moderators only")
    session = SessionLocal()
    try:
        n = session.query(Narrative).filter(Narrative.sid == sid).first()
        if not n:
            raise LookupError("Story not found")
        snap = json.loads(n.snapshot or "{}")
        b = snap.get("bet") or {}
        if b.get("kind") != "cave":
            raise ValueError("This story has no 'Will they cave?' bet")
        if n.status != "LISTED":
            raise ValueError(f"Story is already {n.status.lower()}")
        now = time.time()
        if caved:
            b["caved"], b["caved_at"], b["confirmed_by"] = True, now, str(moderator_id)
            snap["bet"] = b
            n.snapshot = json.dumps(snap)
            n.status, n.final_score, n.closed_at = "CLOSED", n.last_score, now
            _settle(session, sid, final=n.last_score or 0)
            print(f"🏳️ Cave confirmed  {sid}  {b.get('company')} backed down — YES wins")
        else:
            if b.get("hint"):
                b["dismissed"] = (b.get("dismissed") or []) + [b.pop("hint")]   # this headline wasn't a cave
            snap["bet"] = b
            n.snapshot = json.dumps(snap)
        session.commit()
        return {"sid": sid, "caved": bool(caved)}
    finally:
        session.close()


TIP_GATE_V = 2      # bump when the 🔥 listing rule gets stricter: listings made under an older rule are re-checked once


def recheck_tip(session, now, arena=None):
    """🔥 'Will it tip?' listings made under an older, looser rule that the current rule would not make are delisted
    (bets refunded) — once per story. Skips stories that already tipped, Bluesky-origin and escalated stories
    (they are listed by their own rules)."""
    from engine.tipping import tip_gate
    q = session.query(Narrative).filter(Narrative.status == "LISTED")
    if arena:
        q = _arena_filter(q, arena)
    n_done = 0
    for n in q.all():
        snap = json.loads(n.snapshot or "{}")
        b = snap.get("bet") or {}
        if b.get("kind") != "tip" or b.get("viral") or b.get("tipped") or b.get("gate_v", 1) >= TIP_GATE_V:
            continue
        if snap.get("origin") in ("social", "bluesky", "escalated") or snap.get("follows") or b.get("escalated_from"):
            b["gate_v"] = TIP_GATE_V
            n.snapshot = json.dumps(snap)
            continue
        t = snap.get("listed_title") or n.title or ""
        ok, why = tip_gate(t, [], b.get("company") or snap.get("company"))
        if ok:
            b["gate_v"] = TIP_GATE_V
            n.snapshot = json.dumps(snap)
            continue
        n.status, n.closed_at = "DELISTED", now
        snap["delisted"] = {"at": now, "why": f"not trouble for the brand under the current rule ({why})"}
        n.snapshot = json.dumps(snap)
        _settle(session, n.sid, refund=True)
        n_done += 1
        print(f"🧹 Story delisted (stricter rule)  {n.sid}  {t[:70]}  — {why}")
    if n_done:
        session.flush()
    return n_done


OUTLETS_V = 2      # 1 Dec 2026: outlets counted independently (reprints / aggregator copies once)


def recheck_outlets(session, now, arena=None):
    """Stories listed while reprints still counted as outlets are recounted once from their stored articles:
    one that had fewer independent outlets at listing than its rule needs is delisted (bets refunded) — McDonald's
    'never order' (NY Post + its Yahoo copy) and Taco Bell 'wet tacos' (SheFinds + its NewsBreak copy). The
    others keep their bet, with start and target recounted the same way. Skips tipped stories and stories
    that started on Bluesky (people talking is how they were listed)."""
    from engine.network import independent_outlets
    from engine.tipping import target_for
    q = session.query(Narrative).filter(Narrative.status == "LISTED")
    if arena:
        q = _arena_filter(q, arena)
    n_done = 0
    for n in q.all():
        snap = json.loads(n.snapshot or "{}")
        b = snap.get("bet") or {}
        if b.get("kind") != "tip" or b.get("outlets_v", 1) >= OUTLETS_V:
            continue
        arts = snap.get("articles") or []
        snap["outlet_names"] = independent_outlets(arts)
        snap["outlets"] = len(snap["outlet_names"])
        if b.get("tipped") or snap.get("origin") in ("social", "bluesky", "escalated") or b.get("escalated_from"):
            b["outlets_v"] = OUTLETS_V
            n.snapshot = json.dumps(snap)
            continue
        at_listing = len(independent_outlets([a for a in arts if (a.get("ts") or 0) <= (n.listed_at or now)]))
        need = rules_for(n.arena)["outlets"]
        target = target_for(at_listing, b.get("rule") or {"outlets": need, "growth": 2})
        if at_listing < need:
            n.status, n.closed_at = "DELISTED", now
            snap["delisted"] = {"at": now, "why": f"only {at_listing} outlet(s) with their own story when listed — "
                                                  f"the others were reprints (outlets counted independently, 1 Dec 2026)"}
            n.snapshot = json.dumps(snap)
            _settle(session, n.sid, refund=True)
            n_done += 1
            print(f"🧹 Story delisted (reprints counted as outlets)  {n.sid}  {(n.title or '')[:70]}")
            continue
        b["start"], b["target"], b["outlets_v"] = at_listing, target, OUTLETS_V
        n.snapshot = json.dumps(snap)
    if n_done:
        session.flush()
    return n_done


def retire_viral(session, now):
    """6 Dec 2026: the separate "Will it go viral?" game is gone (every bet is now about trouble for a brand, asked
    through its narrative). Open viral listings close with all stakes returned. The stories themselves stay readable,
    and one that carries a belief lives on inside that narrative."""
    n_done = 0
    for n in session.query(Narrative).filter(Narrative.status == "LISTED").all():
        snap = json.loads(n.snapshot or "{}")
        if not (snap.get("bet") or {}).get("viral"):
            continue
        n.status, n.closed_at = "DELISTED", now
        snap["delisted"] = {"at": now, "why": "\"Will it go viral?\" was retired — every bet is now about trouble for a brand; stakes returned"}
        n.snapshot = json.dumps(snap)
        _settle(session, n.sid, refund=True)
        n_done += 1
    if n_done:
        session.flush()
        print(f"🧹 {n_done} \"Will it go viral?\" stor{'y' if n_done == 1 else 'ies'} closed, stakes returned")
    return n_done


def retire_foreign(session, now):
    """A listed story the narrative reader read as being about another country (engine/beliefs: us = 0) closes with all
    stakes returned — Quantara covers the US only."""
    from engine.beliefs import BeliefLink
    foreign = {sid for (sid,) in session.query(BeliefLink.sid).filter(BeliefLink.us == 0).all()}
    if not foreign:
        return 0
    n_done = 0
    for n in session.query(Narrative).filter(Narrative.status == "LISTED", Narrative.sid.in_(list(foreign))).all():
        snap = json.loads(n.snapshot or "{}")
        n.status, n.closed_at = "DELISTED", now
        snap["delisted"] = {"at": now, "why": "the story is about another country — Quantara covers the US only"}
        n.snapshot = json.dumps(snap)
        _settle(session, n.sid, refund=True)
        n_done += 1
    if n_done:
        session.flush()
        print(f"🧹 {n_done} stor{'y' if n_done == 1 else 'ies'} about another country closed, stakes returned")
    return n_done


def delist(sid, moderator_id, reason=None):
    """A moderator removes a listed story (wrong arena, politics, private person, roundup…).
    All positions are refunded. The story keeps its id, so it is never listed again."""
    from db.database import SessionLocal
    from engine.story_comments import is_moderator
    if not is_moderator(moderator_id):
        raise PermissionError("Moderators only")
    session = SessionLocal()
    try:
        n = session.query(Narrative).filter(Narrative.sid == sid).first()
        if not n:
            raise LookupError("Story not found")
        if n.status != "LISTED":
            raise ValueError(f"Story is already {n.status.lower()}")
        now = time.time()
        snap = json.loads(n.snapshot or "{}")
        snap["delisted"] = {"by": str(moderator_id), "reason": (reason or "")[:200], "at": now}
        n.snapshot = json.dumps(snap)
        n.status, n.closed_at = "DELISTED", now
        _settle(session, sid, refund=True)
        session.commit()
        print(f"🚫 Story delisted  {sid}  by moderator  {n.title[:70]}")
        return True
    finally:
        session.close()
