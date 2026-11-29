"""
What kind of story is it? — Shiller's narrative economics, measured (29 Nov 2026) — RECORDED ONLY
====================================================================================================
Shiller explains why some stories spread and others don't, but with examples after the fact. Here every listed
story gets the same questions asked while it runs, so after enough stories we can test which answers predicted
"it tipped" / "it went viral" (report()). Nothing here changes scores, the index, listing, bets or prices.

  family    the perennial story it belongs to. Shiller: the same narratives come back in new clothes
            ("boycotts, profiteers and evil business" is one of his nine). Recurrence = earlier stories of the
            same family, when the last one was and how it ended.
  elements  face (a person at the centre) · villain (a company blamed for a choice, not an accident) ·
            identity (a group that takes it personally) · moral (greed, lying, neglect, disrespect, unfairness)
  emotion   anger / disgust / fear in what people write, 0–1 (the affect heuristic)
  stage     complaint → moral story → identity story → call to action. Re-read every LABEL_EVERY_H while
            listed; moving up a stage is a mutation — the moment news becomes a narrative.
  epidemic  contagion (how fast talk grew while rising) and forgetting (hours until talk / new coverage fell
            to half its peak) — both halves of Shiller's epidemic model, from the 3-hourly timeline.

Read by the AI helper we already use (Gemini, free tier): up to MAX_PER_RUN stories in ONE call per listing run.
"""
import json
import time

from sqlalchemy import Column, Float, Integer, String, func

from db.database import Base

LABEL_EVERY_H = 12
MAX_PER_RUN = 3
PROMPT_V = 1

FAMILIES = {
    "prices": "Price gouging & greed",
    "shrinkflation": "Shrinkflation",
    "safety": "Contamination & safety",
    "boycott": "Boycotts & politics",
    "workers": "How workers are treated",
    "change": "A change people hate",
    "health": "Health & ingredients",
    "service": "How a customer was treated",
    "other": "Other",
}
MORALS = ("greed", "lying", "neglect", "disrespect", "unfairness", "none")
STAGES = ("complaint", "moral", "identity", "action")
STAGE_LABEL = {"complaint": "Complaint", "moral": "Moral story", "identity": "Identity story", "action": "Call to action"}


class StoryLabel(Base):
    """One reading of a story's narrative make-up (recorded only)."""
    __tablename__ = "story_labels"

    id       = Column(Integer, primary_key=True, autoincrement=True)
    sid      = Column(String(16), nullable=False, index=True)
    ts       = Column(Float, nullable=False, index=True)
    family   = Column(String(16), nullable=True, index=True)
    face     = Column(Integer, nullable=True)       # 1 / 0
    villain  = Column(Integer, nullable=True)
    identity = Column(String(60), nullable=True)    # the group, "" = none
    moral    = Column(String(12), nullable=True)
    anger    = Column(Float, nullable=True)
    disgust  = Column(Float, nullable=True)
    fear     = Column(Float, nullable=True)
    stage    = Column(String(12), nullable=True)
    posts    = Column(Integer, nullable=True)       # people's posts the reading was based on
    v        = Column(Integer, nullable=True)       # prompt version


_PROMPT = """You read US food & drink stories the way the economist Robert Shiller reads economic narratives.
For each story (a headline, other headlines about it, and posts by ordinary people) answer:
- family: one of prices (price gouging, greed), shrinkflation, safety (contamination, recall, illness), boycott (boycotts, politics),
  workers (how staff are treated), change (a recipe/menu/product change people hate), health (ingredients, additives), service (how a customer was treated), other
- face: true if a specific person (a customer, worker, creator, CEO) is at the centre, not only a company
- villain: true if a company is blamed for a choice (greed, lying, neglect), not just for an accident
- identity: the group whose identity is at stake (e.g. "parents", "Muslims", "conservatives", "Texans", "veterans"), or "" if none
- moral: greed, lying, neglect, disrespect, unfairness or none
- anger, disgust, fear: how strongly the people's posts express each (headlines if there are no posts), 0 to 1
- stage: the furthest the story has reached: complaint (people report a bad experience or fact), moral (framed as right vs wrong, someone to blame),
  identity (a group takes it personally: politics, religion, region, "people like us"), action (calls to boycott, protest, sue, cancel)
Answer JSON only: {{"stories": [{{"id": 1, "family": "", "face": false, "villain": false, "identity": "", "moral": "none", "anger": 0, "disgust": 0, "fear": 0, "stage": "complaint"}}]}}
Stories:
{blocks}"""


def _inputs(session, n):
    """(headline, other headlines, posts) for one listed story."""
    from db.models import SocialSignal
    snap = json.loads(n.snapshot or "{}")
    heads, seen = [], {(n.title or "").lower()}
    for a in sorted(snap.get("articles") or [], key=lambda a: -(a.get("ts") or 0)):
        t = (a.get("title") or "").strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            heads.append(t[:160])
        if len(heads) >= 5:
            break
    posts = []
    row = (session.query(SocialSignal.sample).filter(SocialSignal.sid == n.sid, SocialSignal.status == "OK",
                                                      SocialSignal.source != "youtube", SocialSignal.sample.isnot(None))
           .order_by(SocialSignal.ts.desc()).first())
    if row:
        try:
            posts = [p.get("text") for p in json.loads(row[0] or "[]") if p.get("text")]
        except Exception:
            posts = []
    tp = (((snap.get("bet") or {}).get("social") or {}).get("top_post") or {}).get("text")
    if tp and tp not in posts:
        posts.insert(0, tp)
    return n.title or "", heads, [p.replace("\n", " ")[:200] for p in posts[:6]]


def _clean(x):
    def f(v):
        try:
            return round(max(0.0, min(1.0, float(v))), 2)
        except Exception:
            return None
    fam = str(x.get("family") or "").lower().strip()
    stage = str(x.get("stage") or "").lower().strip()
    moral = str(x.get("moral") or "").lower().strip()
    ident = str(x.get("identity") or "").strip()
    if ident.lower() in ("none", "no", "n/a", "null"):
        ident = ""
    return {"family": fam if fam in FAMILIES else "other", "face": int(bool(x.get("face"))), "villain": int(bool(x.get("villain"))),
            "identity": ident[:60], "moral": moral if moral in MORALS else "none",
            "anger": f(x.get("anger")), "disgust": f(x.get("disgust")), "fear": f(x.get("fear")),
            "stage": stage if stage in STAGES else "complaint"}


def label_run(session, listed, now=None, ask=None):
    """Called once per listing run with the listed stories. Re-reads up to MAX_PER_RUN stories whose last reading is
    older than LABEL_EVERY_H (newest listings first), in one AI call. Returns how many were labelled."""
    now = now or time.time()
    if ask is None:
        from engine.narratives import ask_json as ask
    if not listed:
        return 0
    last = dict(session.query(StoryLabel.sid, func.max(StoryLabel.ts))
                .filter(StoryLabel.sid.in_([n.sid for n in listed])).group_by(StoryLabel.sid).all())
    due = [n for n in sorted(listed, key=lambda n: -(n.listed_at or 0))
           if now - (last.get(n.sid) or 0) >= LABEL_EVERY_H * 3600 - 300][:MAX_PER_RUN]
    if not due:
        return 0
    ins = [_inputs(session, n) for n in due]
    blocks = []
    for i, (h, heads, posts) in enumerate(ins):
        b = f"{i + 1}. Headline: {h[:200]}"
        if heads:
            b += "\n   Other headlines: " + " | ".join(heads)
        if posts:
            b += "\n   Posts: " + " | ".join(f'"{p}"' for p in posts)
        blocks.append(b)
    try:
        res = ask(_PROMPT.format(blocks="\n".join(blocks)), max_tokens=60 + 110 * len(due))
    except Exception:
        res = None
    got = {}
    for x in (res or {}).get("stories") or []:
        try:
            got[int(x.get("id"))] = x
        except Exception:
            continue
    done = 0
    for i, n in enumerate(due):
        x = got.get(i + 1)
        if not isinstance(x, dict):
            continue
        session.add(StoryLabel(sid=n.sid, ts=now, posts=len(ins[i][2]), v=PROMPT_V, **_clean(x)))
        done += 1
    if done:
        session.flush()
        print(f"🧬 story make-up: {done} stor{'y' if done == 1 else 'ies'} read")
    return done


# ─────────────────────────────── reading it back ───────────────────────────────
def _row(r):
    return {"ts": r.ts, "family": r.family, "family_label": FAMILIES.get(r.family, r.family), "face": bool(r.face),
            "villain": bool(r.villain), "identity": r.identity or "", "moral": r.moral, "anger": r.anger,
            "disgust": r.disgust, "fear": r.fear, "stage": r.stage, "stage_label": STAGE_LABEL.get(r.stage, r.stage),
            "stage_n": STAGES.index(r.stage) + 1 if r.stage in STAGES else 1, "posts": r.posts}


def recurrence(session, sid, family, since):
    """Earlier stories of the same family: how many in the last 180 days, and the last few with how they ended."""
    from db.models import Narrative
    rows = (session.query(StoryLabel.sid, func.min(StoryLabel.ts)).filter(StoryLabel.family == family, StoryLabel.sid != sid)
            .group_by(StoryLabel.sid).having(func.min(StoryLabel.ts) < since).all())
    rows = [r for r in rows if r[1] >= since - 180 * 86400]
    rows.sort(key=lambda r: -r[1])
    out = {"family": family, "family_label": FAMILIES.get(family, family), "earlier_180d": len(rows), "last": []}
    if not rows:
        return out
    ns = {n.sid: n for n in session.query(Narrative).filter(Narrative.sid.in_([r[0] for r in rows[:5]])).all()}
    for s, ts in rows[:5]:
        n = ns.get(s)
        if not n:
            continue
        b = (json.loads(n.snapshot or "{}").get("bet") or {})
        if n.status == "LISTED":
            res = "open"
        elif b.get("tipped"):
            res = "went viral" if b.get("viral") else "tipped"
        else:
            res = "fizzled" if b.get("viral") else "faded"
        out["last"].append({"sid": s, "title": n.title, "ts": ts, "result": res})
    out["days_since_last"] = round((since - rows[0][1]) / 86400, 1)
    return out


def epidemic(session, sid):
    """Contagion and forgetting from the story's 3-hourly timeline (talk = Bluesky posts in 24 h, news = new outlets in 12 h)."""
    from db.models import StoryTimeline
    pts = session.query(StoryTimeline.ts, StoryTimeline.posts, StoryTimeline.new_12h).filter(StoryTimeline.sid == sid) \
        .order_by(StoryTimeline.ts).all()

    def one(series):
        s = [(ts, v) for ts, v in series if v is not None]
        if len(s) < 2:
            return None
        pk_i = max(range(len(s)), key=lambda i: s[i][1])
        pk_ts, pk = s[pk_i]
        if not pk:
            return None
        t0, v0 = s[0]
        rise_h = (pk_ts - t0) / 3600
        growth = round(((pk + 1) / (v0 + 1)) ** (12 / rise_h), 1) if rise_h >= 3 else None
        half = next((ts for ts, v in s[pk_i + 1:] if v <= pk / 2), None)
        return {"peak": pk, "peak_ts": pk_ts, "rise_h": round(rise_h, 1), "growth_12h": growth,
                "half_life_h": round((half - pk_ts) / 3600, 1) if half else None, "now": s[-1][1], "readings": len(s)}
    return {"talk": one([(p[0], p[1]) for p in pts]), "news": one([(p[0], p[2]) for p in pts])}


def for_story(session, sid):
    rows = session.query(StoryLabel).filter(StoryLabel.sid == sid).order_by(StoryLabel.ts).all()
    if not rows:
        return {"labelled": False, "epidemic": epidemic(session, sid)}
    hist = [_row(r) for r in rows]
    cur = hist[-1]
    moves = [{"ts": b["ts"], "from": a["stage_label"], "to": b["stage_label"], "up": b["stage_n"] > a["stage_n"]}
             for a, b in zip(hist, hist[1:]) if b["stage"] != a["stage"]]
    return {"labelled": True, "now": cur, "readings": len(hist), "first_stage": hist[0]["stage_label"],
            "highest_stage": max(h["stage_n"] for h in hist), "mutations": moves,
            "recurrence": recurrence(session, sid, cur["family"], rows[0].ts), "epidemic": epidemic(session, sid)}


def _p2p(session, sid, before=None):
    """Diffusion (engine/network.cascade): did people pass it on person to person (vs broadcast / found it separately),
    in the last Bluesky check before it tipped?"""
    from db.models import StoryBridges
    from engine.network import cascade
    q = session.query(StoryBridges.graph).filter(StoryBridges.sid == sid, StoryBridges.status == "OK",
                                                 StoryBridges.graph.isnot(None))
    if before:
        q = q.filter(StoryBridges.ts <= before)
    row = q.order_by(StoryBridges.ts.desc()).first()
    try:
        c = cascade(json.loads(row[0])) if row else None
    except Exception:
        c = None
    return bool(c and c["kind"] == "person to person")


def report(session):
    """Which story features came before 'it tipped' / 'it went viral'? On finished stories that were read at least once."""
    from db.models import Narrative
    sids = [s for (s,) in session.query(StoryLabel.sid).distinct().all()]
    if not sids:
        return {"stories": 0, "note": "No finished story has been read yet."}
    feats = {}
    stories = []
    for n in session.query(Narrative).filter(Narrative.sid.in_(sids), Narrative.status != "LISTED").all():
        b = json.loads(n.snapshot or "{}").get("bet") or {}
        if b.get("kind") != "tip":
            continue
        rows = session.query(StoryLabel).filter(StoryLabel.sid == n.sid).order_by(StoryLabel.ts).all()
        hit = bool(b.get("tipped"))
        if hit and b.get("tipped_at"):                 # only what was known before it tipped
            rows = [r for r in rows if r.ts <= b["tipped_at"]] or rows[:1]
        h = [_row(r) for r in rows]
        top = max(x["stage_n"] for x in h)
        emo = max(max(x["anger"] or 0, x["disgust"] or 0, x["fear"] or 0) for x in h)
        f = {"face": any(x["face"] for x in h), "villain": any(x["villain"] for x in h),
             "identity": any(x["identity"] for x in h), "moral": any(x["moral"] not in (None, "none") for x in h),
             "stage ≥ identity": top >= 3, "call to action": top >= 4, "moved up a stage": top > h[0]["stage_n"],
             "strong emotion (≥ 0.6)": emo >= 0.6}
        f["person-to-person spread"] = _p2p(session, n.sid, b.get("tipped_at") if hit else None)
        kind = "viral" if b.get("viral") else "tip"
        stories.append({"sid": n.sid, "kind": kind, "hit": hit, "family": h[-1]["family"]})
        for k, v in list(f.items()) + [("family: " + FAMILIES.get(h[-1]["family"], "?"), True)]:
            d = feats.setdefault((kind, k), {"with": 0, "with_hit": 0, "without": 0, "without_hit": 0})
            d["with" if v else "without"] += 1
            d["with_hit" if v else "without_hit"] += int(hit)
    out = {"stories": len(stories), "tip": sum(1 for s in stories if s["kind"] == "tip"),
           "viral": sum(1 for s in stories if s["kind"] == "viral"), "features": []}
    for (kind, k), d in sorted(feats.items()):
        rate = lambda a, b: round(a / b, 2) if b else None
        out["features"].append({"bet": kind, "feature": k, "stories_with": d["with"], "hit_rate_with": rate(d["with_hit"], d["with"]),
                                "stories_without": d["without"], "hit_rate_without": rate(d["without_hit"], d["without"])})
    out["note"] = ("hit = tipped (or went viral). A feature predicts if hit_rate_with is clearly above hit_rate_without — "
                   "read it only once there are 20+ stories on each side.")
    return out
