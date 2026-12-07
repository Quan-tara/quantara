"""
The AI helper: one Gemini call → parsed JSON (used across the engine).

6 Dec 2026: the 7 fixed themes that lived here (word rules, hourly theme strength, "emerging themes" by shared words) are
gone. Narratives are the beliefs read by meaning (engine/beliefs, engine/belief_space); the old theme tables stay in the
database untouched as history.
"""

import json
import os
import re

import requests

_ask_state = {"ok": 0, "last_error": None}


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
    for m in models:                     # (the list can grow below while we walk it)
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
