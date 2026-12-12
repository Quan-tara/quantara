"""
The AI helper: one Gemini call → parsed JSON (used across the engine).

6 Dec 2026: the 7 fixed themes that lived here (word rules, hourly theme strength, "emerging themes" by shared words) are
gone. Narratives are the beliefs read by meaning (engine/beliefs, engine/belief_space); the old theme tables stay in the
database untouched as history.
"""

import json
import os
import re
import time

import requests

_ask_state = {"ok": 0, "last_error": None, "day": None, "calls_today": 0, "busy_today": 0, "waited_s_today": 0.0}

# 12 Dec 2026: every AI call shares one pace. Many jobs ask in the same collector run; the free tier allows only so many
# calls a minute, and each "too many requests" used to fail the call at once — the story re-read made 7 of its 150 calls
# in a day and everything showed "AI not available". Now: calls are spaced, a busy answer is waited out (the delay Google
# gives, at most MAX_WAIT_S) and tried again, and a model out of its day's quota is set aside until the next day.
import threading
MIN_GAP_S = 4.5            # ≤ ~13 calls a minute in all
MAX_WAIT_S = 45
_pace = {"lock": threading.Lock(), "last": 0.0, "out_until": {}}


def _space():
    with _pace["lock"]:
        wait = _pace["last"] + MIN_GAP_S - time.time()
        if wait > 0:
            time.sleep(wait)
        _pace["last"] = time.time()


def _retry_after(r):
    """(seconds to wait, out for the day?) from a 429 answer."""
    txt = r.text or ""
    day = "PerDay" in txt or "per day" in txt.lower()
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', txt) or re.search(r"retry in (\d+(?:\.\d+)?)s", txt)
    return (float(m.group(1)) if m else 20.0), day


def _count():
    d = time.strftime("%Y-%m-%d", time.gmtime())
    if _ask_state["day"] != d:
        _ask_state.update(day=d, calls_today=0, busy_today=0, waited_s_today=0.0)
        _pace["out_until"].clear()
    _ask_state["calls_today"] += 1


def ai_status():
    now = time.time()
    return {"calls_today": _ask_state["calls_today"], "ok_since_restart": _ask_state["ok"],
            "busy_answers_today": _ask_state["busy_today"], "waited_s_today": round(_ask_state["waited_s_today"]),
            "models_out_for_today": [m for m, t in _pace["out_until"].items() if t > now],
            "last_error": _ask_state["last_error"]}


def ask_json(prompt, max_tokens=80):
    """One Gemini call → parsed JSON dict, or None (no key, no model found yet, quota, error).
    Uses the model the spot check / short-title job already found, so no extra discovery calls."""
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    try:
        from engine.spot_check import _model, GEMINI
    except Exception:
        return None
    models = [os.getenv("GEMINI_MODEL"), _model.get("name")]
    try:
        from engine.titles import _state
        models.append(_state.get("model"))
    except Exception:
        pass
    models = [m for m in dict.fromkeys(models) if m]
    if not models:                       # nobody has looked the model up since the restart: do it once here
        if "list" not in _model:
            try:
                from engine.titles import _gemini_models
                _model["list"] = _gemini_models(key)[:3]
            except Exception:
                _model["list"] = []
        models = list(_model.get("list") or [])
    tried_more = False
    _count()
    for m in models:                     # (the list can grow below while we walk it)
        if _pace["out_until"].get(m, 0) > time.time():
            continue                     # out of today's quota: the next model is asked
        r = None
        for attempt in range(2):
            _space()
            try:
                r = requests.post(f"{GEMINI}/models/{m}:generateContent", params={"key": key},
                                  # long answers (20 headlines) and long inputs (an earnings release) need longer than 8 s
                                  timeout=8 + max_tokens / 100 + len(prompt) / 1500,
                                  json={"contents": [{"parts": [{"text": prompt}]}],
                                        "generationConfig": {"temperature": 0, "maxOutputTokens": max_tokens,
                                                             "responseMimeType": "application/json"}})
            except Exception as e:
                _ask_state["last_error"] = f"{m}: {type(e).__name__}"
                return None
            if r.status_code != 429:
                break
            _ask_state["busy_today"] += 1
            wait, day = _retry_after(r)
            if day:
                _pace["out_until"][m] = time.time() + 6 * 3600
                break
            if attempt == 0 and wait <= MAX_WAIT_S:
                _ask_state["waited_s_today"] += wait
                time.sleep(wait)
        if r.status_code != 200:
            _ask_state["last_error"] = f"{m}: HTTP {r.status_code}"
            # 6 Dec 2026: gemini-flash-lite-latest answered 503 (busy) and there was no other model to ask.
            # When the model is busy or out of quota, the next Gemini models Google lists are asked too.
            if r.status_code in (429, 500, 502, 503, 504) and not tried_more and m == models[-1]:
                tried_more = True
                if "list" not in _model:
                    try:
                        from engine.titles import _gemini_models
                        _model["list"] = _gemini_models(key)[:3]
                    except Exception:
                        _model["list"] = []
                models.extend(x for x in (_model.get("list") or []) if x not in models)
            continue
        if not _model.get("name"):
            print(f"🤖 AI helper working (model {m}): tone, narrative tags, brand learning")
        _model["name"] = _model.get("name") or m
        cand, txt = {}, ""
        try:
            cand = (r.json().get("candidates") or [{}])[0]
            parts = (cand.get("content") or {}).get("parts") or [{}]
            txt = "".join(p.get("text", "") for p in parts)
        except Exception:
            pass
        out = parse_json(txt)
        if out is None:
            _ask_state["last_error"] = f"{m}: answer not JSON (finish: {cand.get('finishReason') or '?'}): {txt[:80]!r}"
            return None
        _ask_state["ok"] += 1
        return out
    return None


def parse_json(txt):
    """The model's answer → a dict, however it was wrapped: code fences, a bare list where the prompt asked for
    {"items": [...]} (wrapped as items), trailing commas, text around the JSON. None if there is no JSON in it."""
    t = (txt or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", t).strip()
    cands = [t]
    for a, b in (("{", "}"), ("[", "]")):
        i, j = t.find(a), t.rfind(b)
        if 0 <= i < j:
            cands.append(t[i:j + 1])
    for c in cands:
        for x in (c, re.sub(r",\s*([}\]])", r"\1", c)):
            try:
                v = json.loads(x)
            except Exception:
                continue
            if isinstance(v, dict):
                return v
            if isinstance(v, list):
                return {"items": v}
    return None
