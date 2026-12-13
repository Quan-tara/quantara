"""
Test on stored history (22 Nov 2026)
====================================
Instead of waiting for new warnings to mature, replay what is already in the database:

  every stored story reading (arena_readings, one per 3 h per arena)  →  today's rules  →  brand warnings
  →  what really happened afterwards (Wikipedia attention, share move beyond the market, and the new
     outcome sensors where they have history)  →  compared with ordinary brand-weeks of the same period.

Three groups, from weakest to strongest signal — if the index measures something real, the hit rate
should rise from group to group ("dose → response"):
  baseline   a tracked brand in 5+ outlets in one reading, no rules at all (the bar to beat)
  counting   a story that passes today's index gate with score ≥ 15
  strong     a story that passes today's index gate with score ≥ 30 (would reach the listing bar)
One warning per brand per week per group, like the live forward log.

Honest limits: the rules were tuned on some of these same headlines (in-sample), the period is short,
and many brands have no share price. A first answer, not proof — the forward log stays the judge.
(engine/backtest.py is a different, older study: 16 famous past cases rebuilt from Google Trends.)
Runs in the background on request; cached 6 h.
"""

import json
import threading
import time

DAY = 86400
SAMPLE_S = 3 * 3600
WEEK_S = 7 * DAY
_cache = {"ts": 0.0, "data": None, "running": False, "error": None}


def _events(session):
    from db.models import ArenaReading
    from engine.everyday import brand_in, index_gate
    from engine.reality import brand_key
    last_ts, first, latest, n_used = {}, None, None, 0
    seen = {"baseline": {}, "counting": {}, "strong": {}}
    events = {"baseline": [], "counting": [], "strong": []}
    from engine.readings import sampled
    from engine.reality import _checked
    checked = _checked(session)              # 13 Dec 2026: the AI's meaning check, where it read the story
    for ts, arena, idx in sampled(session, None, 0.0, SAMPLE_S):
        last_ts[arena] = ts
        n_used += 1
        first = first or ts
        latest = ts
        try:
            stories = json.loads(idx or "[]")
        except Exception:
            continue
        outlets = {}
        for s in stories:
            t = s.get("title") or ""
            b = brand_key(s.get("company")) or brand_key(brand_in([t]))
            if not b:
                continue
            outlets[b] = outlets.get(b, 0) + (s.get("outlets") or 0)
            score = s.get("score") or 0
            if score >= 15 and checked.get(str(s.get("sid") or "")[:16]) is not False \
                    and index_gate(t, [], s.get("company"))[0]:
                for g, bar in (("counting", 15), ("strong", 30)):
                    if score >= bar and ts - seen[g].get(b, -1e18) >= WEEK_S:
                        seen[g][b] = ts
                        events[g].append({"brand": b, "ts": ts, "title": t[:160], "score": round(score, 1)})
        for b, o in outlets.items():
            if o >= 5 and ts - seen["baseline"].get(b, -1e18) >= WEEK_S:
                seen["baseline"][b] = ts
                events["baseline"].append({"brand": b, "ts": ts, "title": f"{o} outlets", "score": None})
    return events, first, latest, n_used


def _summ(rows):
    from engine.reality import wilson, mean_range
    checked = [r for r in rows if r.get("spike") is not None]
    spikes = sum(1 for r in checked if r["spike"])
    ab = [r["abnormal_30d"] for r in rows if r.get("abnormal_30d") is not None]
    sj = [r for r in rows if r.get("search_jump") is not None]
    ad = [r for r in rows if r.get("app_drop") is not None]
    rv = [r for r in rows if r.get("revenue_slowdown") is not None]
    rate = lambda xs, k: round(100 * sum(1 for x in xs if x[k]) / len(xs), 1) if xs else None
    return {"cases": len(rows), "checked": len(checked),
            "spike_rate": round(100 * spikes / len(checked), 1) if checked else None,
            "range": wilson(spikes, len(checked)),
            "abnormal_30d": round(sum(ab) / len(ab), 2) if ab else None, "n_abnormal": len(ab),
            "abnormal_range": mean_range(ab),
            "search_jump_rate": rate(sj, "search_jump"), "n_search": len(sj),
            "app_drop_rate": rate(ad, "app_drop"), "n_app": len(ad),
            "revenue_slowdown_rate": rate(rv, "revenue_slowdown"), "n_revenue": len(rv)}


def compute(session):
    from engine.reality import BRANDS, outcome
    events, first, latest, n_used = _events(session)
    cache, out_groups, sample = {}, {}, []
    for g, evs in events.items():
        rows = []
        for e in evs:
            o = outcome(session, e["brand"], e["ts"], cache) or {}
            rows.append(o)
            if g == "strong":
                sample.append({**e, "spike": o.get("spike"), "attention_x": o.get("attention_x"),
                               "abnormal_30d": o.get("abnormal_30d"), "search_x": o.get("search_x"),
                               "app_drop": o.get("app_drop")})
        out_groups[g] = _summ(rows)
    # controls: every tracked brand, one day per week over the same period, minus weeks with any warning
    controls = []
    if first and latest:
        warned = {(e["brand"], int(e["ts"] // WEEK_S)) for evs in events.values() for e in evs}
        t = first
        while t <= latest:
            for b in BRANDS:
                if (b, int(t // WEEK_S)) in warned:
                    continue
                o = outcome(session, b, t, cache)
                if o:
                    controls.append(o)
            t += WEEK_S
    out_groups["ordinary"] = _summ(controls)
    sample.sort(key=lambda x: -x["ts"])
    return {"computed_at": time.time(), "period": [first, latest], "readings_used": n_used,
            "groups": out_groups, "strong_cases": sample[:30],
            "note": "Today's rules replayed on stored readings. In-sample and short: a first answer, not proof."}


def get(session_factory):
    """Cached result; starts a background run when stale. {'status': 'computing'} while it runs."""
    fresh = _cache["data"] and time.time() - _cache["ts"] < 6 * 3600
    if not fresh and not _cache["running"]:
        _cache["running"] = True

        def work():
            s = session_factory()
            try:
                _cache["data"], _cache["ts"], _cache["error"] = compute(s), time.time(), None
                print("🔁 history test done")
            except Exception as e:
                _cache["error"] = str(e)[:300]
                print(f"⚠️ history test error: {e}")
            finally:
                s.close()
                _cache["running"] = False
        threading.Thread(target=work, daemon=True).start()
    if _cache["data"]:
        return {**_cache["data"], "status": "ready", "refreshing": _cache["running"]}
    if _cache["error"] and not _cache["running"]:
        return {"status": "error", "error": _cache["error"]}
    return {"status": "computing"}


# ───────────────────────────── 13 Dec 2026: does our score add anything to the plain outlet count? ─────────────────────────────
MIN_OUTLETS = 2           # a brand "in the news": named by stories in 2+ outlets in one reading
MIN_CASES = 40


def _brand_weeks(session):
    """One case per brand per week: the first reading of the week that has the brand in MIN_OUTLETS+ outlets, with
    its outlet count and the best score of a story about it that today's rules count (0 if none counts)."""
    from engine.everyday import brand_in, index_gate
    from engine.reality import brand_key, _checked
    from engine.readings import sampled
    checked = _checked(session)
    cases, seen = [], set()
    for ts, arena, idx in sampled(session, None, 0.0, SAMPLE_S):
        try:
            stories = json.loads(idx or "[]")
        except Exception:
            continue
        outlets, best = {}, {}
        for s in stories:
            t = s.get("title") or ""
            b = brand_key(s.get("company")) or brand_key(brand_in([t]))
            if not b:
                continue
            outlets[b] = outlets.get(b, 0) + (s.get("outlets") or 0)
            sc = s.get("score") or 0
            if sc > best.get(b, 0) and checked.get(str(s.get("sid") or "")[:16]) is not False \
                    and index_gate(t, [], s.get("company"))[0]:
                best[b] = sc
        wk = int(ts // WEEK_S)
        for b, o in outlets.items():
            if o >= MIN_OUTLETS and (b, wk) not in seen:
                seen.add((b, wk))
                cases.append({"brand": b, "ts": ts, "outlets": o, "score": round(best.get(b, 0.0), 1)})
    return cases


def score_vs_outlets(session, now=None):
    """Among brand-weeks with the SAME number of outlets, does a higher score go with what happened next?
    Three outcomes: an attention jump (Wikipedia ≥ 2×), brand searches up (≥ 1.5×), the share's move beyond the market
    over 30 days (damage = lower). And the reverse: does the outlet count still matter among cases with the same score?
    If the score adds nothing beyond outlets, the scoring layer is not earning its place yet."""
    from engine.reality import outcome, wilson
    from engine.predict_test import stratified, spearman
    cases = _brand_weeks(session)
    cache = {}
    for c in cases:
        c["o"] = outcome(session, c["brand"], c["ts"], cache) or {}
    base = {"what": "our story score vs the plain outlet count, brand-weeks compared like with like",
            "brand_weeks": len(cases), "in_news_from": MIN_OUTLETS}
    res, verdicts = {}, []
    for key, field, sign in (("attention_jump", "spike", 1), ("search_jump", "search_jump", 1),
                             ("share_damage_30d", "abnormal_30d", -1)):
        xs = [(c["score"], c["outlets"], c["o"].get(field)) for c in cases if c["o"].get(field) is not None]
        if len(xs) < MIN_CASES:
            res[key] = {"cases": len(xs), "verdict": f"collecting — {len(xs)} cases, {MIN_CASES} needed"}
            verdicts.append(f"{key.replace('_', ' ')}: collecting ({len(xs)}/{MIN_CASES})")
            continue
        sc, ou, y = zip(*xs)
        y = [sign * float(v) for v in y]            # higher = worse for the brand, for all three
        r_sc, p_sc, used_sc = stratified(sc, y, [ou])
        r_ou, p_ou, used_ou = stratified(ou, y, [sc])
        row = {"cases": len(xs), "score_raw": spearman(sc, y), "outlets_raw": spearman(ou, y),
               "score_beyond_outlets": r_sc, "p_score": p_sc, "outlets_beyond_score": r_ou, "p_outlets": p_ou}
        if field != "abnormal_30d":                 # yes/no outcomes: rates, among brands in 5+ outlets
            big = [(s, v) for s, o, v in xs if o >= 5]
            for name, grp in (("5plus_counts", [v for s, v in big if s >= 15]), ("5plus_not_counted", [v for s, v in big if s < 15])):
                k = sum(1 for v in grp if v)
                row[name] = {"rate": round(100 * k / len(grp), 1) if grp else None, "of": len(grp), "range": wilson(k, len(grp))}
        if r_sc >= 0.1 and p_sc < 0.05:
            v = f"score adds: {r_sc:+.2f} beyond outlets (p {p_sc})"
        elif r_ou >= 0.1 and p_ou < 0.05:
            v = f"outlets carry it, score adds {r_sc:+.2f} (p {p_sc})"
        else:
            v = f"neither shown: score {r_sc:+.2f} (p {p_sc}), outlets {r_ou:+.2f} (p {p_ou})"
        row["verdict"] = v
        res[key] = row
        verdicts.append(f"{key.replace('_', ' ')}: {v}")
    return base | res | {"verdict": " · ".join(verdicts),
                         "note": "Score 0 = no story about the brand counts today. In-sample (rules tuned on some of these "
                                 "headlines); 3 tests → read p against 0.017."}
