"""What the user asked a harness to do so far, taken from the event log."""

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select

from backend.shared.models import HarnessChat, HarnessEvent, HarnessVersion

from .schedule import date_text, local
from .toolbox import BASE_SPECS, CHAT_SPECS

MAX_REQUESTS = 200


@dataclass
class Request:
    """One message in a work chat and what came of it."""

    at: datetime  # in the user's time zone
    text: str
    conditions: list[dict] = field(default_factory=list)
    saved: list[str] = field(default_factory=list)

    def show(self, number: int) -> dict:
        shown = {"n": number, "when": f"{date_text(self.at.date())} {self.at:%H:%M}"}
        return shown | {
            "request": self.text[:500],
            "conditions": self.conditions[:3],
            "saved": self.saved[:3],
        }


async def requests(db, harness_id: uuid.UUID) -> list[Request]:
    """The newest requests of the user, over all versions.

    What a hook sent is not the user's, and a request that failed is usually just sent again.
    """
    rows = await db.scalars(
        select(HarnessEvent)
        .join(HarnessChat, HarnessChat.id == HarnessEvent.chat_id)
        .join(HarnessVersion, HarnessVersion.id == HarnessChat.version_id)
        .where(
            HarnessVersion.harness_id == harness_id,
            HarnessChat.mode == "work",
            HarnessEvent.kind.in_(("user_message", "tool_started", "file_saved", "run_failed")),
        )
        .order_by(HarnessEvent.id)
    )
    found: list[Request] = []
    current: dict[uuid.UUID, Request] = {}
    dropped: set[int] = set()
    for event in rows:
        if event.kind == "user_message" and event.data.get("hook"):
            current.pop(event.chat_id, None)
        elif event.kind == "user_message":
            made = Request(local(event.created_at), event.data["text"])
            current[event.chat_id] = made
            found.append(made)
        elif (request := current.get(event.chat_id)) is None:
            continue
        elif event.kind == "file_saved":
            request.saved.append(event.data["filename"])
        elif event.kind == "run_failed" or event.data["tool"] == "add_repeated_work":
            # Asking for automation is not itself repeated work.
            dropped.add(id(request))
        elif event.data["tool"] not in BASE_SPECS and event.data["tool"] not in CHAT_SPECS:
            request.conditions.append(event.data["arguments"])
    return [r for r in found if id(r) not in dropped][-MAX_REQUESTS:]
