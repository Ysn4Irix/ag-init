"""Sync bundled templates/agents_template with the official vudovn/ag-kit GitHub repo."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ag_init.runner import get_bundled_agents_dir, sync_bundled_agents_template  # noqa: E402


def main() -> int:
    """Download official vudovn/ag-kit main .agents/ tree into bundled templates."""
    count = sync_bundled_agents_template()
    if count <= 0:
        print("Failed to sync bundled agents_template from github.com/vudovn/ag-kit", file=sys.stderr)
        return 1

    version_file = get_bundled_agents_dir() / "VERSION"
    version = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else "unknown"
    print(f"Synced {count} files into templates/agents_template (upstream VERSION: {version})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
