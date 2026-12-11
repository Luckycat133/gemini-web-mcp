"""Local JSON prompt template storage used by the compact skill server."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


class PromptStore:
    """Simple prompt storage manager backed by a JSON file."""

    def __init__(self, file_path: Path, *, ensure_dir: Callable[[], None] | None = None):
        self.file_path = file_path
        self._ensure_dir = ensure_dir
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        """Load prompts from file."""
        if self.file_path.exists():
            try:
                with open(self.file_path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                    self._data = data.get("prompts", {})
            except (json.JSONDecodeError, OSError) as exc:
                logger.error(f"Failed to load prompts: {exc}")
                self._data = {}

    def _save(self) -> None:
        """Save prompts to file."""
        if self._ensure_dir is not None:
            self._ensure_dir()
        else:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.file_path, "w", encoding="utf-8") as handle:
                json.dump(
                    {"version": "1.0", "prompts": self._data},
                    handle,
                    ensure_ascii=False,
                    indent=2,
                )
        except OSError as exc:
            logger.error(f"Failed to save prompts: {exc}")

    def list_all(self) -> list[dict[str, Any]]:
        """List all prompts sorted by case-insensitive name."""
        return sorted(self._data.values(), key=lambda item: item.get("name", "").lower())

    def get_by_name(self, name: str) -> Optional[dict[str, Any]]:
        """Get prompt by case-insensitive name."""
        needle = name.lower()
        for item in self._data.values():
            if item.get("name", "").lower() == needle:
                return item
        return None

    def create(self, name: str, content: str, category: str = "general") -> str:
        """Create or overwrite a named prompt."""
        prompt_id = name.lower().replace(" ", "_")
        self._data[prompt_id] = {
            "id": prompt_id,
            "name": name,
            "content": content,
            "category": category,
        }
        self._save()
        return prompt_id

    def delete(self, name: str) -> bool:
        """Delete prompt by name."""
        prompt = self.get_by_name(name)
        if prompt:
            del self._data[prompt["id"]]
            self._save()
            return True
        return False
