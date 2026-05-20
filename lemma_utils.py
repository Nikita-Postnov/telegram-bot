"""Общая лемматизация русских слов через pymorphy3.

Используется в /route (алиасы), /search (FTS5 индекс) и /note_find.
Один MorphAnalyzer на весь бот — экономит RAM."""
import logging

log = logging.getLogger(__name__)

_morph = None
_unavailable = False


def _get_morph():
    """Ленивая инициализация. None если pymorphy3 недоступен."""
    global _morph, _unavailable
    if _unavailable:
        return None
    if _morph is not None:
        return _morph
    try:
        import pymorphy3
        _morph = pymorphy3.MorphAnalyzer()
        log.info("pymorphy3 loaded (shared lemma_utils)")
    except Exception as e:
        log.warning("pymorphy3 unavailable: %r — лемматизация отключена", e)
        _unavailable = True
        return None
    return _morph


def lemmatize_word(word: str) -> str:
    """Лемма одного слова. Без pymorphy — возвращает word."""
    morph = _get_morph()
    if morph is None:
        return word
    try:
        return morph.parse(word)[0].normal_form
    except Exception:
        return word


def lemmatize_text(text: str) -> str:
    """Лемматизирует фразу пословно (по space split). Сохраняет порядок."""
    morph = _get_morph()
    if morph is None or not text:
        return text
    words = text.split()
    return " ".join(lemmatize_word(w) for w in words)


def lemmatize_for_index(text: str) -> str:
    """Леммы из текста через regex \w+ — для FTS5 индекса.

    Возвращает токены через пробел, lowercase. Без pymorphy — fallback на
    просто lowercase токены."""
    if not text:
        return ""
    import re
    words = re.findall(r"\w+", text.lower(), flags=re.UNICODE)
    morph = _get_morph()
    if morph is None:
        return " ".join(words)
    return " ".join(lemmatize_word(w) for w in words)


# ─── Snowball-стеммер для широкого поиска в /note_find ─────────────────────

_stemmer = None
_stemmer_unavailable = False


def _get_stemmer():
    """Ленивая инициализация SnowballStemmer для русского.

    Снежок режет агрессивнее лемматизации (купить/куплю/купил → "куп").
    Используется как 3-й уровень фолбэка в /note_find для дериватизации."""
    global _stemmer, _stemmer_unavailable
    if _stemmer_unavailable:
        return None
    if _stemmer is not None:
        return _stemmer
    try:
        from nltk.stem.snowball import SnowballStemmer
        _stemmer = SnowballStemmer("russian")
        log.info("snowball stemmer loaded (russian)")
    except Exception as e:
        log.warning("snowball unavailable: %r — стемминг отключён", e)
        _stemmer_unavailable = True
        return None
    return _stemmer


def stem_word(word: str) -> str:
    """Snowball-стем одного слова. Без nltk — возвращает word."""
    s = _get_stemmer()
    if s is None:
        return word
    try:
        return s.stem(word)
    except Exception:
        return word


def stem_text(text: str) -> str:
    """Snowball-стем каждого слова в тексте (regex \w+, lowercase)."""
    if not text:
        return ""
    import re
    words = re.findall(r"\w+", text.lower(), flags=re.UNICODE)
    return " ".join(stem_word(w) for w in words)
