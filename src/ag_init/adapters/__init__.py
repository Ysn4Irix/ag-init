"""Runtime adapter registry for Antigravity, Gemini CLI, and OpenAI Codex."""

from ag_init.adapters.antigravity import AntigravityAdapter
from ag_init.adapters.base import RuntimeAdapter, RuntimeProjection, parse_frontmatter
from ag_init.adapters.codex import (
    CODEX_RUNTIME_END,
    CODEX_RUNTIME_START,
    LEGACY_CODEX_END,
    LEGACY_CODEX_START,
    CodexAdapter,
)
from ag_init.adapters.gemini import GEMINI_RUNTIME_END, GEMINI_RUNTIME_START, GeminiAdapter

ADAPTERS = {
    "antigravity": AntigravityAdapter(),
    "gemini": GeminiAdapter(),
    "codex": CodexAdapter(),
}


def get_adapter(runtime: str) -> RuntimeAdapter:
    return ADAPTERS[runtime]


__all__ = [
    "ADAPTERS",
    "CODEX_RUNTIME_END",
    "CODEX_RUNTIME_START",
    "GEMINI_RUNTIME_END",
    "GEMINI_RUNTIME_START",
    "LEGACY_CODEX_END",
    "LEGACY_CODEX_START",
    "AntigravityAdapter",
    "CodexAdapter",
    "GeminiAdapter",
    "RuntimeAdapter",
    "RuntimeProjection",
    "get_adapter",
    "parse_frontmatter",
]
