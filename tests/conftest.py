"""Pytest configuration, environment hooks, and driver compatibility for daily-streak-tool."""

from __future__ import annotations

import os
from pathlib import Path


def _ensure_compatible_playwright_driver() -> None:
    """Ensure Playwright uses a compatible Node.js driver.

    Debian/Kali GNU/Linux packages 'python3-playwright' (1.55+) but leaves
    'node-playwright' at 1.38, causing protocol incompatibilities (KeyError
    on 'deviceDescriptors' / 'options') that hang Playwright connection dispatch.
    If the system driver is active, redirect to a compatible bundled driver
    if available in the local virtualenv.
    """
    try:
        import playwright._impl._driver as pwdriver
        node_path, cli_path = pwdriver.compute_driver_executable()
        if cli_path == "/usr/share/nodejs/playwright/cli.js":
            candidate_dirs = [
                Path(__file__).resolve().parent.parent / ".venv",
                Path(os.environ.get("VIRTUAL_ENV", "")),
            ]
            for cdir in candidate_dirs:
                if not cdir or not cdir.exists():
                    continue
                driver_dir = next(cdir.glob("lib/python*/site-packages/playwright/driver"), None)
                if driver_dir and (driver_dir / "package" / "cli.js").exists():
                    node_bin = driver_dir / "node"
                    if not node_bin.exists():
                        node_bin = Path(node_path)
                    target_cli = driver_dir / "package" / "cli.js"
                    pwdriver.compute_driver_executable = lambda: (str(node_bin), str(target_cli))
                    break
    except Exception:
        pass


_ensure_compatible_playwright_driver()
