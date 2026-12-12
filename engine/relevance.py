"""
Is this post / video about THIS story? (1 Dec 2026)
==================================================
The story searches on Bluesky and YouTube are built from the brand plus a few headline words, so they also catch
anything that names the brand and one common word ("McDonald's" + "never" → a Pokémon Happy Meal post). Until
now those counted as "people talking about it beyond the news" — the condition every tip and viral bet needs.

Now every found post or video is read by the AI helper we already use (Gemini, free tier) together with the
story's headline: only the ones about this story are counted and shown. Unchecked results never count:
when the AI is not available, the check is stored as UNCHECKED and the story simply waits for the next round.

Cheap by design: one AI call per search (up to MAX_ITEMS items in one prompt), answers cached per story so posts
seen in the last round are not asked about again, and a daily budget.
"""
import hashlib
import time

MAX_ITEMS = 30
DAILY_CALLS = 600            # 12 Dec 2026: more posts reach the gate now (talk that isn't food-sounding)

_PROMPT = """A news story: "{title}" (company: {company}).

Below are social media posts / video titles that mention the company. Which of them are about THIS story — they
react to, share or discuss the same event or claim? Be strict: a post that only names the company, or shares a
common word with the headline (employees, never, price…), but is about something else is NOT about this story.
When unsure, leave it out.

{items}

Answer JSON only: {{"about": [numbers of the items that are about this story]}}"""

_cache = {}                                   # (sid, text hash) → True / False
_state = {"day": None, "calls": 0, "last_error": None}


def _h(text):
    return hashlib.sha1((text or "").strip().lower().encode()).hexdigest()[:16]


def _budget_ok():
    day = time.strftime("%Y-%m-%d", time.gmtime())
    if _state["day"] != day:
        _state.update(day=day, calls=0)
    return _state["calls"] < DAILY_CALLS


def about_story(sid, title, company, texts, ask=None):
    """→ list of booleans (one per text), or None when the AI could not check (then nothing may count)."""
    if not texts:
        return []
    keys = [(sid, _h(t)) for t in texts]
    todo = [i for i, k in enumerate(keys) if k not in _cache][:MAX_ITEMS]
    if todo:
        if not _budget_ok():
            _state["last_error"] = "daily AI budget used"
            return None
        if ask is None:
            from engine.narratives import ask_json as ask
        items = "\n".join(f"{n + 1}. {texts[i].replace(chr(10), ' ')[:240]}" for n, i in enumerate(todo))
        _state["calls"] += 1
        try:
            res = ask(_PROMPT.format(title=(title or "")[:200], company=company or "", items=items), max_tokens=120)
        except Exception as e:
            res, _state["last_error"] = None, str(e)[:120]
        if not isinstance(res, dict) or not isinstance(res.get("about"), list):
            _state["last_error"] = _state["last_error"] or "AI not available"
            return None
        yes = set()
        for x in res["about"]:
            try:
                yes.add(int(x))
            except (TypeError, ValueError):
                pass
        for n, i in enumerate(todo):
            _cache[keys[i]] = (n + 1) in yes
    if any(k not in _cache for k in keys):    # more than MAX_ITEMS new ones: the rest waits for the next round
        return [_cache.get(k, False) for k in keys]
    return [_cache[k] for k in keys]


def status():
    return {"calls_today": _state["calls"], "budget": DAILY_CALLS, "last_error": _state["last_error"]}


_BELIEF_PROMPT = """A belief people retell about US food & drink companies: "{claim}"

Below are social media posts found with words of that belief. Which of them EXPRESS, SHARE, ARGUE ABOUT or REACT TO
this belief (agreeing or disagreeing)? Be strict: a post that only shares a word ("price", "shrink") but is about
something else — a recipe, a sale, a joke on another topic — does NOT count. When unsure, leave it out.

{items}

Answer JSON only: {{"about": [numbers of the posts about this belief]}}"""


def about_belief(belief_id, claim, texts, ask=None):
    """Same gate as about_story, for a narrative: → list of booleans, or None when the AI could not check."""
    if not texts:
        return []
    key = f"b{belief_id}"
    keys = [(key, _h(t)) for t in texts]
    todo = [i for i, k in enumerate(keys) if k not in _cache][:MAX_ITEMS]
    if todo:
        if not _budget_ok():
            _state["last_error"] = "daily AI budget used"
            return None
        if ask is None:
            from engine.narratives import ask_json as ask
        items = "\n".join(f"{n + 1}. {texts[i].replace(chr(10), ' ')[:240]}" for n, i in enumerate(todo))
        _state["calls"] += 1
        try:
            res = ask(_BELIEF_PROMPT.format(claim=(claim or "")[:220], items=items), max_tokens=120)
        except Exception as e:
            res, _state["last_error"] = None, str(e)[:120]
        if not isinstance(res, dict) or not isinstance(res.get("about"), list):
            _state["last_error"] = _state["last_error"] or "AI not available"
            return None
        yes = set()
        for x in res["about"]:
            try:
                yes.add(int(x))
            except (TypeError, ValueError):
                pass
        for n, i in enumerate(todo):
            _cache[keys[i]] = (n + 1) in yes
    return [_cache.get(k) for k in keys]          # None = not judged yet (more than MAX_ITEMS new ones): next round
