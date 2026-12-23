"""Antigravity workspace Stop hook entrypoint (`python -m ag_init.review_hook`).

Reads the Stop event JSON payload on stdin, evaluates the shared review engine safely,
and always exits 0 with a valid JSON decision (`allow` or `continue`).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ag_init.review import handle_antigravity_stop_hook


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except (json.JSONDecodeError, OSError):
        print(json.dumps({"decision": "allow"}))
        return 0

    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list) and ws_paths:
        project_dir = Path(str(ws_paths[0]))
    else:
        project_dir = Path.cwd()

    try:
        decision = handle_antigravity_stop_hook(payload, project_dir)
    except Exception:
        decision = {"decision": "allow"}
    print(json.dumps(decision))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
