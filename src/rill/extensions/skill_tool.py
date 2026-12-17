"""Read-only access to the active skill catalog of one run."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rill.core.tool_meta import ToolMeta


def skill_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "name": "skills",
        "description": (
            "List or search all active skills, including those omitted from the prompt. "
            "Search matches all space-separated terms in names and descriptions. "
            "Read SKILL.md by exact name. Continue with next_offset until null."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "search", "read"]},
                "query": {"type": "string", "description": "Required for search.", "maxLength": 256},
                "name": {"type": "string", "description": "Required for read. Use a listed name."},
                "offset": {"type": "integer", "minimum": 0, "description": "Item or character offset."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20,
                          "description": "Page size for list/search. Default 10."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    }


class SkillIndex:
    """Share a metadata snapshot between the main agent and its team."""

    def __init__(self, entries: list[dict[str, str]]) -> None:
        self._entries = {e["name"]: e for e in entries}
        self._search = {
            name: (name.casefold(), item["description"].casefold())
            for name, item in self._entries.items()
        }

    def _matches(self, query: str) -> list[str]:
        query = query.casefold()
        terms = query.split()
        ranked = []
        for name, (key, description) in self._search.items():
            if all(t in key or t in description for t in terms):
                # Exact name, then most name hits, then alphabetical order.
                ranked.append((key != query, -sum(t in key for t in terms), key, name))
        return [row[-1] for row in sorted(ranked)]

    def _read(self, name: str, offset: int) -> dict[str, Any]:
        item = self._entries.get(name)
        if item is None:
            raise ValueError("Unknown or inactive skill. Use list or search.")
        path = Path(item["path"])
        try:
            if path.resolve(strict=True) != path or not path.is_file():
                raise ValueError("Skill file changed. Refresh the session.")
            with path.open(encoding="utf-8-sig", errors="replace") as stream:
                # Text offsets count Unicode characters, independent of UTF-8 byte length.
                skip = offset
                while skip:
                    chunk = stream.read(min(8192, skip))
                    if not chunk:
                        raise ValueError("Offset exceeds skill length.")
                    skip -= len(chunk)
                text = stream.read(6001)
        except (OSError, RuntimeError):
            raise ValueError("Skill file unavailable. Refresh the session.") from None
        return {"name": name, "source": item["source"], "path": str(path), "content": text[:6000],
                "next_offset": offset + 6000 if len(text) > 6000 else None}

    def lookup(self, args: dict[str, Any]) -> dict[str, Any]:
        action = args.get("action")
        offset = args.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        if action == "read":
            name = args.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("read requires a skill name")
            return self._read(name, offset)
        if action not in ("list", "search"):
            raise ValueError("action must be list, search or read")
        limit = args.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("limit must be an integer between 1 and 20")
        if action == "search":
            query = args.get("query")
            if not isinstance(query, str) or not query.strip() or len(query) > 256:
                raise ValueError("search requires 1 to 256 characters")
            names = self._matches(query.strip())
        else:
            names = list(self._entries)
        items = []
        for name in names[offset:offset + limit]:
            item = self._entries[name]
            items.append({"name": name, "source": item["source"], "description": item["description"][:200]})
        end = offset + len(items)
        return {"items": items, "total": len(names), "next_offset": end if end < len(names) else None}

    def handle(self, args: dict[str, Any], _turn: int) -> str:
        try:
            result = {"ok": True, **self.lookup(args)}
        except ValueError as exc:
            result = {"ok": False, "error": str(exc)}
        return json.dumps(result, ensure_ascii=False)


def skill_tool_meta() -> ToolMeta:
    return ToolMeta(name="skills", read_only=True)
