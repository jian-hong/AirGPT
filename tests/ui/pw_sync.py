"""Detect the Playwright Python SDK without colliding with tests/playwright/.

pytest puts the tests/ tree on sys.path. `import playwright` then binds the
local tests/playwright package (conftest, helpers) instead of the pip SDK.
Skip on playwright.sync_api so CI --ignore=tests/playwright still skips
when Chromium is not installed.
"""

from __future__ import annotations


def playwright_sync_api_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return False
    return True
