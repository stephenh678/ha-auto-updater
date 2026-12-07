"""Pytest configuration.

This suite requires a real Home Assistant install and refuses to run without
one, on purpose.

Until 2.0.0 this file fabricated the whole ``homeassistant`` module tree out of
MagicMock whenever the real package was missing. The cost of that became
measurable: 191 tests passed for months against the stubs, and 19 of them
failed the moment they first met real Home Assistant, because two helpers had
mocked ``hass.config.path`` as single-argument while the real ``Config.path``
takes ``*args``. Stubs agree with whatever the test assumed, so they cannot
detect API drift — which is the main thing a custom integration's tests are
for. Failing loudly here is the fix.
"""
from __future__ import annotations

import sys

try:
    import homeassistant  # noqa: F401
    from homeassistant.const import __version__ as HA_VERSION
except ImportError as exc:  # pragma: no cover - environment problem, not a test
    raise RuntimeError(
        "Home Assistant is not installed in this interpreter, so these tests "
        "cannot verify anything about Home Assistant's API.\n\n"
        "Home Assistant 2026.3.0 and later require Python 3.14.2+. Create the "
        "environment with:\n"
        "    uv python install 3.14\n"
        "    uv venv --python 3.14 .venv\n"
        "    uv pip install --python .venv homeassistant pytest pytest-asyncio awesomeversion\n"
    ) from exc


def pytest_report_header(config) -> str:
    """Say which Home Assistant the suite actually ran against."""
    return (
        f"home assistant: {HA_VERSION} | "
        f"python: {sys.version.split()[0]}"
    )
