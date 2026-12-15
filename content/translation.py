"""
Bilingual content translation service.

Canonical source: English fields. Arabic fields (`*_ar`) are stored side-by-side
in the same record and remain admin-editable at all times.

Behavior:
- When an Arabic field is blank, the public API translates the English source
  (LibreTranslate-compatible `TRANSLATION_API_URL`, then MyMemory as free
  fallback) and the result is PERSISTED to the model field and marked
  machine-generated in the model's `ar_is_machine` JSON registry
  ({ar_field_name: True}). Missing/False means human-reviewed Arabic.
- Provider results are cached in the shared Django cache (Redis when REDIS_URL
  is configured) for `TRANSLATION_CACHE_TTL` seconds.
- FAILED translations are NEVER cached or persisted as English — a failure is
  only marked with a short-lived marker (FAILURE_CACHE_TTL) so the next read
  or the retry endpoint can call the provider again.
- Human Arabic entered by an admin is never overwritten by the machine;
  overwriting requires the explicit force flags on `retranslate_object`.
- `clear_translation_cache` / `invalidate_object_translations` invalidate cache
  entries when English or Arabic source content changes (wired via pre_save
  signals in models.py).
"""
import hashlib
import logging

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

# Kept for backwards compatibility; the live TTL now comes from settings.
CACHE_TTL = getattr(settings, "TRANSLATION_CACHE_TTL", 60 * 60 * 24 * 30)

# Short TTL for the "we could not translate this right now" marker so failed
# lookups are retried soon instead of being remembered as English for a month.
FAILURE_CACHE_TTL = 60  # seconds

# Global circuit breaker: after a provider failure, skip all network calls for
# this long so bulk saves/reads with a dead provider don't stall the app.
PROVIDER_DOWN_TTL = 30  # seconds

DEFAULT_TIMEOUT = 5

# Name of the JSONField on translatable models that records which Arabic
# fields were machine-generated. A model-level equivalent of per-field
# `<field>_ar_is_machine` flags (single column instead of dozens).
MACHINE_FLAG_FIELD = "ar_is_machine"


def _cache_backend():
    """The shared Django cache (Redis when configured, locmem otherwise)."""
    return cache


def _cache_key(text: str, source: str, target: str) -> str:
    h = hashlib.md5(f"{source}:{target}:{text}".encode("utf-8")).hexdigest()
    return f"translate:{h}"


def _failure_cache_key(text: str, source: str, target: str) -> str:
    h = hashlib.md5(f"{source}:{target}:{text}".encode("utf-8")).hexdigest()
    return f"translate:failed:{h}"


def _is_arabic(text: str) -> bool:
    if not text:
        return False
    arabic = sum(1 for c in text if "\u0600" <= c <= "\u06FF")
    return arabic / max(len(text), 1) > 0.3


def _translate_via_libre(text: str, source: str, target: str) -> str | None:
    url = getattr(settings, "TRANSLATION_API_URL", "") or ""
    if not url:
        return None
    try:
        resp = requests.post(
            url,
            json={"q": text, "source": source, "target": target, "format": "text"},
            timeout=DEFAULT_TIMEOUT,
        )
        if resp.ok:
            data = resp.json()
            t = data.get("translatedText") or data.get("translation")
            if t and str(t).strip():
                return str(t).strip()
    except Exception as e:
        logger.debug("LibreTranslate failed: %s", e)
    return None


def _translate_via_mymemory(text: str, source: str, target: str) -> str | None:
    try:
        resp = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": text, "langpair": f"{source}|{target}"},
            timeout=DEFAULT_TIMEOUT,
        )
        if resp.ok:
            data = resp.json()
            translated = (data.get("responseData") or {}).get("translatedText")
            # MyMemory returns the original text on failure; detect via the
            # warning marker or by comparing against the source.
            if translated and "MYMEMORY WARNING" not in translated and translated.strip() != text.strip():
                return translated.strip()
            # Even if identical, accept it when it actually looks Arabic.
            if translated and _is_arabic(translated):
                return translated.strip()
    except Exception as e:
        logger.debug("MyMemory translate failed: %s", e)
    return None


def _translate_via_google_gtx(text: str, source: str = "en", target: str = "ar") -> str | None:
    try:
        resp = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text},
            timeout=DEFAULT_TIMEOUT,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        if resp.ok:
            data = resp.json()
            if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                translated = "".join(part[0] for part in data[0] if part and len(part) > 0 and part[0])
                if translated and translated.strip():
                    return translated.strip()
    except Exception as e:
        logger.debug("Google GTX translate failed: %s", e)
    return None


def _call_providers(text: str, source: str, target: str) -> str | None:
    """Call translation providers in order: LibreTranslate -> Google GTX -> MyMemory."""
    res = _translate_via_libre(text, source, target)
    if res:
        return res
    res = _translate_via_google_gtx(text, source, target)
    if res:
        return res
    res = _translate_via_mymemory(text, source, target)
    if res:
        return res
    return None


# A full page of content has dozens of blank fields. Calling the provider once
# per field makes a single dashboard save take minutes, so texts are translated
# in batches and only the misses fall back to the per-text path above.
BATCH_MAX_ITEMS = 40
BATCH_MAX_CHARS = 1500
BATCH_TIMEOUT = 20


def _translate_batch_google(texts: list[str], source: str, target: str) -> dict[str, str]:
    """Translate many texts in one provider request. Returns {source_text: translation}."""
    if not texts:
        return {}
    try:
        resp = requests.get(
            "https://translate.googleapis.com/translate_a/t",
            params=[("client", "gtx"), ("sl", source), ("tl", target)]
            + [("q", text) for text in texts],
            timeout=BATCH_TIMEOUT,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        if not resp.ok:
            return {}
        data = resp.json()
    except Exception as e:
        logger.debug("Batch translate failed: %s", e)
        return {}

    if isinstance(data, str):
        data = [data]
    if not isinstance(data, list):
        return {}

    out: dict[str, str] = {}
    for text, item in zip(texts, data):
        value = ""
        if isinstance(item, str):
            value = item
        elif isinstance(item, list):
            # A single input comes back as a list of [segment, original, ...].
            value = "".join(
                seg[0] for seg in item
                if isinstance(seg, list) and seg and isinstance(seg[0], str)
            )
        if value.strip():
            out[text] = value.strip()
    return out


def translate_many(texts, source: str = "en", target: str = "ar") -> dict[str, str]:
    """Translate a collection of texts, reusing and filling the shared cache."""
    if not texts or not getattr(settings, "TRANSLATION_ENABLED", True):
        return {}
    ttl = getattr(settings, "TRANSLATION_CACHE_TTL", CACHE_TTL)
    backend = _cache_backend()

    pending: dict[str, str] = {}  # cache key -> source text
    resolved: dict[str, str] = {}
    for text in texts:
        text = str(text or "")
        if not text.strip():
            continue
        if target == "ar" and _is_arabic(text):
            resolved[text] = text
            continue
        if target == "en" and not _is_arabic(text):
            resolved[text] = text
            continue
        key = _cache_key(text, source, target)
        try:
            cached = backend.get(key)
        except Exception:
            cached = None
        if cached:
            resolved[text] = cached
        elif not _recently_failed(text, source, target):
            pending[key] = text

    todo = list(pending.values())
    chunks: list[list[str]] = []
    current: list[str] = []
    chars = 0
    for text in todo:
        if current and (len(current) >= BATCH_MAX_ITEMS or chars + len(text) > BATCH_MAX_CHARS):
            chunks.append(current)
            current = []
            chars = 0
        current.append(text)
        chars += len(text)
    if current:
        chunks.append(current)

    for chunk in chunks:
        for text, translated in _translate_batch_google(chunk, source, target).items():
            if not translated or translated == text:
                continue
            resolved[text] = translated
            try:
                backend.set(_cache_key(text, source, target), translated, ttl)
            except Exception:
                pass
        # Anything the batch did not return is translated one by one so a single
        # bad entry cannot block the rest; failures are left to the caller.
        for text in chunk:
            if text in resolved:
                continue
            translated = _call_providers(text, source, target)
            if translated and translated != text:
                resolved[text] = translated
                try:
                    backend.set(_cache_key(text, source, target), translated, ttl)
                except Exception:
                    pass

    if resolved:
        try:
            backend.delete(_provider_down_key())
        except Exception:
            pass
    return resolved


def _collect_json_texts(value, source: str) -> set:
    """Texts needing translation inside an inline bilingual JSON structure."""
    found: set = set()
    if isinstance(value, list):
        for item in value:
            found |= _collect_json_texts(item, source)
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and (key.endswith("Ar") or key.endswith("_ar")):
                continue
            if isinstance(item, str):
                if not item.strip():
                    continue
                ar_key = next(
                    (candidate for candidate in (key + "Ar", key + "_ar") if candidate in value),
                    None,
                )
                if ar_key is None:
                    continue
                counterpart = value.get(ar_key)
                counterpart = counterpart if isinstance(counterpart, str) else ""
                if source == "ar" and not counterpart.strip() and _is_arabic(item):
                    found.add(item)
                elif source == "en" and not item.strip() and _is_arabic(counterpart):
                    found.add(counterpart)
            elif isinstance(item, (dict, list)):
                found |= _collect_json_texts(item, source)
    return found


def _plain_strings(value) -> set:
    found: set = set()
    if isinstance(value, str):
        if value.strip():
            found.add(value)
    elif isinstance(value, list):
        for item in value:
            found |= _plain_strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            found |= _plain_strings(item)
    return found


def _list_has_text(items) -> bool:
    """True when a JSON list contains at least one non-blank value.

    The admin forms can save placeholder rows like ``[""]``; treat those as
    blank so the authored side still generates the other language.
    """
    return bool(_plain_strings(items))


def prefetch_translations(instance, directions=("ar", "en")) -> None:
    """Populate the translation cache for every field about to be generated.

    This turns a full-page save from one provider call per field into a couple
    of batched requests. Nothing is written: the normal persist path then finds
    its translations in the cache.
    """
    from .models import TRANSLATABLE_FIELDS, TRANSLATABLE_JSON_FIELDS

    model_name = type(instance).__name__
    jobs: dict[tuple[str, str], set] = {}

    for en_field, ar_field in TRANSLATABLE_FIELDS.get(model_name, []):
        en_value = str(getattr(instance, en_field, None) or "")
        ar_value = str(getattr(instance, ar_field, None) or "")
        if "ar" in directions and ar_value.strip() and not en_value.strip() and _is_arabic(ar_value):
            jobs.setdefault(("ar", "en"), set()).add(ar_value)
        if "en" in directions and en_value.strip() and not ar_value.strip() and not _is_arabic(en_value):
            jobs.setdefault(("en", "ar"), set()).add(en_value)

    for json_field in TRANSLATABLE_JSON_FIELDS.get(model_name, []):
        ar_field = f"{json_field}_ar"
        if hasattr(instance, ar_field):
            en_value = getattr(instance, json_field, None)
            ar_value = getattr(instance, ar_field, None)
            if "ar" in directions and not _list_has_text(en_value) and _list_has_text(ar_value):
                jobs.setdefault(("ar", "en"), set()).update(
                    _plain_strings(ar_value))
            if "en" in directions and _list_has_text(en_value) and not _list_has_text(ar_value):
                jobs.setdefault(("en", "ar"), set()).update(
                    _plain_strings(en_value))
        else:
            value = getattr(instance, json_field, None)
            if not value:
                continue
            if "ar" in directions:
                for text in _collect_json_texts(value, "ar"):
                    jobs.setdefault(("ar", "en"), set()).add(text)
            if "en" in directions:
                for text in _collect_json_texts(value, "en"):
                    jobs.setdefault(("en", "ar"), set()).add(text)

    for (source, target), texts in jobs.items():
        translate_many(sorted(texts), source, target)


def _mark_failure(text: str, source: str, target: str) -> None:
    """Remember a failure briefly so consecutive requests don't hammer providers."""
    try:
        _cache_backend().set(
            _failure_cache_key(text, source, target), True, FAILURE_CACHE_TTL
        )
    except Exception:
        pass


def _recently_failed(text: str, source: str, target: str) -> bool:
    try:
        return bool(_cache_backend().get(_failure_cache_key(text, source, target)))
    except Exception:
        return False


def _provider_down_key() -> str:
    return "translate:provider:down"


def _mark_provider_down() -> None:
    try:
        _cache_backend().set(_provider_down_key(), True, PROVIDER_DOWN_TTL)
    except Exception:
        pass


def _provider_down() -> bool:
    try:
        return bool(_cache_backend().get(_provider_down_key()))
    except Exception:
        return False


def clear_failure_marker(text: str, source: str = "en", target: str = "ar") -> None:
    """Drop the short-lived failure marker for a text (used before retries)."""
    try:
        _cache_backend().delete(_failure_cache_key(text, source, target))
    except Exception:
        pass


def clear_provider_down_marker() -> None:
    """Reset the global circuit breaker (used by the retry endpoint/tests)."""
    try:
        _cache_backend().delete(_provider_down_key())
    except Exception:
        pass


def reset_failure_state() -> None:
    """Clear every failure marker + the circuit breaker, keeping success cache.

    Called by the admin retry endpoint so a retranslation attempt genuinely
    reaches the provider again even if it failed moments earlier.
    """
    try:
        _cache_backend().delete_pattern("translate:failed:*")
    except Exception:
        pass
    clear_provider_down_marker()


def clear_translation_cache(text: str | None = None, source: str = "en", target: str = "ar") -> None:
    """Invalidate the cache entry for `text` (or all `translate:*` entries)."""
    backend = _cache_backend()
    try:
        if text:
            backend.delete(_cache_key(text, source, target))
            clear_failure_marker(text, source, target)
        else:
            backend.delete_pattern("translate:*")
    except Exception as e:
        logger.debug("clear_translation_cache failed: %s", e)


def translate_text(text: str, source: str = "en", target: str = "ar") -> str:
    """Translate `text` bidirectionally with caching and graceful fallback.

    Returns source text when translation fails (never blank) but NEVER caches
    that fallback as a successful translation.
    """
    if not text or not text.strip():
        return ""
    if target == "ar" and _is_arabic(text):
        return text
    if target == "en" and not _is_arabic(text):
        return text
    if not getattr(settings, "TRANSLATION_ENABLED", True):
        return text

    ttl = getattr(settings, "TRANSLATION_CACHE_TTL", CACHE_TTL)
    key = _cache_key(text, source, target)
    try:
        cached = _cache_backend().get(key)
    except Exception:
        cached = None
    if cached:
        return cached

    if _recently_failed(text, source, target) or _provider_down():
        return text

    result = _call_providers(text, source, target)
    if not result:
        _mark_failure(text, source, target)
        _mark_provider_down()
        return text  # fallback: return source text, do NOT cache it as success

    try:
        _cache_backend().delete(_provider_down_key())
    except Exception:
        pass

    try:
        _cache_backend().set(key, result, ttl)
    except Exception:
        pass
    return result


def get_translated(value_ar: str | None, value_en: str | None, target: str = "ar") -> str:
    """Return the value for the requested locale (bidirectional).

    - target == "ar": Arabic if present, else auto-translate English source.
    - target == "en": English if present, else auto-translate Arabic source.
    """
    if target == "ar":
        if value_ar and value_ar.strip():
            return value_ar
        if value_en and value_en.strip():
            return translate_text(value_en, source="en", target="ar")
        return value_ar or value_en or ""
    else:
        if value_en and value_en.strip():
            return value_en
        if value_ar and value_ar.strip():
            return translate_text(value_ar, source="ar", target="en")
        return value_en or value_ar or ""


# ---------------------------------------------------------------------------
# Persistence layer: translate once, then store the result on the model record
# and mark it machine-generated so it is never confused with human entries.
# ---------------------------------------------------------------------------

def _registry_get(instance, ar_field: str) -> bool:
    reg = getattr(instance, MACHINE_FLAG_FIELD, None)
    return bool(reg.get(ar_field)) if isinstance(reg, dict) else False


def _registry_set(instance, ar_field: str, value: bool) -> dict:
    reg = getattr(instance, MACHINE_FLAG_FIELD, None)
    reg = dict(reg) if isinstance(reg, dict) else {}
    if value:
        reg[ar_field] = True
    else:
        reg.pop(ar_field, None)
    setattr(instance, MACHINE_FLAG_FIELD, reg)
    return reg


def persist_translation(
    instance,
    en_field: str,
    ar_field: str,
    source: str = "en",
    target: str = "ar",
    force: bool = False,
    force_human: bool = False,
) -> str:
    """Translate between `en_field` and `ar_field` on `instance` and persist.

    Rules:
    - Automatically detects wrong-field content (e.g. Arabic entered in English field)
      and safely populates the opposite language without destroying original content.
    - Never overwrites non-blank target content unless force or force_human is enabled.
    - Updates DB via queryset.update() to avoid signal recursion.
    """
    en_value = str(getattr(instance, en_field, None) or "")
    ar_value = str(getattr(instance, ar_field, None) or "")

    # Check for wrong field placement (Arabic in English field or English in Arabic field)
    en_is_ar = _is_arabic(en_value)
    ar_is_en = bool(ar_value.strip()) and not _is_arabic(ar_value)

    db_updates = {}
    registry = dict(getattr(instance, MACHINE_FLAG_FIELD, None) or {})

    # Case 1: Arabic entered into English field
    if en_is_ar:
        if not ar_value.strip() or force or force_human:
            ar_value = en_value
            setattr(instance, ar_field, ar_value)
            db_updates[ar_field] = ar_value
        translated_en = translate_text(en_value, source="ar", target="en")
        if translated_en and translated_en != en_value:
            setattr(instance, en_field, translated_en)
            db_updates[en_field] = translated_en
            registry[en_field + "_is_machine"] = True

    # Case 2: English entered into Arabic field
    elif ar_is_en:
        if not en_value.strip() or force or force_human:
            en_value = ar_value
            setattr(instance, en_field, en_value)
            db_updates[en_field] = en_value
        translated_ar = translate_text(ar_value, source="en", target="ar")
        if translated_ar and translated_ar != ar_value:
            setattr(instance, ar_field, translated_ar)
            db_updates[ar_field] = translated_ar
            registry[ar_field] = True

    # Case 3: English present, Arabic blank
    elif en_value.strip() and not ar_value.strip():
        result = translate_text(en_value, source="en", target="ar")
        if result and result.strip() != en_value.strip():
            ar_value = result
            setattr(instance, ar_field, result)
            db_updates[ar_field] = result
            registry[ar_field] = True

    # Case 4: Arabic present, English blank
    elif ar_value.strip() and not en_value.strip():
        result = translate_text(ar_value, source="ar", target="en")
        if result and result.strip() != ar_value.strip():
            en_value = result
            setattr(instance, en_field, result)
            db_updates[en_field] = result
            registry[en_field + "_is_machine"] = True

    # Case 5: Both present - forced regeneration.
    # The two sides are derived from each other, so a forced retranslation
    # regenerates the side the engine owns: machine English is rebuilt from the
    # Arabic source, machine Arabic is rebuilt from the English source.
    elif en_value.strip() and ar_value.strip():
        ar_is_machine = registry.get(ar_field, False)
        en_is_machine = registry.get(en_field + "_is_machine", False)
        if (ar_is_machine and (force or force_human)) or (not ar_is_machine and force_human):
            result = translate_text(en_value, source="en", target="ar")
            if result and result.strip() != en_value.strip():
                ar_value = result
                setattr(instance, ar_field, result)
                db_updates[ar_field] = result
                registry[ar_field] = True
        if en_is_machine and force:
            # Arabic is the authored source; rebuild the generated English.
            result = translate_text(ar_value, source="ar", target="en")
            if result and result.strip() != ar_value.strip():
                en_value = result
                setattr(instance, en_field, result)
                db_updates[en_field] = result
                registry[en_field + "_is_machine"] = True

    if db_updates:
        setattr(instance, MACHINE_FLAG_FIELD, registry)
        db_updates[MACHINE_FLAG_FIELD] = registry
        if getattr(instance, "pk", None):
            type(instance).objects.filter(pk=instance.pk).update(**db_updates)

    if target == "en":
        return getattr(instance, en_field, "") or ar_value
    return getattr(instance, ar_field, "") or en_value


def retranslate_object(instance, force: bool = False, force_human: bool = False, direction: str = "auto") -> dict:
    """Re-run machine translation for every translatable field on `instance`.

    ``direction``:
    - ``"auto"`` (default): fill whichever side is blank, both ways. Forced
      calls rebuild only the side the engine owns (machine text).
    - ``"ar_to_en"``: Arabic is the source. English is (re)generated from it and
      Arabic is never modified — the canonical mode for this platform.
    - ``"en_to_ar"``: legacy English-first mode.

    Returns ``{field: value_after_call}`` for every scalar field handled.
    """
    from .models import TRANSLATABLE_FIELDS, TRANSLATABLE_JSON_FIELDS

    model_name = type(instance).__name__
    results: dict = {}
    db_updates: dict = {}
    registry = dict(getattr(instance, MACHINE_FLAG_FIELD, None) or {})

    if not (force or force_human):
        # Filling blanks: batch the provider calls like the save path does.
        prefetch_translations(
            instance,
            directions=("ar",) if direction == "ar_to_en"
            else ("en",) if direction == "en_to_ar" else ("ar", "en"),
        )

    for en_field, ar_field in TRANSLATABLE_FIELDS.get(model_name, []):
        en_value = str(getattr(instance, en_field, None) or "")
        ar_value = str(getattr(instance, ar_field, None) or "")
        has_ar = _has_text(ar_value) and _is_arabic(ar_value)
        has_en = _has_text(en_value)

        if direction == "ar_to_en":
            # Arabic is the source. Fill a blank English side, and regenerate
            # existing English only when the engine produced it (or the caller
            # explicitly forces human text to be replaced).
            en_is_machine = registry.get(_en_registry_key(en_field), False)
            if has_ar and (not has_en or (en_is_machine and force) or force_human):
                clear_translation_cache(ar_value, "ar", "en")
                translated = translate_text(ar_value, source="ar", target="en")
                if _has_text(translated) and translated != ar_value:
                    setattr(instance, en_field, translated)
                    db_updates[en_field] = translated
                    registry[_en_registry_key(en_field)] = True
        elif direction == "en_to_ar":
            # Legacy English-first direction.
            ar_is_machine = registry.get(ar_field, False)
            if has_en and (not _has_text(ar_value) or (ar_is_machine and force) or force_human):
                clear_translation_cache(en_value, "en", "ar")
                translated = translate_text(en_value, source="en", target="ar")
                if _has_text(translated) and translated != en_value:
                    setattr(instance, ar_field, translated)
                    db_updates[ar_field] = translated
                    registry[ar_field] = True
        else:
            if not has_en and not _has_text(ar_value):
                continue
            if force or force_human:
                if _has_text(ar_value):
                    clear_translation_cache(ar_value, "ar", "en")
                if has_en:
                    clear_translation_cache(en_value, "en", "ar")
            persist_translation(
                instance, en_field, ar_field, force=force, force_human=force_human
            )

        results[en_field] = str(getattr(instance, en_field, "") or "")
        results[ar_field] = str(getattr(instance, ar_field, "") or "")

    if db_updates:
        setattr(instance, MACHINE_FLAG_FIELD, registry)
        db_updates[MACHINE_FLAG_FIELD] = registry
        if getattr(instance, "pk", None):
            type(instance).objects.filter(pk=instance.pk).update(**db_updates)

    if direction == "auto":
        # Bilingual JSON columns (objectives, faqs, floating cards ...).
        sync_missing_translations(instance, force=force, force_human=force_human)
    else:
        for json_field in TRANSLATABLE_JSON_FIELDS.get(model_name, []):
            if hasattr(instance, f"{json_field}_ar"):
                _sync_json_pair(
                    instance,
                    json_field,
                    f"{json_field}_ar",
                    source="ar" if direction == "ar_to_en" else "en",
                )
            elif direction == "ar_to_en":
                _sync_json_column(instance, json_field, "ar", "en")
            else:
                _sync_json_column(instance, json_field, "en", "ar")

    return results


def invalidate_object_translations(instance) -> None:
    """Invalidate cached translations for every English & Arabic field on `instance`."""
    from .models import TRANSLATABLE_FIELDS, TRANSLATABLE_JSON_FIELDS

    for en_field, ar_field in TRANSLATABLE_FIELDS.get(type(instance).__name__, []):
        en_value = getattr(instance, en_field, None)
        ar_value = getattr(instance, ar_field, None)
        if en_value:
            clear_translation_cache(str(en_value), "en", "ar")
        if ar_value:
            clear_translation_cache(str(ar_value), "ar", "en")

    for json_field in TRANSLATABLE_JSON_FIELDS.get(type(instance).__name__, []):
        value = getattr(instance, json_field, None)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    clear_translation_cache(item, "en", "ar")
                    clear_translation_cache(item, "ar", "en")


def is_machine_generated(instance, ar_field: str) -> bool:
    """Public helper: is the Arabic in `ar_field` machine-generated?"""
    has_ar = bool(str(getattr(instance, ar_field, "") or "").strip())
    return has_ar and _registry_get(instance, ar_field)


def is_english_machine_generated(instance, en_field: str) -> bool:
    """Public helper: is the English in `en_field` machine-generated?

    Arabic-first content is the canonical case for this platform: when the
    admin only writes Arabic, the English side is produced by the engine and
    flagged here (`{en_field}_is_machine` in the registry) so a reviewer can
    tell generated English from human-written English.
    """
    has_en = bool(str(getattr(instance, en_field, "") or "").strip())
    return has_en and _registry_get(instance, en_field + "_is_machine")


# ---------------------------------------------------------------------------
# Bidirectional (Arabic-first) synchronisation.
#
# The platform stores Arabic and English side by side. Either side may be
# authored by a human; the other is produced by the engine and persisted. The
# helpers below fill "whichever side is blank" for scalar pairs and for the
# bilingual JSON columns, so Arabic-only content is fully readable in English.
# ---------------------------------------------------------------------------

def _en_registry_key(en_field: str) -> str:
    return f"{en_field}_is_machine"


def _has_text(value) -> bool:
    return bool(str(value or "").strip())


def _translate_list_items(items, source: str, target: str) -> list:
    """Translate a list of strings (or the string values inside dicts)."""
    out = []
    changed = False
    for item in items:
        if isinstance(item, str):
            if _has_text(item):
                translated = translate_text(item, source=source, target=target)
                if translated and translated != item:
                    out.append(translated)
                    changed = True
                    continue
            out.append(item)
        elif isinstance(item, dict):
            new_item, item_changed = mirror_bilingual_json(item, source=source, target=target)
            out.append(new_item)
            changed = changed or item_changed
        else:
            out.append(item)
    return out, changed


def mirror_bilingual_json(value, source: str = "ar", target: str = "en"):
    """Fill blank bilingual keys inside an inline JSON structure.

    Handles the shapes stored in a single JSON column, e.g.
    ``{"label": "...", "labelAr": "..."}``, ``{"question", "questionAr",
    "answer", "answerAr"}`` or lists of those. `target` decides which side is
    filled: ``"en"`` fills the bare key from the ``*Ar`` key, ``"ar"`` does the
    reverse.

    Returns ``(new_value, changed)``; `new_value` is a new object (the input is
    never mutated) and `changed` is True when at least one value was filled.
    """
    if isinstance(value, list):
        out = []
        changed = False
        for item in value:
            new_item, item_changed = mirror_bilingual_json(item, source, target)
            out.append(new_item)
            changed = changed or item_changed
        return out, changed

    if not isinstance(value, dict):
        return value, False

    out = dict(value)
    changed = False
    for key, raw in list(value.items()):
        if key.endswith("Ar") or key.endswith("_ar"):
            continue
        # Bilingual JSON columns use camelCase (`labelAr`) or snake_case
        # (`label_ar`) siblings; accept whichever exists.
        ar_key = None
        for candidate in (key + "Ar", key + "_ar"):
            if candidate in value:
                ar_key = candidate
                break
        if ar_key is None:
            # Nested containers still need mirroring.
            if isinstance(raw, (dict, list)):
                new_raw, raw_changed = mirror_bilingual_json(raw, source, target)
                if raw_changed:
                    out[key] = new_raw
                    changed = True
            continue

        plain = raw if isinstance(raw, str) else ""
        arabic = value.get(ar_key) if isinstance(value.get(ar_key), str) else ""

        if target == "en":
            if not _has_text(plain) and _has_text(arabic):
                translated = translate_text(arabic, source="ar", target="en")
                if _has_text(translated) and translated != arabic:
                    out[key] = translated
                    changed = True
        else:
            if not _has_text(arabic) and _has_text(plain):
                translated = translate_text(plain, source="en", target="ar")
                if _has_text(translated) and translated != plain:
                    out[ar_key] = translated
                    changed = True

    return out, changed


def _sync_json_column(instance, field_name: str, source: str, target: str) -> bool:
    """Mirror blank keys inside one inline-JSON column and persist the change."""
    current = getattr(instance, field_name, None)
    if not current:
        return False
    new_value, changed = mirror_bilingual_json(current, source=source, target=target)
    if not changed:
        return False
    setattr(instance, field_name, new_value)
    if getattr(instance, "pk", None):
        type(instance).objects.filter(pk=instance.pk).update(**{field_name: new_value})
    return True


def _sync_json_pair(instance, en_field: str, ar_field: str, source: str | None = None) -> bool:
    """Sync a `field` / `field_ar` pair of JSON list columns (both directions).

    `source` optionally pins the authored side (``"ar"`` for Arabic-first
    content) so only the derived side is generated.
    """
    en_value = getattr(instance, en_field, None) or []
    ar_value = getattr(instance, ar_field, None) or []
    db_updates = {}

    if not isinstance(en_value, list) or not isinstance(ar_value, list):
        return False

    fill_en = source in (None, "ar")
    fill_ar = source in (None, "en")

    if fill_en and not _list_has_text(en_value) and _list_has_text(ar_value):
        translated, changed = _translate_list_items(ar_value, "ar", "en")
        if changed:
            db_updates[en_field] = translated
            setattr(instance, en_field, translated)

    if fill_ar and _list_has_text(en_value) and not _list_has_text(ar_value):
        translated, changed = _translate_list_items(en_value, "en", "ar")
        if changed:
            db_updates[ar_field] = translated
            setattr(instance, ar_field, translated)

    # Both present: still mirror any blank bilingual keys inside dict items.
    if fill_en and en_value:
        new_en, changed_en = mirror_bilingual_json(en_value, "ar", "en")
        if changed_en:
            db_updates[en_field] = new_en
            setattr(instance, en_field, new_en)
    if fill_ar and ar_value:
        new_ar, changed_ar = mirror_bilingual_json(ar_value, "en", "ar")
        if changed_ar:
            db_updates[ar_field] = new_ar
            setattr(instance, ar_field, new_ar)

    if not db_updates:
        return False

    registry = dict(getattr(instance, MACHINE_FLAG_FIELD, None) or {})
    if en_field in db_updates:
        registry[_en_registry_key(en_field)] = True
    if ar_field in db_updates:
        registry[ar_field] = True
    setattr(instance, MACHINE_FLAG_FIELD, registry)
    db_updates[MACHINE_FLAG_FIELD] = registry
    if getattr(instance, "pk", None):
        type(instance).objects.filter(pk=instance.pk).update(**db_updates)
    return True


def sync_missing_translations(instance, force: bool = False, force_human: bool = False) -> dict:
    """Fill every blank language side on `instance` from the authored one.

    Arabic is the canonical source for this platform, but the engine is fully
    bidirectional: Arabic-only content gets English generated (and persisted,
    flagged machine) and English-only content still gets Arabic generated.

    Returns ``{"filled_en": [...], "filled_ar": [...]}`` with model field names.
    """
    from .models import TRANSLATABLE_FIELDS, TRANSLATABLE_JSON_FIELDS

    model_name = type(instance).__name__
    filled_en: list[str] = []
    filled_ar: list[str] = []

    # One batched provider request per direction instead of one per field.
    prefetch_translations(instance)

    for en_field, ar_field in TRANSLATABLE_FIELDS.get(model_name, []):
        en_value = str(getattr(instance, en_field, None) or "")
        ar_value = str(getattr(instance, ar_field, None) or "")
        if not en_value.strip() and not ar_value.strip():
            continue

        before_en = en_value
        before_ar = ar_value

        # persist_translation fills whichever side is blank (both directions)
        # and never overwrites authored text unless force/force_human is set.
        persist_translation(instance, en_field, ar_field, force=force, force_human=force_human)

        if not before_en.strip() and str(getattr(instance, en_field, "") or "").strip():
            filled_en.append(en_field)
        if not before_ar.strip() and str(getattr(instance, ar_field, "") or "").strip():
            filled_ar.append(ar_field)

    for json_field in TRANSLATABLE_JSON_FIELDS.get(model_name, []):
        if hasattr(instance, f"{json_field}_ar"):
            if _sync_json_pair(instance, json_field, f"{json_field}_ar"):
                if not (getattr(instance, json_field, None) in (None, [], {})):
                    filled_en.append(json_field)
                if not (getattr(instance, f"{json_field}_ar", None) in (None, [], {})):
                    filled_ar.append(f"{json_field}_ar")
        else:
            _sync_json_column(instance, json_field, "ar", "en")
            _sync_json_column(instance, json_field, "en", "ar")

    return {"filled_en": filled_en, "filled_ar": filled_ar}

