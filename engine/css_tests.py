"""
Computational social science, tested on the history we have (13 Dec 2026). Recorded only: nothing here moves a score,
a bet or the index. Run with the daily prediction test (engine/predict_test) and shown in /api/predict-test.

All three read the Bluesky posts the gate kept for each narrative (engine/narrative_posts) and where their authors sit
on the community map (engine/communities). Communities outside the US are left out. The map is today's: an account's
community is where it sits now, which is close to where it sat a few weeks ago (communities change slowly).

  crossing           at past moments: a narrative already carried in 2+ communities (MIN_AUTHORS members each) vs one
                     that was just as loud (same posts, same authors, same stories) but stayed in one or none — more
                     stories in the next 3 days? more new brands in the next 7?
  complex contagion  inside one community, after its k-th member carried a narrative: does another member follow within
                     7 days? Simple contagion: about the same chance whatever k. Complex contagion (Centola): the chance
                     RISES with k — people need several contacts doing it before they join. And: does a narrative started
                     in a community by one big account (BIG+ followers) spread there better than one started by ordinary
                     members?
  echo chambers      at past moments: a narrative carried mostly inside communities that follow each other (high
                     homophily) vs one just as loud carried by open communities — fewer stories in the next 3 days?
"""
import math
import time
from collections import defaultdict

DAY = 86400
MIN_N = 40
MIN_PAIRS = 15


def _posts(session, since):
    """{narrative id: [(ts, did)]} of gated posts, oldest first, merged narratives under the one that absorbed them."""
    from engine import beliefs as B
    from engine.narrative_posts import NarrativePost
    by = defaultdict(list)
    for bid, ts, did in (session.query(NarrativePost.belief_id, NarrativePost.ts, NarrativePost.did)
                         .filter(NarrativePost.about == 1, NarrativePost.ts >= since).order_by(NarrativePost.ts).all()):
        r = B._resolve(session, bid)
        if r is not None:
            by[r.id].append((ts, did))
    return by


def _map(session):
    """(did → US community id, community id → homophily, did → followers)."""
    from engine.communities import Community, CommunityAccount
    abroad = {c.id for c in session.query(Community).all() if c.us == 0}
    hom = {c.id: c.homophily for c in session.query(Community).all() if c.us != 0}
    acc, fol = {}, {}
    for did, com, f in session.query(CommunityAccount.did, CommunityAccount.community, CommunityAccount.followers).all():
        if com is not None and com not in abroad:
            acc[did] = com
        fol[did] = f or 0
    return acc, hom, fol


def _stories(session, since):
    from engine.shiller_tests import _per_belief_ts
    from engine import beliefs as B
    ts = _per_belief_ts(session, since)
    brands = defaultdict(list)
    for bid, t, br in (session.query(B.BeliefLink.belief_id, B.BeliefLink.ts, B.BeliefLink.brand)
                       .filter(B.BeliefLink.belief_id.isnot(None), B.BeliefLink.ts >= since).all()):
        r = B._resolve(session, bid)
        if r is not None and br:
            brands[r.id].append((t, B.bkey(br)))
    return ts, brands


def _moments(now, first, days):
    t0 = now - days * DAY
    d = math.floor(max(first + DAY, t0) / DAY) * DAY
    while d + 3 * DAY <= now:
        yield d
        d += 3 * DAY


# ───────────────────────────── crossing ─────────────────────────────
def test_crossing(session, now):
    from engine.predict_test import stratified, MAX_DAYS
    from engine.communities import MIN_AUTHORS
    since = now - (MAX_DAYS + 30) * DAY
    posts = _posts(session, since)
    acc, _hom, _fol = _map(session)
    st, br = _stories(session, since)
    a_rows, b_rows = [], []
    for nid, ps in posts.items():
        for d in _moments(now, ps[0][0], MAX_DAYS):
            before = [(t, x) for t, x in ps if t < d]
            if not before:
                continue
            members = defaultdict(set)
            for _, x in before:
                if x in acc:
                    members[acc[x]].add(x)
            reached = sum(1 for m in members.values() if len(m) >= MIN_AUTHORS)
            loud = len(before)
            authors = len({x for _, x in before})
            tss = st.get(nid) or []
            s_before = sum(1 for t in tss if t < d)
            nxt = sum(1 for t in tss if d <= t < d + 3 * DAY)
            a_rows.append((1 if reached >= 2 else 0, nxt, loud, authors, s_before))
            if d + 7 * DAY <= now:
                had = {b for t, b in br.get(nid, []) if t < d}
                new = {b for t, b in br.get(nid, []) if d <= t < d + 7 * DAY} - had
                b_rows.append((1 if reached >= 2 else 0, len(new), loud, authors, s_before))
    out = {"what": "at past moments: a narrative already carried in 2+ US communities vs one just as loud in one or none — "
                   "stories in the next 3 days, new brands in the next 7", "cases": len(a_rows),
           "crossed_cases": sum(r[0] for r in a_rows)}
    if len(a_rows) < MIN_N or out["crossed_cases"] < 5:
        return out | {"verdict": f"collecting — {len(a_rows)} moments, {out['crossed_cases']} of them crossed "
                                 f"({MIN_N} and 5 needed)"}
    x, y, loud, au, sb = zip(*a_rows)
    r1, p1, _ = stratified(x, y, [loud, au, sb])
    parts = [(f"crossed narratives get more stories next (extra {r1:+.2f}, p {p1})" if r1 >= 0.1 and p1 < 0.05 else
              f"stories next: no clear difference ({r1:+.2f}, p {p1})")]
    r2 = p2 = None
    if len(b_rows) >= MIN_N and sum(r[0] for r in b_rows) >= 5:
        x, y, loud, au, sb = zip(*b_rows)
        r2, p2, _ = stratified(x, y, [loud, au, sb])
        parts.append(f"they reach more new brands (extra {r2:+.2f}, p {p2})" if r2 >= 0.1 and p2 < 0.05 else
                     f"new brands: no clear difference ({r2:+.2f}, p {p2})")
    sup = (r1 >= 0.1 and p1 < 0.05) or (r2 is not None and r2 >= 0.1 and p2 < 0.05)
    return out | {"stories_beyond_loudness": r1, "p_stories": p1, "brands_beyond_loudness": r2, "p_brands": p2,
                  "verdict": ("supported: " if sup else "not shown: ") + "; ".join(parts)}


# ───────────────────────────── complex contagion ─────────────────────────────
def test_complex_contagion(session, now):
    from engine.shiller_tests import _p_perm
    from engine.communities import BIG
    import random
    posts = _posts(session, now - 120 * DAY)
    acc, _hom, fol = _map(session)
    steps = []                                   # (k carriers so far, another member followed within 7 days?)
    starts = []                                  # (first carrier big?, members carrying it within 7 days of the first)
    for nid, ps in posts.items():
        first_in = {}
        seen = defaultdict(list)                 # community → [(ts, did)] first post of each member
        for t, x in ps:
            c = acc.get(x)
            if c is None or any(x == y for _, y in seen[c]):
                continue
            seen[c].append((t, x))
        for c, lst in seen.items():
            for k, (t, _x) in enumerate(lst, 1):
                if t + 7 * DAY > now:
                    break
                nxt = lst[k][0] if k < len(lst) else None
                steps.append((k, nxt is not None and nxt - t <= 7 * DAY))
            t0, x0 = lst[0]
            if t0 + 7 * DAY <= now:
                starts.append((fol.get(x0, 0) >= BIG, sum(1 for t, _ in lst if t <= t0 + 7 * DAY)))
    out = {"what": "inside a community, after its k-th member carried a narrative: did another member follow within 7 "
                   "days? (rising with k = complex contagion)", "steps": len(steps)}
    if len(steps) < MIN_N:
        return out | {"verdict": f"collecting — {len(steps)} community steps, {MIN_N} needed"}
    rate = lambda xs: (sum(xs) / len(xs)) if xs else None
    by_k = {"1": [f for k, f in steps if k == 1], "2": [f for k, f in steps if k == 2], "3+": [f for k, f in steps if k >= 3]}
    out["follow_rate_by_carriers"] = {k: {"cases": len(v), "rate": None if not v else round(rate(v), 3)} for k, v in by_k.items()}
    lo, hi = by_k["1"], by_k["2"] + by_k["3+"]
    if len(lo) < MIN_PAIRS or len(hi) < MIN_PAIRS:
        return out | {"verdict": f"collecting — {len(lo)} first steps and {len(hi)} later steps, {MIN_PAIRS} each needed"}
    diff = rate(hi) - rate(lo)
    rng = random.Random(7)
    pool, n_lo = lo + hi, len(lo)
    shuffled = []
    for _ in range(2000):
        rng.shuffle(pool)
        shuffled.append(rate(pool[n_lo:]) - rate(pool[:n_lo]))
    p = _p_perm(diff, shuffled)
    big = [m for b, m in starts if b]
    small = [m for b, m in starts if not b]
    out |= {"after_1": round(rate(lo), 3), "after_2_or_more": round(rate(hi), 3), "p": p,
            "started_by_big_account": {"cases": len(big), "members_within_7d": None if not big else round(sum(big) / len(big), 2)},
            "started_by_ordinary_members": {"cases": len(small),
                                            "members_within_7d": None if not small else round(sum(small) / len(small), 2)}}
    v = (f"supported: after 2+ members carried it, another followed {rate(hi):.0%} of the time, against {rate(lo):.0%} "
         f"after one (p {p}) — people join once several around them have" if diff >= 0.1 and p < 0.05 else
         f"not shown: {rate(hi):.0%} followed after 2+ members, {rate(lo):.0%} after one (p {p})")
    return out | {"verdict": v}


# ───────────────────────────── echo chambers ─────────────────────────────
def test_echo_chambers(session, now):
    from engine.predict_test import stratified, MAX_DAYS
    since = now - (MAX_DAYS + 30) * DAY
    posts = _posts(session, since)
    acc, hom, _fol = _map(session)
    st, _br = _stories(session, since)
    rows = []
    for nid, ps in posts.items():
        for d in _moments(now, ps[0][0], MAX_DAYS):
            before = [x for t, x in ps if d - 7 * DAY <= t < d]
            placed = [acc[x] for x in before if x in acc and hom.get(acc[x]) is not None]
            if len(placed) < 3:
                continue
            h = sum(hom[c] for c in placed) / len(placed)
            tss = st.get(nid) or []
            l3 = sum(1 for t in tss if d - 3 * DAY <= t < d)
            nxt = sum(1 for t in tss if d <= t < d + 3 * DAY)
            rows.append((-h, nxt, len(before), l3))
    out = {"what": "at past moments: how closed the communities carrying a narrative are (homophily) vs its stories in "
                   "the next 3 days, among narratives just as loud", "cases": len(rows)}
    if len(rows) < MIN_N:
        return out | {"verdict": f"collecting — {len(rows)} moments with 3+ placed posts, {MIN_N} needed"}
    x, y, loud, l3 = zip(*rows)
    r, p, _ = stratified(x, y, [loud, l3])
    v = (f"supported: narratives carried in open communities get more stories than those inside echo chambers "
         f"(extra {r:+.2f}, p {p})" if r >= 0.1 and p < 0.05 else
         f"not shown: echo chambers make no clear difference ({r:+.2f}, p {p})")
    return out | {"open_beyond_loudness": r, "p": p, "verdict": v}
