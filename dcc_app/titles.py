"""Auto-generate episode title suggestions from a transcript.

Default: local heuristics (keyphrases scored by frequency/position,
scripture references, best sentence) — no internet or API key needed.
Optional: an OpenAI-compatible LLM call when an API key is configured in
settings; any LLM failure falls back to the heuristics.
"""
from __future__ import annotations

import json
import re
import urllib.request
from collections import Counter

BOOKS = [
    "Genesis", "Exodus", "Leviticus", "Numbers", "Deuteronomy", "Joshua", "Judges", "Ruth",
    "1 Samuel", "2 Samuel", "1 Kings", "2 Kings", "1 Chronicles", "2 Chronicles", "Ezra",
    "Nehemiah", "Esther", "Job", "Psalms", "Psalm", "Proverbs", "Ecclesiastes", "Song of Solomon",
    "Isaiah", "Jeremiah", "Lamentations", "Ezekiel", "Daniel", "Hosea", "Joel", "Amos", "Obadiah",
    "Jonah", "Micah", "Nahum", "Habakkuk", "Zephaniah", "Haggai", "Zechariah", "Malachi",
    "Matthew", "Mark", "Luke", "John", "Acts", "Romans", "1 Corinthians", "2 Corinthians",
    "Galatians", "Ephesians", "Philippians", "Colossians", "1 Thessalonians", "2 Thessalonians",
    "1 Timothy", "2 Timothy", "Titus", "Philemon", "Hebrews", "James", "1 Peter", "2 Peter",
    "1 John", "2 John", "3 John", "Jude", "Revelation",
    # Common Tagalog forms
    "Juan", "Roma", "Mga Awit", "Awit", "Kawikaan", "Isaias", "Jeremias", "Ezekiel",
    "Mateo", "Marcos", "Lucas", "Gawa", "Filipos", "Hebreo", "Santiago", "Pahayag",
]
_BOOK_RE = re.compile(
    r"\b(" + "|".join(re.escape(b) for b in sorted(BOOKS, key=len, reverse=True)) +
    r")\s+(\d{1,3})\s*[:\-]\s*(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?",
    re.IGNORECASE)

STOPWORDS = set("""
the a an and or but if then else of at by for with about into through after over between out
against during without before under around among is are was were be been being have has had do does did
will would shall should can could may might must i you he she it we they me him her us them my your his
its our their this that these those am an as on in to from up down off again further once here there when
where why how all any both each few more most other some such no nor not only own same so than too very
just also now new one two
ang mga ng sa na ay at ito iyon ako ka siya tayo kayo sila ko mo niya namin ninyo nila ng isang
""".split())

_WORD_RE = re.compile(r"[A-Za-zÀ-ɏ']+", re.UNICODE)


def _title_case(phrase: str) -> str:
    small = {"a", "an", "the", "and", "or", "of", "in", "on", "at", "to", "for", "with", "ng", "sa", "at"}
    words = phrase.split()
    out = []
    for i, w in enumerate(words):
        lw = w.lower()
        if i > 0 and lw in small:
            out.append(lw)
        else:
            out.append(w[:1].upper() + w[1:].lower() if w else w)
    return " ".join(out)


def find_scripture_refs(text: str) -> list[str]:
    refs = []
    for m in _BOOK_RE.finditer(text or ""):
        book = _title_case(m.group(1).strip())
        ref = f"{book} {m.group(2)}:{m.group(3)}"
        if m.group(4):
            ref += f"-{m.group(4)}"
        if ref not in refs:
            refs.append(ref)
    return refs


def _keyphrases(text: str, top_n: int = 6) -> list[str]:
    tokens = _WORD_RE.findall(text or "")
    if len(tokens) < 8:
        return []
    lower = [t.lower() for t in tokens]
    counts: Counter[str] = Counter()
    first_pos: dict[str, int] = {}
    total = len(lower)
    for n in (2, 3, 4, 1):
        for i in range(0, total - n + 1):
            gram = lower[i:i + n]
            # allow at most one stopword in multiword phrases; singles must not be stopwords
            if n == 1 and gram[0] in STOPWORDS:
                continue
            if sum(1 for w in gram if w in STOPWORDS) > (1 if n > 2 else 0):
                continue
            phrase = " ".join(gram)
            if len(phrase) < 8:
                continue
            counts[phrase] += 1
            first_pos.setdefault(phrase, i)
    scored = []
    for phrase, freq in counts.items():
        if freq < 2 and len(phrase.split()) == 1:
            continue
        pos_bonus = 1.0 + max(0.0, 1.0 - (first_pos[phrase] / max(total, 1))) * 0.6
        # prefer 2-3 word phrases slightly over singles/longer
        len_bonus = {1: 0.7, 2: 1.15, 3: 1.1, 4: 0.9}.get(len(phrase.split()), 0.8)
        scored.append((freq * pos_bonus * len_bonus, phrase))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    for _, phrase in scored:
        if any(phrase in o.lower() or o.lower() in phrase for o in out):
            continue
        out.append(_title_case(phrase))
        if len(out) >= top_n:
            break
    return out


def _best_sentence(text: str) -> str | None:
    sentences = [s.strip() for s in re.split(r"[.!?]+", text or "") if len(s.strip()) >= 40]
    if not sentences:
        return None
    words = Counter(w.lower() for w in _WORD_RE.findall(text or "") if w.lower() not in STOPWORDS)
    top = {w for w, _ in words.most_common(12)}
    best, best_score = None, -1.0
    for s in sentences[:60]:
        toks = [w.lower() for w in _WORD_RE.findall(s)]
        if not toks:
            continue
        hits = sum(1 for w in toks if w in top)
        score = hits / (len(toks) ** 0.5)
        if score > best_score:
            best, best_score = s, score
    if not best:
        return None
    best = re.sub(r"\s+", " ", best).strip(" .!?")
    if len(best) > 82:
        cut = best[:82].rsplit(" ", 1)[0]
        best = cut
    return _title_case(best[:1].upper() + best[1:]) if best else None


def heuristic_titles(text: str, max_suggestions: int = 5) -> list[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    phrases = _keyphrases(text, top_n=max_suggestions)
    refs = find_scripture_refs(text)
    out: list[str] = []
    if phrases and refs:
        candidate = f"{phrases[0]} ({refs[0]})"
        if len(candidate) <= 90:
            out.append(candidate)
    sentence = _best_sentence(text)
    if sentence and sentence not in out:
        out.append(sentence)
    for p in phrases:
        if p not in out:
            out.append(p)
    # de-dupe case-insensitive, cap length
    seen, final = set(), []
    for t in out:
        key = t.lower()
        if key in seen or len(t) > 100:
            continue
        seen.add(key)
        final.append(t)
        if len(final) >= max_suggestions:
            break
    return final


def _llm_titles(text: str, settings: dict, max_suggestions: int) -> list[str]:
    base = str(settings.get("llm_base_url") or "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
    key = str(settings.get("llm_api_key") or "")
    model = str(settings.get("llm_model") or "gemini-2.5-flash")
    excerpt = (text[:4500] + "\n[...]\n" + text[len(text) // 2:len(text) // 2 + 2500] +
               "\n[...]\n" + text[-2500:]) if len(text) > 9000 else text
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You suggest podcast episode titles. Return ONLY a JSON array of strings."},
            {"role": "user", "content": (
                f"Suggest {max_suggestions} episode titles (max 70 characters each, clear not clickbait) "
                f"for this preaching transcript. Reply with a JSON array of strings only.\n\nTranscript:\n{excerpt}")},
        ],
        "temperature": 0.7,
    }
    headers = {"Content-Type": "application/json"}
    if key.strip():
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(
        f"{base}/chat/completions", data=json.dumps(payload).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"]["content"]
    m = re.search(r"\[.*\]", content, re.DOTALL)
    items = json.loads(m.group(0)) if m else []
    out = []
    for item in items:
        t = re.sub(r"\s+", " ", str(item)).strip(" -*0123456789.\"'")
        if t and len(t) <= 100 and t not in out:
            out.append(t)
    return out[:max_suggestions]


def suggest_titles(text: str, settings: dict | None = None, max_suggestions: int = 5,
                   progress_cb=None, should_cancel=None) -> dict:
    """Returns {titles, source, ai_title, ai_description}.

    Provider chain: DuckDuckGo AI (free, anonymous, no login — default on)
    -> Claude chat (if enabled+signed in) -> OpenAI-compatible LLM API
    (Gemini/Groq/Ollama; if enabled) -> local heuristics. Any provider
    failure falls through to the next; the heuristic scripture candidate
    is always kept in the list.
    """
    settings = settings or {}
    heuristic = heuristic_titles(text, max_suggestions)

    def _finish(ai_title: str, ai_desc: str, source: str) -> dict:
        titles = ([ai_title] if ai_title else []) + [t for t in heuristic if t != ai_title]
        return {"titles": titles[:max_suggestions], "source": source,
                "ai_title": ai_title or "", "ai_description": ai_desc or ""}

    def _is_cancelled(exc: Exception) -> bool:
        return exc.__class__.__name__ == "CancelledError"

    # 1) DuckDuckGo AI — free, no login/API key (default on unless disabled)
    if settings.get("duckduckgo_enabled", True) is not False:
        try:
            from .duckduckgo_service import get_duckduckgo_titles
            r = get_duckduckgo_titles(
                text, headless=True,
                progress_cb=(lambda f, m: progress_cb(f, m)) if progress_cb else None,
                should_cancel=should_cancel)
            if r.get("title"):
                return _finish(r["title"], r.get("description", ""), "duckduckgo")
        except Exception as e:
            if _is_cancelled(e):
                raise
            if progress_cb:
                progress_cb(0.95, "DuckDuckGo unavailable — falling back…")
    # 2) Claude chat (signed-in profile, if enabled)
    if settings.get("claude_enabled"):
        try:
            from .claude_service import get_claude_titles
            r = get_claude_titles(
                text, chat_url=str(settings.get("claude_chat_url") or "") or None,
                headless=True,
                progress_cb=(lambda f, m: progress_cb(f, m)) if progress_cb else None,
                should_cancel=should_cancel)
            if r.get("title"):
                return _finish(r["title"], r.get("description", ""), "claude")
        except Exception as e:
            if _is_cancelled(e):
                raise
    # 3) OpenAI-compatible LLM API (Gemini/Groq/Ollama/...)
    _base = str(settings.get("llm_base_url") or "")
    _no_key_ok = ("localhost" in _base) or ("127.0.0.1" in _base)
    if settings.get("llm_enabled") and (str(settings.get("llm_api_key") or "").strip() or _no_key_ok):
        try:
            titles = _llm_titles(text, settings, max_suggestions)
            if titles:
                merged = list(titles) + [t for t in heuristic if t not in titles]
                return {"titles": merged[:max_suggestions], "source": "llm+heuristic",
                        "ai_title": titles[0], "ai_description": ""}
        except Exception as e:
            if _is_cancelled(e):
                raise
    return {"titles": heuristic, "source": "heuristic", "ai_title": "", "ai_description": ""}
