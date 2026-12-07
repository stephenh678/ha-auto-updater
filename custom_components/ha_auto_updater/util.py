"""Small shared helpers for HA Auto Updater."""
from __future__ import annotations

MAX_ERROR_LENGTH = 200

# Home Assistant raises these with a translation key and no message of their
# own, so str(exc) is empty and the class name says nothing useful. The
# Marketplace (HACS, from HA 2026.11) is the main source of them.
_TRANSLATED_REASONS = {
    "warning_not_accepted": (
        "the Marketplace risk notice has not been accepted — open "
        "Settings → Marketplace and accept it once"
    ),
    "version_already_installed": "that version is already installed",
    "github_rate_limited": "GitHub rate-limited the download",
    "invalid_version": "not a valid version reference",
}


def entity_title(state) -> str:
    """Best display name for an update entity.

    ``title`` is optional on ``UpdateEntity``: the Supervisor sets it for
    apps (add-ons), but the Marketplace and most device-firmware integrations never
    do, leaving only the entity's name. Falling straight back to the entity id
    turned every custom-integration update into a raw
    ``update.something_update`` in notifications, history and the digest, so
    try the friendly name in between.
    """
    attrs = state.attributes
    return attrs.get("title") or attrs.get("friendly_name") or state.entity_id


def describe_error(exc: BaseException) -> str:
    """One-line reason for a failed install, short enough for a notification.

    The exception text is the only explanation the user ever gets, so keep it
    readable: prefer a translated key's plain-English meaning, collapse
    whitespace, trim runaway tracebacks-as-messages, and name the class when
    the exception carries nothing else (a bare ``TimeoutError`` would otherwise
    render as an empty string).
    """
    if isinstance(exc, TimeoutError):
        return "timed out"

    key = getattr(exc, "translation_key", None)
    if key:
        if key in _TRANSLATED_REASONS:
            return _TRANSLATED_REASONS[key]
        placeholders = getattr(exc, "translation_placeholders", None) or {}
        if detail := placeholders.get("error"):
            return _trim(str(detail))
        return key.replace("_", " ")

    return _trim(str(exc)) or type(exc).__name__


def _trim(text: str) -> str:
    """Collapse whitespace and cap the length for a notification row."""
    text = " ".join(text.split())
    if len(text) <= MAX_ERROR_LENGTH:
        return text
    return text[: MAX_ERROR_LENGTH - 1] + "…"
