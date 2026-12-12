"""
Every public Bluesky post, read by meaning (6 Dec 2026) — replaces every keyword search on Bluesky.

Why: a search only returns posts that contain the words we ask for. "My chip bag is half air now and still $6" carries the
shrinkflation belief without the word, so a search never sees it. Bluesky publishes every public post in real time
(Jetstream, free, no login); we read all of them.

  1. stream     a background thread reads every new post (Jetstream, posts only) and keeps the English ones.
  2. meaning    a small local model turns each post into numbers that stand for its meaning (model2vec, static
                embeddings: no GPU, thousands of posts a second on one weak CPU — fits the free server).
  3. classifier two yes/no readings on those numbers, trained by the AI, never by word lists (engine/stream_model):
                  food   — about a food, drink, grocery or restaurant company, product, price, worker or safety issue,
                           or a belief about the food industry
                  trouble — criticism, complaint, anger, ridicule or worry about one of those
                Posts the food reading keeps are stored (StreamPost) for STORE_DAYS.
  4. samples    a random sample of ALL English posts (kept or not), drawn per score band, is stored with its scores:
                half teaches the classifier (labelled by the AI), the other half lets the second model count what the
                classifier misses (engine/stream_model.recall_check). The two halves never mix.
  5. matching   engine/stream_match turns stored posts into narrative posts and story posts, by meaning.

The free server sleeps and restarts: the position in the stream (cursor) is saved every CURSOR_EVERY_S; after a restart
reading resumes from there (at most CATCHUP_H back). Every hour records how long the stream was connected and how many
posts it read, kept and sampled (StreamHour), so a gap is visible, never silent.
"""
import base64
import json
import os
import queue
import random
import threading
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

HOSTS = ["jetstream2.us-east.bsky.network", "jetstream1.us-east.bsky.network",
         "jetstream1.us-west.bsky.network", "jetstream2.us-west.bsky.network"]
MODEL = os.getenv("STREAM_MODEL", "minishlab/potion-base-8M")
BATCH = 200
FLUSH_S = 5
CURSOR_EVERY_S = 30
CATCHUP_H = 2
STORE_DAYS = 7
# stratified sample of English posts by food-score band: probability, and the most per band per hour.
# Each band's total is counted (StreamHour.bands), so its share of food posts can be scaled up to the whole stream.
SAMPLE_P = {"kept": 0.05, "near": 0.3, "low": 0.02, "far": 0.001, "none": 0.02}
SAMPLE_CAP = {"kept": 15, "near": 15, "low": 15, "far": 15, "none": 60}
SAMPLE_DAYS = 3
MIN_CHARS = 15
QUEUE_MAX = 20000          # posts waiting to be read by the model; above this the oldest are dropped (and counted)
# 12 Dec 2026: posts close in meaning to a watched story (listed stories and the strongest candidates) are kept too,
# food-sounding or not — "talked about beyond the news" was blind to anything the food reading turned down.
WATCH_EVERY_S = 300        # how often the list of watched stories is re-read
STORY_KEEP_CAP_H = 3000    # at most this many such posts an hour (a guard; the story gate reads them afterwards)


class StreamPost(Base):
    """A post the food reading kept."""
    __tablename__ = "stream_posts"

    uri      = Column(String(200), primary_key=True)
    did      = Column(String(80), nullable=False, index=True)
    ts       = Column(Float, nullable=False, index=True)
    text     = Column(Text, nullable=False)
    food     = Column(Float, nullable=False)
    trouble  = Column(Float, nullable=True)
    vec      = Column(Text, nullable=False)              # base64 float16, the post's meaning
    reply    = Column(Integer, nullable=True)            # 1 = a reply to another post
    handle   = Column(String(120), nullable=True)        # filled when its engagement is fetched
    likes    = Column(Integer, nullable=True)
    reposts  = Column(Integer, nullable=True)
    replies  = Column(Integer, nullable=True)
    eng_ts   = Column(Float, nullable=True)
    matched  = Column(Integer, nullable=True)            # 1 = narratives already looked at for it


class StreamSample(Base):
    """A random English post (kept or not) — the base for counting misses."""
    __tablename__ = "stream_samples"

    id       = Column(Integer, primary_key=True, autoincrement=True)
    ts       = Column(Float, nullable=False, index=True)
    uri      = Column(String(200), nullable=False)
    text     = Column(Text, nullable=False)
    food     = Column(Float, nullable=True)              # None = no classifier yet
    trouble  = Column(Float, nullable=True)
    vec      = Column(Text, nullable=False)
    band     = Column(String(6), nullable=True)          # kept | near | low | far | none (no classifier yet)
    used     = Column(String(8), nullable=True)          # set once the AI (label) or the second model (audit) read it


class StreamHour(Base):
    __tablename__ = "stream_hours"

    hour     = Column(Integer, primary_key=True)         # unix hour
    seconds  = Column(Float, nullable=False, default=0)  # connected
    posts    = Column(Integer, nullable=False, default=0)
    english  = Column(Integer, nullable=False, default=0)
    kept     = Column(Integer, nullable=False, default=0)
    dropped  = Column(Integer, nullable=False, default=0)  # lost because the model could not keep up
    bands    = Column(Text, nullable=True)                 # JSON: English posts per food-score band (for the recall check)


class StreamState(Base):
    __tablename__ = "stream_state"

    id       = Column(Integer, primary_key=True)
    cursor   = Column(Float, nullable=True)              # Jetstream time_us of the last post read
    ts       = Column(Float, nullable=True)
    host     = Column(String(80), nullable=True)
    error    = Column(String(240), nullable=True)
    restarts = Column(Integer, nullable=True)


# ───────────────────────────── the meaning model ─────────────────────────────
_ENC = {"model": None, "error": None}


def encoder():
    """The local meaning model (loaded once). Tests set _ENC["model"] to a stand-in with .encode(texts)."""
    if _ENC["model"] is None:
        try:
            from model2vec import StaticModel
            _ENC["model"] = StaticModel.from_pretrained(MODEL)
            _ENC["error"] = None
        except Exception as e:
            _ENC["error"] = str(e)[:200]
            raise
    return _ENC["model"]


def encode(texts):
    """→ numpy array (n × d), each row normalised."""
    import numpy as np
    v = np.asarray(encoder().encode(list(texts)), dtype=np.float32)
    n = np.linalg.norm(v, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return v / n


def pack(v):
    import numpy as np
    return base64.b64encode(np.asarray(v, dtype=np.float16).tobytes()).decode()


def unpack(s):
    import numpy as np
    return np.frombuffer(base64.b64decode(s), dtype=np.float16).astype(np.float32)


def band(score, thr):
    """The food-score band of a post, relative to the current threshold: kept, near, low, far."""
    if score is None or thr is None:
        return "none"
    if score >= thr:
        return "kept"
    if score >= thr / 2:
        return "near"
    if score >= thr / 8:
        return "low"
    return "far"


# ───────────────────────────── reading the stream ─────────────────────────────
_run = {"thread": None, "worker": None, "q": None, "stop": False, "connected_since": None, "last_msg": None,
        "seen": 0, "english": 0, "kept": 0, "for_stories": 0, "dropped": 0, "error": None, "host": None, "cursor": None}


def post_of(ev):
    """A Jetstream event → (uri, did, ts, text, reply) for a new English post, else None."""
    if ev.get("kind") != "commit":
        return None
    c = ev.get("commit") or {}
    if c.get("operation") != "create" or c.get("collection") != "app.bsky.feed.post":
        return None
    r = c.get("record") or {}
    langs = r.get("langs") or []
    text = (r.get("text") or "").strip()
    if "en" not in [str(x).lower()[:2] for x in langs] or len(text) < MIN_CHARS:
        return None
    did, rkey = ev.get("did"), c.get("rkey")
    if not did or not rkey:
        return None
    return (f"at://{did}/app.bsky.feed.post/{rkey}", did, (ev.get("time_us") or time.time() * 1e6) / 1e6, text[:500],
            1 if r.get("reply") else 0)


def _named(text_l, brand_l):
    import re
    return bool(brand_l) and re.search(r"(?<![\w])" + re.escape(brand_l) + r"(?![\w])", text_l) is not None


class Reader:
    """Scores batches of posts and writes them. Separate from the socket so tests can feed it directly."""

    def __init__(self, session_factory=None):
        if session_factory is None:
            from db.database import SessionLocal as session_factory
        self.sf = session_factory
        self.buf = []
        self.hour = {}
        self.sampled = {}
        self.watch = {"ts": 0.0, "M": None, "brands": [], "line": None, "slack": 0.0}
        self.story_kept = {}

    def watched(self, now):
        """(meaning matrix of the watched stories' headlines, their brands, the lowest line the story matcher can
        send to its gate) — re-read every WATCH_EVERY_S."""
        if now - self.watch["ts"] < WATCH_EVERY_S:
            return self.watch
        self.watch["ts"] = now
        s = self.sf()
        try:
            from engine.social import watched_stories
            from engine import stream_match as SX
            rows = [(t, c) for _, t, c, _ in watched_stories(s) if t]
            thr, _ = SX.threshold(s, "story", now)
            self.watch.update(M=encode([t for t, _ in rows]) if rows else None,
                              brands=[(c or "").lower().replace("’", "'") for _, c in rows],
                              line=thr - SX.EXPLORE_BELOW, slack=SX.BRAND_SLACK)
        except Exception as e:
            s.rollback()
            print(f"⚠️ stream watch list: {e}")
        finally:
            s.close()
        return self.watch

    def near_story(self, vecs, texts, now):
        """→ set of row numbers whose post is close enough to a watched story for the story matcher to look at it."""
        w = self.watched(now)
        if w["M"] is None or not len(w["M"]):
            return set()
        S = vecs @ w["M"].T
        out = set()
        for i, t in enumerate(texts):
            row = S[i]
            if float(row.max()) >= w["line"]:
                out.add(i)
                continue
            tl = None
            for j in (row >= w["line"] - w["slack"]).nonzero()[0]:
                tl = tl if tl is not None else t.lower().replace("’", "'")
                if _named(tl, w["brands"][j]):
                    out.add(i)
                    break
        return out

    def add(self, item):
        self.buf.append(item)
        if len(self.buf) >= BATCH:
            self.flush()

    def flush(self, now=None):
        if not self.buf:
            return 0
        from engine import stream_model as SM
        items, self.buf = self.buf, []
        now = now or time.time()
        vecs = encode([x[3] for x in items])
        model = SM.current()
        scores = model.score(vecs) if model else None
        thr = model.threshold if model else None
        kept = for_stories = 0
        try:
            near = self.near_story(vecs, [x[3] for x in items], now)
        except Exception as e:
            near = set()
            print(f"⚠️ stream story match: {e}")
        s = self.sf()
        try:
            uris = [x[0] for x in items]
            have = {u for (u,) in s.query(StreamPost.uri).filter(StreamPost.uri.in_(uris)).all()}
            for i, (uri, did, ts, text, reply) in enumerate(items):
                f, t = (float(scores["food"][i]), float(scores["trouble"][i])) if scores else (None, None)
                h = int(ts // 3600)
                hs = self.hour.setdefault(h, {"english": 0, "kept": 0, "bands": {}})
                hs["english"] += 1
                b = band(f, thr)
                hs["bands"][b] = hs["bands"].get(b, 0) + 1
                if f is not None and f >= thr and uri not in have:
                    s.add(StreamPost(uri=uri, did=did, ts=ts, text=text, food=round(f, 4), trouble=round(t, 4),
                                     vec=pack(vecs[i]), reply=reply))
                    have.add(uri)
                    kept += 1
                    hs["kept"] += 1
                elif i in near and uri not in have and self.story_kept.get(h, 0) < STORY_KEEP_CAP_H:
                    # kept for the story matcher only: matched=1, so the narrative matcher (food beliefs) skips it
                    s.add(StreamPost(uri=uri, did=did, ts=ts, text=text, food=round(f, 4) if f is not None else 0.0,
                                     trouble=None if t is None else round(t, 4), vec=pack(vecs[i]), reply=reply, matched=1))
                    have.add(uri)
                    self.story_kept[h] = self.story_kept.get(h, 0) + 1
                    for_stories += 1
                if self.sampled.get((h, b), 0) < SAMPLE_CAP[b] and random.random() < SAMPLE_P[b]:
                    self.sampled[(h, b)] = self.sampled.get((h, b), 0) + 1
                    s.add(StreamSample(ts=ts, uri=uri, text=text, food=None if f is None else round(f, 4),
                                       trouble=None if t is None else round(t, 4), vec=pack(vecs[i]), band=b))
            self._hours(s)
            s.commit()
        except Exception as e:
            s.rollback()
            _run["error"] = f"write: {e}"[:200]
            print(f"⚠️ stream write: {e}")
        finally:
            s.close()
        _run["kept"] += kept
        _run["for_stories"] += for_stories
        for h in [k for k in self.story_kept if k < int(now // 3600) - 2]:
            del self.story_kept[h]
        return kept

    def _hours(self, s):
        for h, hs in self.hour.items():
            row = s.get(StreamHour, h)
            if row is None:
                row = StreamHour(hour=h, seconds=0, posts=0, english=0, kept=0, dropped=0, bands="{}")
                s.add(row)
            row.english = (row.english or 0) + hs["english"]
            row.kept = (row.kept or 0) + hs["kept"]
            b = json.loads(row.bands or "{}")
            for k, v in hs["bands"].items():
                b[k] = b.get(k, 0) + v
            row.bands = json.dumps(b)
        self.hour = {}


def _save_cursor(cursor, host, error=None, seconds=0.0, posts=0, dropped=0):
    from db.database import SessionLocal
    s = SessionLocal()
    try:
        st = s.get(StreamState, 1)
        if st is None:
            st = StreamState(id=1, restarts=0)
            s.add(st)
        if cursor:
            st.cursor = cursor
        st.ts, st.host, st.error = time.time(), host, error
        h = int(time.time() // 3600)
        row = s.get(StreamHour, h)
        if row is None:
            row = StreamHour(hour=h, seconds=0, posts=0, english=0, kept=0, dropped=0, bands="{}")
            s.add(row)
        row.seconds = (row.seconds or 0) + seconds
        row.posts = (row.posts or 0) + posts
        row.dropped = (row.dropped or 0) + dropped
        s.commit()
    except Exception as e:
        s.rollback()
        print(f"⚠️ stream cursor: {e}")
    finally:
        s.close()


def _start_cursor():
    from db.database import SessionLocal
    s = SessionLocal()
    try:
        st = s.get(StreamState, 1)
        oldest = (time.time() - CATCHUP_H * 3600) * 1e6
        return max(st.cursor, oldest) if st and st.cursor else None
    finally:
        s.close()


def _worker():
    r = Reader()
    last = time.time()
    while not _run["stop"]:
        try:
            item = _run["q"].get(timeout=1)
            r.add(item)
        except queue.Empty:
            pass
        if time.time() - last >= FLUSH_S:
            try:
                r.flush()
            except Exception as e:
                _run["error"] = f"model: {e}"[:200]
                print(f"⚠️ stream model: {e}")
                time.sleep(30)
            last = time.time()


def _socket():
    import websocket
    tries = 0
    while not _run["stop"]:
        host = HOSTS[tries % len(HOSTS)]
        cur = _run["cursor"] or _start_cursor()
        url = f"wss://{host}/subscribe?wantedCollections=app.bsky.feed.post" + (f"&cursor={int(cur)}" if cur else "")
        _run["host"] = host
        t0, counted = time.time(), {"posts": 0, "dropped": 0, "t": time.time()}

        def on_message(ws, msg):
            _run["last_msg"] = time.time()
            try:
                ev = json.loads(msg)
            except Exception:
                return
            _run["seen"] += 1
            counted["posts"] += 1
            if ev.get("time_us"):
                _run["cursor"] = ev["time_us"]
            p = post_of(ev)
            if p:
                _run["english"] += 1
                try:
                    _run["q"].put_nowait(p)
                except queue.Full:
                    _run["dropped"] += 1
                    counted["dropped"] += 1
            if time.time() - counted["t"] >= CURSOR_EVERY_S:
                _save_cursor(_run["cursor"], host, None, time.time() - counted["t"], counted["posts"], counted["dropped"])
                counted.update(posts=0, dropped=0, t=time.time())

        try:
            _run["connected_since"] = time.time()
            ws = websocket.WebSocketApp(url, on_message=on_message)
            ws.run_forever(ping_interval=30, ping_timeout=10)
            _run["error"] = "disconnected"
        except Exception as e:
            _run["error"] = str(e)[:200]
        _run["connected_since"] = None
        _save_cursor(_run["cursor"], host, _run["error"], time.time() - counted["t"], counted["posts"], counted["dropped"])
        tries += 1
        time.sleep(min(60, 5 * (1 + tries % 6)))
        if time.time() - t0 > 600:
            tries = 0


def start():
    """Called once at startup. STREAM_OFF=1 switches it off (e.g. on a second instance)."""
    if os.getenv("STREAM_OFF", "").strip() in ("1", "true", "yes") or _run["thread"]:
        return False
    try:
        import websocket  # noqa: F401
    except ImportError:
        _run["error"] = "websocket-client not installed"
        return False
    _run["q"] = queue.Queue(maxsize=QUEUE_MAX)
    _run["worker"] = threading.Thread(target=_worker, name="stream-model", daemon=True)
    _run["thread"] = threading.Thread(target=_socket, name="stream-socket", daemon=True)
    _run["worker"].start()
    _run["thread"].start()
    print("🌊 Bluesky stream reader started")
    return True


def prune(session, now=None):
    """Old unmatched posts and old samples go (matched ones live on in the narrative and story tables)."""
    now = now or time.time()
    n = session.query(StreamPost).filter(StreamPost.ts < now - STORE_DAYS * 86400).delete()
    m = session.query(StreamSample).filter(StreamSample.ts < now - SAMPLE_DAYS * 86400, StreamSample.used.is_(None)).delete()
    session.query(StreamHour).filter(StreamHour.hour < int((now - 30 * 86400) // 3600)).delete()
    session.commit()
    return n, m


def status(session, now=None):
    now = now or time.time()
    h0 = int((now - 24 * 3600) // 3600)
    rows = session.query(StreamHour).filter(StreamHour.hour >= h0).all()
    st = session.get(StreamState, 1)
    from engine import stream_model as SM
    m = SM.current()
    return {"running_here": bool(_run["thread"] and _run["thread"].is_alive()),
            "connected": bool(_run["connected_since"]), "host": _run["host"], "error": _run["error"] or (st.error if st else None),
            "last_saved": st.ts if st else None, "queue": _run["q"].qsize() if _run["q"] else None,
            "last_24h": {"hours_with_data": len(rows), "connected_minutes": round(sum(r.seconds or 0 for r in rows) / 60),
                         "posts": sum(r.posts or 0 for r in rows), "english": sum(r.english or 0 for r in rows),
                         "kept": sum(r.kept or 0 for r in rows), "dropped": sum(r.dropped or 0 for r in rows)},
            "kept_for_stories_since_start": _run["for_stories"],
            "model": MODEL, "model_error": _ENC["error"],
            "never_matched_2d": session.query(StreamPost).filter(StreamPost.matched.is_(None),
                                                                  StreamPost.ts < now - 2 * 86400).count(),
            "classifier": m.info() if m else "not trained yet — keeping a random sample until the AI has labelled enough posts",
            "classifier_last": SM.last_attempt("post")}
