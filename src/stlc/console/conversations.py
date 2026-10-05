"""Saved conversations for the console's history (the sidebar's Recents).

One JSON file per conversation under ``runs/_console/conversations/``, owned by the signed-in
login that started it: a user only ever lists or opens their own. A turn is stored after it
succeeds (the user's text, redacted, and the reply with its cards), so a reopened conversation
renders as it was. This is the display history; the hash-chained chat audit log next to it
stays the record. Deleting a conversation removes it from the history only: the audit log is
append-only and is kept, with the deletion recorded in it.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CHAT_ID = re.compile(r"^chat-[0-9a-f]{12}$")
TITLE_MAX = 80


class NotYours(PermissionError):
    pass


def new_id() -> str:
    return "chat-" + secrets.token_hex(6)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def title_from(text: str) -> str:
    t = re.sub(r"\s+", " ", text).strip()
    return t if len(t) <= TITLE_MAX else t[: TITLE_MAX - 1].rstrip() + "…"


class ConversationStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def _path(self, sid: str) -> Path:
        if not CHAT_ID.match(sid or ""):
            raise ValueError("not a conversation id")
        return self.root / f"{sid}.json"

    def _read(self, sid: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._path(sid).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def get(self, sid: str, owner: str) -> dict[str, Any] | None:
        """The conversation, or None if there is none; NotYours if someone else owns it."""
        conv = self._read(sid)
        if conv is not None and conv.get("owner") != owner:
            raise NotYours(sid)
        return conv

    def append(
        self, sid: str, owner: str, user: str, reply: dict[str, Any], title: str | None = None
    ) -> dict[str, Any]:
        conv = self.get(sid, owner) or {
            "id": sid,
            "owner": owner,
            "title": title_from(user),
            "created": _now(),
            "turns": [],
        }
        if title and not conv["turns"]:
            conv["title"] = title_from(title)
        conv["turns"].append({"at": _now(), "user": user, "reply": reply})
        conv["updated"] = _now()
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(sid)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(conv, default=str), encoding="utf-8")
        os.replace(tmp, path)  # never a half-written conversation
        return conv

    def delete(self, sid: str, owner: str) -> dict[str, Any] | None:
        """Remove the owner's conversation from the history; returns what was removed."""
        conv = self.get(sid, owner)
        if conv is not None:
            self._path(sid).unlink(missing_ok=True)
        return conv

    def list(self, owner: str, limit: int = 100) -> list[dict[str, Any]]:
        out = []
        for p in self.root.glob("chat-*.json"):
            conv = self._read(p.stem)
            if conv and conv.get("owner") == owner:
                out.append(
                    {
                        "id": conv["id"],
                        "title": conv.get("title", ""),
                        "updated": conv.get("updated", conv.get("created", "")),
                        "turns": len(conv.get("turns", [])),
                    }
                )
        return sorted(out, key=lambda c: c["updated"], reverse=True)[:limit]
