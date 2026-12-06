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
    for m in models:
        try:
            r = requests.post(f"{GEMINI}/models/{m}:generateContent", params={"key": key},
                              timeout=8 + max_tokens / 100,          # long answers (20 headlines) need longer than 8 s
                              json={"contents": [{"parts": [{"text": prompt}]}],
                                    "generationConfig": {"temperature": 0, "maxOutputTokens": max_tokens,
                                                         "responseMimeType": "application/json"}})
        except Exception as e:
            _ask_state["last_error"] = f"{m}: {type(e).__name__}"
            return None
        if r.status_code != 200:
            _ask_state["last_error"] = f"{m}: HTTP {r.status_code}"
            continue
        if not _model.get("name"):
            print(f"🤖 AI helper working (model {m}): tone, narrative tags, brand learning")
        _model["name"] = _model.get("name") or m
        cand = {}
        try:
            cand = (r.json().get("candidates") or [{}])[0]
            parts = (cand.get("content") or {}).get("parts") or [{}]
            txt = "".join(p.get("text", "") for p in parts)
            mm = re.search(r"\{.*\}", txt, re.S)
            out = json.loads(mm.group(0)) if mm else None
        except Exception:
            out = None
        if out is None:
            _ask_state["last_error"] = f"{m}: answer not JSON (finish: {cand.get('finishReason') or '?'})"
            return None
        _ask_state["ok"] += 1
        return out
    return None
