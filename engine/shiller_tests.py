"""
Shiller's propositions 4, 5 and 6, tested on the history we have (13 Dec 2026). Recorded only: nothing here moves a
score, a bet or the index. Run with the daily prediction test (engine/predict_test) and shown in /api/predict-test.

  #4 impact changes through time
        The ~130 past trouble episodes since 2023 that the AI read for their belief (engine/impact) each have a 20-day
        abnormal share return. Question: once you know what KIND of belief it was (its family: prices, safety, boycott…),
        does the YEAR still change the damage? Measured as how much of the spread between cases the year explains beyond
        the family, against shuffling the years among cases of the same family.
  #5 truth is not enough
        Company responses and corrections found among a narrative's stories (engine/impact.ResponseEvent). Question: in
        the 7 days after, does the narrative keep going? Compared with the same narrative's own 7-day windows without a
        response that started at the same size — "survived" = at least half as many stories as in the 7 days before.
  #6 contagion builds on repetition
        a) live narratives: with the same number of stories in the last 7 days, does a narrative heard on MORE separate
           days (repeated, not one burst) get more stories in the next 3 days?
        b) past episodes: with the same final number of outlets, does a story that kept getting NEW outlets day after
           day (repeated coverage) hurt the share more than one that came in a single burst?
"""
import json
import math
import statistics
import time

DAY = 86400
MIN_EPISODES = 40
MIN_RESPONSES = 15


def _p_perm(stat, shuffled):
    return round((sum(1 for s in shuffled if s >= stat) + 1) / (len(shuffled) + 1), 4)


# ───────────────────────────── #4 ─────────────────────────────
def _year_share(rows):
    """Share of the spread (sum of squares) left after the family that the year explains."""
    fam = {}
    for f, y, v in rows:
        fam.setdefault(f, []).append(v)
    fmean = {f: sum(v) / len(v) for f, v in fam.items()}
    res = [(f, y, v - fmean[f]) for f, y, v in rows]
    tot = sum(r * r for _, _, r in res)
    if tot <= 0:
        return 0.0, {}
    cell = {}
    for f, y, r in res:
        cell.setdefault((f, y), []).append(r)
    expl = sum(len(v) * (sum(v) / len(v)) ** 2 for v in cell.values())
    return expl / tot, cell


def test_impact_over_time(session, now, perms=500, seed=7):
    import random
    from engine.impact import _hist_rows
    rows = [(r[1] or "other", r[3][:4], float(r[2])) for r in _hist_rows(session)]
    out = {"what": "past episodes: does the year change the 20-day share damage beyond the kind of belief (family)?",
           "cases": len(rows)}
    if len(rows) < MIN_EPISODES:
        return out | {"verdict": f"collecting — {len(rows)} past episodes read, {MIN_EPISODES} needed"}
    share, _ = _year_share(rows)
    rng = random.Random(seed)
    by_f = {}
    for i, (f, y, v) in enumerate(rows):
        by_f.setdefault(f, []).append(i)
    shuffled = []
    for _ in range(perms):
        ys = [y for _, y, _ in rows]
        for idx in by_f.values():
            vals = [ys[i] for i in idx]
            rng.shuffle(vals)
            for i, y in zip(idx, vals):
                ys[i] = y
        shuffled.append(_year_share([(f, ys[i], v) for i, (f, _, v) in enumerate(rows)])[0])
    p = _p_perm(share, shuffled)
    base = statistics.mean(shuffled)
    years = {}
    for f, y, v in rows:
        years.setdefault(y, []).append(v)
    fam_year = {}
    for f, y, v in rows:
        fam_year.setdefault(f, {}).setdefault(y, []).append(v)
    out |= {"year_explains": round(share, 3), "by_chance_about": round(base, 3), "p": p,
            "by_year": {y: {"cases": len(v), "mean_ab20": round(sum(v) / len(v), 2)} for y, v in sorted(years.items())},
            "by_family_and_year": {f: {y: {"cases": len(v), "mean_ab20": round(sum(v) / len(v), 2)}
                                       for y, v in sorted(d.items())} for f, d in sorted(fam_year.items())}}
    if p < 0.05:
        v = (f"yes — the year explains {share:.0%} of the spread beyond the kind of belief (chance alone: about "
             f"{base:.0%}, p {p}): the same narrative cost brands differently in different years, so damage must be "
             "re-estimated per period")
    else:
        v = (f"not shown — the year explains {share:.0%} beyond the kind of belief, about what chance gives "
             f"({base:.0%}, p {p}); with {len(rows)} cases a change over time cannot be seen yet")
    return out | {"verdict": v}


# ───────────────────────────── #5 ─────────────────────────────
def _per_belief_ts(session, since):
    from engine import beliefs as B
    by = {}
    for bid, ts in (session.query(B.BeliefLink.belief_id, B.BeliefLink.ts)
                    .filter(B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= since).all()):
        r = B._resolve(session, bid)
        if r is not None:
            by.setdefault(r.id, []).append(ts)
    return by


def test_truth_not_enough(session, now):
    from engine import beliefs as B
    from engine.impact import ResponseEvent
    evs = [e for e in session.query(ResponseEvent).filter(ResponseEvent.kind.in_(("company", "correction")),
                                                          ResponseEvent.belief_id.isnot(None)).all()
           if e.ts + 7 * DAY <= now]
    by = _per_belief_ts(session, now - 120 * DAY)
    out = {"what": "after a company response or a correction: does the narrative keep going in the next 7 days, "
                   "compared with its own windows of the same size without one?", "responses": len(evs)}

    def window(tss, t):
        before = sum(1 for x in tss if t - 7 * DAY <= x < t)
        after = sum(1 for x in tss if t < x <= t + 7 * DAY)
        return before, after

    resp, kinds = [], {}
    for e in evs:
        r = B._resolve(session, e.belief_id)
        tss = by.get(r.id if r else None) or []
        b, a = window(tss, e.ts)
        if b == 0:
            continue
        ok = a >= 0.5 * b
        resp.append((b, ok))
        k = e.kind if e.kind == "correction" else f"company: {e.strategy or '?'}"
        kinds.setdefault(k, [0, 0])
        kinds[k][0] += 1
        kinds[k][1] += 1 if ok else 0
    # the same narratives' own windows without a response, matched on size
    resp_days = {(B._resolve(session, e.belief_id).id if B._resolve(session, e.belief_id) else None, int(e.ts // DAY))
                 for e in evs}
    base = {}
    for bid, tss in by.items():
        d = math.floor(min(tss) / DAY) * DAY + 7 * DAY
        while d + 7 * DAY <= now:
            if all((bid, int(d // DAY) + k) not in resp_days for k in range(-7, 8)):
                b, a = window(tss, d)
                if b:
                    base.setdefault(min(b, 10), []).append(a >= 0.5 * b)
            d += 3 * DAY
    exp = [statistics.mean(base[min(b, 10)]) for b, _ in resp if base.get(min(b, 10))]
    out |= {"by_kind": {k: {"cases": n, "kept_going": s} for k, (n, s) in sorted(kinds.items())},
            "kept_going_after_response": round(sum(ok for _, ok in resp) / len(resp), 3) if resp else None,
            "kept_going_without_response_same_size": round(statistics.mean(exp), 3) if exp else None,
            "cases_compared": len(exp)}
    if len(resp) < MIN_RESPONSES:
        return out | {"verdict": f"collecting — {len(resp)} responses with 7 days behind them, {MIN_RESPONSES} needed"}
    a, b = out["kept_going_after_response"], out["kept_going_without_response_same_size"]
    if b is None:
        return out | {"verdict": "no comparison yet: too few windows without a response"}
    if a >= b - 0.1:
        v = (f"supported — after a response or correction {a:.0%} of narratives kept going, about as many as "
             f"without one ({b:.0%}): the answer does not stop the narrative")
    else:
        v = f"not supported — after a response {a:.0%} kept going against {b:.0%} without one: responses do slow it"
    return out | {"verdict": v}


# ───────────────────────────── #6 ─────────────────────────────
def test_repetition(session, now):
    from engine.predict_test import stratified, MAX_DAYS, MIN_N
    from engine.news_history import HistEpisode
    out = {"what": "is a narrative or story heard again and again (on many separate days) stronger than one burst of "
                   "the same size?"}
    # a) live narratives
    by = _per_belief_ts(session, now - (MAX_DAYS + 7) * DAY)
    t0 = now - MAX_DAYS * DAY
    samples = []
    for bid, tss in by.items():
        d = math.floor(max(min(tss) + 7 * DAY, t0) / DAY) * DAY
        while d + 3 * DAY <= now:
            per = [0] * 7
            for t in tss:
                k = int((d - t) // DAY)
                if 0 <= k < 7 and t < d:
                    per[6 - k] += 1
            tot = sum(per)
            if tot >= 2:
                samples.append((sum(1 for v in per if v), tot, sum(per[-3:]),
                                sum(1 for t in tss if d <= t < d + 3 * DAY)))
            d += 3 * DAY
    a = {"what": "live narratives with ≥2 stories in the last 7 days: separate days heard vs its stories in the next 3 "
                 "days, among narratives with the same count", "cases": len(samples)}
    if len(samples) >= MIN_N:
        days, tot, l3, nxt = zip(*samples)
        r, p, _ = stratified(days, nxt, [tot, l3])
        a |= {"repetition_beyond_size": r, "p": p,
              "verdict": (f"supported: heard on more separate days → more stories coming (extra {r:+.2f}, p {p})"
                          if r >= 0.1 and p < 0.05 else
                          f"not shown: repetition adds {r:+.2f} beyond the count (p {p})")}
    else:
        a["verdict"] = f"collecting — {len(samples)} cases, {MIN_N} needed"
    # b) past episodes: new outlets day after day vs one burst, same final size → share damage
    rows = []
    for e in session.query(HistEpisode).filter(HistEpisode.status == "OK", HistEpisode.ab20.isnot(None),
                                               HistEpisode.by_day.isnot(None)).all():
        try:
            bd = [int(x) for x in json.loads(e.by_day)]
        except Exception:
            continue
        if len(bd) < 2 or bd[-1] < 2:
            continue
        grew_days = sum(1 for i in range(1, len(bd)) if bd[i] > bd[i - 1])
        rows.append((grew_days, bd[-1], -float(e.ab20)))
    b = {"what": "past episodes: days on which NEW outlets joined (repeated coverage) vs the 20-day share fall, among "
                 "episodes with the same final number of outlets", "cases": len(rows)}
    if len(rows) >= MIN_N:
        g, size, loss = zip(*rows)
        r, p, _ = stratified(g, loss, [size])
        b |= {"repetition_beyond_size": r, "p": p,
              "verdict": (f"supported: coverage that keeps coming back hurts the share more than one burst of the same "
                          f"size (extra {r:+.2f}, p {p})" if r >= 0.1 and p < 0.05 else
                          f"not shown: repeated coverage adds {r:+.2f} to the share fall beyond size (p {p})")}
    else:
        b["verdict"] = f"collecting — {len(rows)} episodes, {MIN_N} needed"
    return out | {"narratives": a, "past_episodes": b,
                  "verdict": f"narratives: {a['verdict']} · past episodes: {b['verdict']}"}
