"""
Story tags read by the AI, not by word lists (6 Dec 2026).

Every story's tags fed the story score, its tier (WATCH / STRESS / CRISIS) and the Food Safety index — and all of them came
from word lists: "severity" counted words like "died", "nationwide", "boycott"; the kind of trouble and the category were
whichever list a headline happened to match. A story told in other words got the wrong tags or none.

Now each story (its main headline plus a few others) is read by the AI once and tagged:
  severity    0–1, how much harm and how big (anchored scale below, the same scale the old score used)
  negativity  0–1, how bad the news is for the company or the industry
  kinds       what kind of trouble, from the arena's own list (pathogens and allergens for food safety; price, change,
              service, backlash, policy, legal, labor… for food & drink)
  category    the arena's categories (product category for food safety, sector for food & drink)
  spread      whether it reaches beyond one company (several brands, a whole sector, many countries)
Tags are cached per headline, so a story is read once, not every run. The second model re-reads a sample every day
(engine/audit, "tags"). When the AI cannot be reached, that run uses the old word rules for the stories it could not
read, marks them (tags_by "words"), and reads them properly on the next run.
"""
import hashlib
import json
import math
import time

from sqlalchemy import Column, Float, String, Text

from db.database import Base

BATCH = 15
CALLS_PER_RUN = 4
AUDIT_N = 15

SEVERITY_SCALE = """severity (0 to 1):
  0    nothing harmful (a menu change, a price that did not change, an opinion piece)
  0.2  a complaint, a small backlash, one location, a minor policy change
  0.4  a recall without illnesses, a wide backlash or boycott call, a lawsuit, a price rise many people feel
  0.6  people sick or hospitalised, a big regulator action, a large class action, a nationwide boycott
  0.8  deaths, or a large multistate outbreak / Class I recall
  1.0  many deaths, or a crisis affecting millions"""


class StoryTags(Base):
    __tablename__ = "story_tags"

    key  = Column(String(40), primary_key=True)       # sha1 of arena + main headline
    tags = Column(Text, nullable=False)
    ts   = Column(Float, nullable=False)
    used = Column(String(8), nullable=True)           # "audit" once the second model re-read it


def vocab(arena):
    """(kinds, categories, one category only?) for an arena."""
    from engine import narrative_index as ni
    if arena == "food":
        kinds = ["salmonella", "listeria", "ecoli", "botulism", "norovirus", "hepa", "cyclospora", "campylobacter",
                 "cronobacter", "allergen", "foreign", "chemical", "other"]
        return kinds, list(ni.CATEGORIES), False
    from engine import arenas as A
    if arena == "brands":
        return list(A.BRAND_KINDS), list(getattr(A, "BRAND_CATEGORIES", {}) or ["other"]), False
    from engine.everyday import SECTORS
    return ["price", "change", "service", "backlash", "policy"] + list(A.BRAND_KINDS), list(SECTORS) + ["other"], True


def _key(arena, title):
    return hashlib.sha1(f"{arena}|{(title or '').strip().lower()}".encode()).hexdigest()


_PROMPT = """Tag each news story (its main headline, then other headlines about it) for a food & drink risk index.
{scale}
negativity (0 to 1): how bad the news is for the company or the industry.
kinds: what kind of trouble, any of: {kinds}  (empty if none)
{cat_line}
spread: true if it reaches beyond one company — several brands, a whole sector, many states or countries.

Stories:
{items}
Answer JSON only: {{"tags": {{"1": {{"severity": 0.0, "negativity": 0.0, "kinds": [], "{cat_key}": {cat_ex}, "spread": false}}}}}}"""


def _ask_tags(stories, arena, ask):
    kinds, cats, single = vocab(arena)
    lines = []
    for i, st in enumerate(stories):
        others = [t[:120] for t in (st.get("raw_titles") or []) if t != st["title"]][:3]
        lines.append(f"{i + 1}. {st['title'][:180]}" + "".join(f" | {t}" for t in others))
    items = "\n".join(lines)
    cat_line = (f"category: the one that fits best, from: {', '.join(cats)}" if single
                else f"categories: the product categories involved, any of: {', '.join(cats)} (empty if none)")
    res = ask(_PROMPT.format(scale=SEVERITY_SCALE, kinds=", ".join(kinds), cat_line=cat_line, items=items,
                             cat_key="category" if single else "categories", cat_ex='""' if single else "[]"),
              max_tokens=80 + 70 * len(stories))
    if not isinstance(res, dict) or not isinstance(res.get("tags"), dict):
        return None
    out = {}
    for k, v in res["tags"].items():
        try:
            i = int(k) - 1
        except (TypeError, ValueError):
            continue
        if not isinstance(v, dict) or not (0 <= i < len(stories)):
            continue
        out[i] = clean(v, arena)
    return out


def clean(v, arena):
    kinds, cats, single = vocab(arena)

    def f(x):
        try:
            return round(max(0.0, min(1.0, float(x))), 3)
        except (TypeError, ValueError):
            return 0.0
    ks = [k for k in (v.get("kinds") or []) if isinstance(k, str) and k in kinds]
    if single:
        c = v.get("category")
        cs = [c] if isinstance(c, str) and c in cats else ["other"]
    else:
        cs = [c for c in (v.get("categories") or []) if isinstance(c, str) and c in cats]
    return {"severity": f(v.get("severity")), "negativity": f(v.get("negativity")), "kinds": sorted(set(ks)),
            "categories": sorted(set(cs)), "spread": bool(v.get("spread"))}


def apply(s, t, by):
    """Put the tags on a story and recompute what depends on them (score, impact, tier — same formulas as before)."""
    s["severity"], s["negativity"] = t["severity"], t["negativity"]
    s["hazards"], s["categories"], s["spread"] = list(t["kinds"]), list(t["categories"]), t["spread"]
    s["tags_by"] = by
    n_out = s.get("outlets") or 0
    s["score"] = round(t["severity"] * 0.5 + t["negativity"] * 0.2 + min(1.0, math.log2(1 + n_out) / 4) * 0.6, 4)
    s["impact"] = max(1, min(5, round(1 + t["severity"] * 2 + math.log2(1 + n_out))))
    if t["severity"] >= 0.5 and n_out >= 3:
        s["tier"], s["tier_label"] = "t1", "CRISIS"
    elif n_out >= 5 or t["severity"] >= 0.5:
        s["tier"], s["tier_label"] = "t2", "STRESS"
    else:
        s["tier"], s["tier_label"] = "t3", "WATCH"


def tag_stories(stories, arena, session=None, ask=None, now=None):
    """Tags from the cache, the AI for new headlines; the old word tags (already on the story) only when the AI could
    not be reached, marked. → {"cached", "read", "words"}."""
    now = now or time.time()
    if not stories:
        return {"cached": 0, "read": 0, "words": 0}
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        keys = {id(s): _key(arena, s["title"]) for s in stories}
        have = {r.key: json.loads(r.tags) for r in session.query(StoryTags).filter(StoryTags.key.in_(list(keys.values()))).all()}
        todo = []
        cached = 0
        for s in stories:
            t = have.get(keys[id(s)])
            if t:
                apply(s, t, "ai")
                cached += 1
            else:
                todo.append(s)
        todo.sort(key=lambda s: -(s.get("outlets") or 0))            # the biggest stories are read first
        read = 0
        if todo:
            if ask is None:
                from engine.narratives import ask_json as ask
            for k in range(CALLS_PER_RUN):
                chunk = todo[k * BATCH:(k + 1) * BATCH]
                if not chunk:
                    break
                try:
                    got = _ask_tags(chunk, arena, ask)
                except Exception:
                    got = None
                if got is None:
                    break
                for i, s in enumerate(chunk):
                    if i in got:
                        apply(s, got[i], "ai")
                        session.merge(StoryTags(key=keys[id(s)], tags=json.dumps(got[i]), ts=now))
                        read += 1
            session.commit()
        words = 0
        for s in stories:
            if "tags_by" not in s:
                s["tags_by"] = "words"                  # read properly next run
                words += 1
        _st[arena] = {"ts": now, "cached": cached, "read": read, "words": words}
        if read or words:
            print(f"🏷️ [{arena}] tags: {read} stories read by AI, {cached} cached" + (f", {words} still on word tags" if words else ""))
        return _st[arena]
    finally:
        if own:
            session.close()


_st = {}


def check(session, now, ask):
    """Automatic check (engine/audit, daily): the second model tags a sample of stories again. Agreement: severity within
    0.25, the same main category, and kinds overlapping (or both empty)."""
    import random
    rows = session.query(StoryTags).filter(StoryTags.used.is_(None), StoryTags.ts >= now - 3 * 86400).all()
    random.shuffle(rows)
    rows = rows[:AUDIT_N]
    if not rows:
        return 0, 0, []
    # the headline is not stored with the tags; take it from the latest readings
    titles = _titles(session)
    picked = []
    for r in rows:
        hit = titles.get(r.key)
        if hit:
            picked.append((r, hit))
    if not picked:
        return 0, 0, []
    n = agree = 0
    bad = []
    by_arena = {}
    for r, (arena, title) in picked:
        by_arena.setdefault(arena, []).append((r, title))
    for arena, lst in by_arena.items():
        got = _ask_tags([{"title": t, "raw_titles": []} for _, t in lst], arena, ask)
        if got is None:
            continue
        for i, (r, title) in enumerate(lst):
            if i not in got:
                continue
            a, b = json.loads(r.tags), got[i]
            ok = (abs(a["severity"] - b["severity"]) <= 0.25 and (set(a["categories"][:1]) == set(b["categories"][:1]))
                  and (bool(set(a["kinds"]) & set(b["kinds"])) or (not a["kinds"] and not b["kinds"])))
            n += 1
            agree += ok
            r.used = "audit"
            if not ok:
                bad.append({"story": title[:120], "first": a, "second": b})
    session.commit()
    return n, agree, bad


def _titles(session):
    """{tag key: (arena, main headline)} from the latest stored readings."""
    import sqlalchemy as sa
    out = {}
    for arena in ("everyday", "brands"):
        try:
            row = session.execute(sa.text("SELECT story_index FROM arena_readings WHERE arena = :a ORDER BY ts DESC LIMIT 1"),
                                  {"a": arena}).fetchone()
            for x in json.loads(row[0]) if row else []:
                out[_key(arena, x.get("title"))] = (arena, x.get("title"))
        except Exception:
            pass
    try:
        from engine.narrative_index import _load_story_index
        for x in _load_story_index(session):
            out[_key("food", x.get("title"))] = ("food", x.get("title"))
    except Exception:
        pass
    return out


def status():
    return _st
