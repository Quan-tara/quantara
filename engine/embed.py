"""
Text embeddings (6 Dec 2026) — the meaning of a sentence as numbers, so "the same belief in other words" can be found
by measuring, not by asking an AI each time (framework, layer A).

Gemini's embedding model (gemini-embedding-001, free tier, the same GEMINI_API_KEY), cut to DIM numbers and
normalised, cached per text in its own table so nothing is ever embedded twice. A failure returns None for that text:
callers wait for the next run, they never guess.
"""
import base64
import hashlib
import math
import os
import struct
import time

import requests
from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

GEMINI = "https://generativelanguage.googleapis.com/v1beta"
DIM = 256
BATCH = 100
DAILY_TEXTS = 3000

_state = {"day": None, "n": 0, "last_error": None}


class Embedding(Base):
    __tablename__ = "embeddings"

    id    = Column(Integer, primary_key=True, autoincrement=True)
    key   = Column(String(40), nullable=False, unique=True, index=True)   # sha1 of model + text
    model = Column(String(60), nullable=False)
    vec   = Column(Text, nullable=False)                                   # base64 float32 × DIM
    ts    = Column(Float, nullable=False)


def model():
    return os.getenv("EMBED_MODEL", "gemini-embedding-001").strip()


def _key(text):
    return hashlib.sha1(f"{model()}|{DIM}|{(text or '').strip().lower()}".encode()).hexdigest()


def _pack(v):
    return base64.b64encode(struct.pack(f"{len(v)}f", *v)).decode()


def _unpack(s):
    raw = base64.b64decode(s)
    return list(struct.unpack(f"{len(raw) // 4}f", raw))


def norm(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def cos(a, b):
    """Cosine similarity of two normalised vectors."""
    return sum(x * y for x, y in zip(a, b))


def mean(vs):
    if not vs:
        return None
    return norm([sum(c) / len(vs) for c in zip(*vs)])


def _budget():
    day = time.strftime("%Y-%m-%d", time.gmtime())
    if _state["day"] != day:
        _state.update(day=day, n=0)
    return DAILY_TEXTS - _state["n"]


def _call(texts):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("no GEMINI_API_KEY")
    m = model()
    r = requests.post(f"{GEMINI}/models/{m}:batchEmbedContents", headers={"x-goog-api-key": key}, timeout=30,
                      json={"requests": [{"model": f"models/{m}", "content": {"parts": [{"text": t[:2000]}]},
                                          "taskType": "CLUSTERING", "outputDimensionality": DIM} for t in texts]})
    if r.status_code != 200:
        raise RuntimeError(f"embed HTTP {r.status_code}: {r.text[:120]}")
    out = [norm(e.get("values") or []) for e in (r.json().get("embeddings") or [])]
    if len(out) != len(texts) or any(len(v) != DIM for v in out):
        raise RuntimeError("embed: unexpected answer")
    return out


def embed(session, texts, call=None):
    """{text: vector} for every text that has one (cached or fetched now); texts that failed are missing."""
    call = call or _call
    texts = [t for t in dict.fromkeys(t for t in texts if t and t.strip())]
    keys = {t: _key(t) for t in texts}
    have = {r.key: r.vec for r in session.query(Embedding).filter(Embedding.key.in_(list(keys.values()))).all()} if keys else {}
    out = {t: _unpack(have[k]) for t, k in keys.items() if k in have}
    todo = [t for t in texts if t not in out]
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        if _budget() < len(chunk):
            _state["last_error"] = "daily embedding budget used"
            break
        try:
            vs = call(chunk)
        except Exception as e:
            _state["last_error"] = str(e)[:160]
            break
        _state["n"] += len(chunk)
        for t, v in zip(chunk, vs):
            out[t] = v
            session.add(Embedding(key=keys[t], model=model(), vec=_pack(v), ts=time.time()))
        session.flush()
    return out


def status():
    return {"model": model(), "dim": DIM, "texts_today": _state["n"], "budget": DAILY_TEXTS, "last_error": _state["last_error"]}
