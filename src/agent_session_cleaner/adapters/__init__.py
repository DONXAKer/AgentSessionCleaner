from pathlib import Path

from .base import Adapter
from .catalog import DATABASES, FILES, Catalog
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .gemini import GeminiAdapter
from .kimi import KimiAdapter

WRITABLE = {a.name: a for a in (KimiAdapter, CodexAdapter, ClaudeAdapter, GeminiAdapter)}
NAMES = [*WRITABLE, *FILES, *DATABASES]


def build_adapters(overrides: dict[str, Path] | None = None, disabled=()) -> list[Adapter]:
    roots = overrides or {}
    return [
        WRITABLE[name](roots.get(name)) if name in WRITABLE else Catalog(name, roots.get(name))
        for name in NAMES
        if name not in disabled
    ]
