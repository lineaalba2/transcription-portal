"""Realtids-SSE-broker (Server-Sent Events) med omedelbar policy_epoch-återkallelse."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any


@dataclass(eq=False)
class Subscriber:
    recording_id: str
    case_id: str
    user_id: str
    queue: asyncio.Queue[dict[str, Any] | None]


class RealtimeBroker:
    def __init__(self) -> None:
        self._by_recording: dict[str, set[Subscriber]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, recording_id: str, case_id: str, user_id: str) -> Subscriber:
        sub = Subscriber(
            recording_id=recording_id,
            case_id=case_id,
            user_id=user_id,
            queue=asyncio.Queue(maxsize=256),
        )
        self._by_recording.setdefault(recording_id, set()).add(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        subs = self._by_recording.get(sub.recording_id)
        if subs:
            subs.discard(sub)
            if not subs:
                self._by_recording.pop(sub.recording_id, None)

    def _put_nowait(self, sub: Subscriber, item: dict[str, Any] | None) -> None:
        try:
            sub.queue.put_nowait(item)
        except asyncio.QueueFull:
            # Tvinga klienten att göra gap-catchup vid kööverflödning
            try:
                sub.queue.get_nowait()
                sub.queue.put_nowait(item)
            except Exception:
                pass

    def publish_recording_event(self, recording_id: str, event_type: str, data: dict[str, Any], *, event_id: str | None = None) -> None:
        """Publicera händelse strikt EFTER DB-COMMIT till samtliga lyssnare i inspelningen."""
        payload = {"event": event_type, "id": event_id, "data": data}
        subs = list(self._by_recording.get(recording_id, ()))
        if not subs:
            return
        if self._loop and self._loop.is_running():
            for sub in subs:
                self._loop.call_soon_threadsafe(self._put_nowait, sub, payload)
        else:
            for sub in subs:
                self._put_nowait(sub, payload)

    def revoke_user_on_case(self, case_id: str, user_id: str) -> None:
        """SEC-D004: Stäng omedelbart alla aktiva SSE-strömmar för användaren i detta ärende."""
        to_close: list[Subscriber] = []
        for subs in self._by_recording.values():
            for sub in subs:
                if sub.case_id == case_id and sub.user_id == user_id:
                    to_close.append(sub)
        for sub in to_close:
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._put_nowait, sub, None)
            else:
                self._put_nowait(sub, None)

    def revoke_user_everywhere(self, user_id: str) -> None:
        to_close = [
            sub
            for subs in self._by_recording.values()
            for sub in subs
            if sub.user_id == user_id
        ]
        for sub in to_close:
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._put_nowait, sub, None)
            else:
                self._put_nowait(sub, None)


def format_sse(event_type: str, data: dict[str, Any], event_id: str | None = None) -> str:
    lines: list[str] = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_type}")
    lines.append("data: " + json.dumps(data, ensure_ascii=False))
    return "\n".join(lines) + "\n\n"
