from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_VERSION_RE = re.compile(r"^\s*<!--\s*version:\s*([^\s>]+)\s*-->\s*\n?", re.IGNORECASE)

PROMPT_NAMES: frozenset[str] = frozenset(
    {
        "editorial_select",
        "editorial_reconcile",
        "editorial_write",
        "translate_content",
        "translate_title",
    }
)


def default_prompts_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "prompts"


@dataclass(frozen=True)
class LoadedPrompt:
    name: str
    version: str
    content: str


class PromptLoader:
    def __init__(self, prompts_dir: Path | None = None) -> None:
        self.prompts_dir = prompts_dir or default_prompts_dir()
        self._cache: dict[str, tuple[int, LoadedPrompt]] = {}

    def get(self, name: str) -> LoadedPrompt:
        if name not in PROMPT_NAMES:
            raise ValueError(f"Unknown prompt name: {name}")
        path = self.prompts_dir / f"{name}.md"
        mtime_ns = path.stat().st_mtime_ns
        cached = self._cache.get(name)
        if cached and cached[0] == mtime_ns:
            return cached[1]
        raw = path.read_text(encoding="utf-8")
        match = _VERSION_RE.match(raw)
        version = match.group(1) if match else "v1"
        body = (raw[match.end() :] if match else raw).replace("\r\n", "\n").strip()
        loaded = LoadedPrompt(name=name, version=version, content=body)
        self._cache[name] = (mtime_ns, loaded)
        return loaded
