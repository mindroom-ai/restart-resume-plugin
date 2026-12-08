"""Resume pending-restart threads on behalf of verified Matrix requesters."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from mindroom.plugin_api import EVENT_BOT_READY, entity_directory, hook, is_human_user
from pydantic import BaseModel, ConfigDict, JsonValue, StringConstraints, ValidationError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mindroom.plugin_api import AgentLifecycleContext, ManagedEntity, RoomStateEvent

THREAD_TAGS_EVENT_TYPE = "com.mindroom.thread.tags"
PENDING_RESTART_TAGS = ("pending-restart", "restart-pending")
_ROOM_WORKERS = 3
_ROOM_TIMEOUT_SECONDS = 10
_ROOM_RETRY_TIMEOUT_SECONDS = 60
_NOTE_LIMIT = 200
_TAG_NAME = re.compile(r"[a-z0-9-]{1,50}")
type _SeenTag = tuple[str, RoomStateEvent, _TagRecord]


class _TagRecord(BaseModel):
    """Wire payload for one per-tag room state event."""

    model_config = ConfigDict(allow_inf_nan=False)

    set_by: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    set_at: datetime
    note: str | None = None
    data: dict[str, JsonValue] | None = None


def _parse_tag_key(state_key: str) -> tuple[str, str] | None:
    try:
        pair = json.loads(state_key)
    except (ValueError, RecursionError):
        return None
    if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(item, str) for item in pair):
        return None
    thread_id, tag = pair[0].strip(), pair[1].strip().lower()
    return (thread_id, tag) if thread_id and _TAG_NAME.fullmatch(tag) else None


def _valid_timestamp(value: JsonValue, *, utc: bool = False) -> bool:
    if not isinstance(value, str):
        return False
    try:
        timestamp = datetime.fromisoformat(value)
        if utc and timestamp.tzinfo is not None:
            timestamp.astimezone(UTC)
    except (ValueError, OverflowError):
        return False
    return True


def _valid_tag_data(tag: str, data: dict[str, JsonValue]) -> bool:
    """Reject malformed payloads when a custom restart setting uses a predefined tag."""
    if tag == "blocked" and "blocked_by" in data:
        blocked_by = data["blocked_by"]
        return isinstance(blocked_by, list) and all(isinstance(item, str) and item.strip() for item in blocked_by)
    if tag == "waiting" and "waiting_on" in data:
        waiting_on = data["waiting_on"]
        return isinstance(waiting_on, str) and bool(waiting_on.strip())
    if tag == "priority" and "level" in data:
        level = data["level"]
        return isinstance(level, str) and level.strip().lower() in ("high", "medium", "low")
    if tag == "due" and "deadline" in data:
        return _valid_timestamp(data["deadline"])
    if tag == "snoozed":
        return _valid_timestamp(data.get("until"), utc=True)
    return True


def _acquire_restart_claim(claim_path: Path) -> int | None:
    """Acquire startup claim without removing another worker's claim."""
    fd = os.open(str(claim_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _canonical_key(thread_id: str, tag: str) -> str:
    return json.dumps((thread_id, tag), separators=(",", ":"))


async def _clear_restart_tag(
    ctx: AgentLifecycleContext, room_id: str, thread_id: str, tag: str, seen: _SeenTag
) -> bool:
    """Tombstone an unchanged canonical tag or a noncanonical tag with no live canonical event."""
    state_key, event, _ = seen
    failure_message = "Failed to clear restart tag after notification"
    canonical_key = _canonical_key(thread_id, tag)
    try:
        current = await ctx.query_room_state(room_id, THREAD_TAGS_EVENT_TYPE, state_key=canonical_key)
        if state_key == canonical_key and current != event.content:
            msg = "Could not re-read restart tag; keeping it"
            if current is not None:
                msg = "Restart tag changed since scan; leaving it"
            ctx.logger.info(msg, room_id=room_id, thread_id=thread_id)
            return True
        # A separately authored canonical event is not ours to clear, even with identical content.
        if state_key != canonical_key and current:
            ctx.logger.info("Canonical restart tag already exists; keeping it", room_id=room_id, thread_id=thread_id)
            return True
        if await ctx.put_room_state(room_id, THREAD_TAGS_EVENT_TYPE, state_key=canonical_key, content={}):
            return True
    except Exception:
        ctx.logger.warning(failure_message, room_id=room_id, thread_id=thread_id, reason="exception", exc_info=True)
        return False
    ctx.logger.warning(failure_message, room_id=room_id, thread_id=thread_id, reason="false_result")
    return False


def _is_requester_candidate(candidate: str, ctx: AgentLifecycleContext, entities: Mapping[str, ManagedEntity]) -> bool:
    """Screen out obvious legacy values; send_message authoritatively validates the requester."""
    if not candidate.startswith("@") or len(candidate) <= 1 or candidate in entities:
        return False
    return candidate in ctx.config.bot_accounts or is_human_user(candidate, ctx.config, ctx.runtime_paths)


def _target_user_id(agent: object, sender: str, entities: Mapping[str, ManagedEntity]) -> str | None:
    if isinstance(agent, str) and (agent := agent.strip()):
        for user_id, entity in entities.items():
            if entity.kind in ("agent", "team") and agent in (entity.name, user_id):
                return user_id
    entity = entities.get(sender)
    return sender if entity is not None and entity.kind in ("agent", "team") else None


async def _send_wake(
    ctx: AgentLifecycleContext,
    room_id: str,
    thread_id: str,
    tag: str,
    record: _TagRecord,
    target: str | None,
    *,
    managed: bool,
) -> str | None:
    address = f"{target}, " if target else ""
    text = f"🔄 Restart completed — {address}this thread's `{tag}` changes are now live."
    if note := " ".join((record.note or "").split()):
        if len(note) > _NOTE_LIMIT:
            note = note[: _NOTE_LIMIT - 1] + "…"
        text += f"\n> {note}"
    return await ctx.send_message(
        room_id=room_id,
        text=text,
        thread_id=thread_id,
        trigger_dispatch=True,
        requester_id=record.set_by,
        mentions=[target] if target else [],
        # Managed state writes do not preserve the originating turn's capability denials.
        extra_content={"com.mindroom.turn_restrictions": {"denied": ["*"]}} if managed else None,
    )


async def _notify_thread(
    ctx: AgentLifecycleContext,
    room_id: str,
    thread_id: str,
    candidates: list[tuple[str, _SeenTag]],
    entities: Mapping[str, ManagedEntity],
) -> bool:
    """Try ordered candidates until one wake is sent, then clear only covered tags."""
    wake_for: tuple[str, str | None, bool] | None = None
    rejected: set[str] = set()
    clearable: dict[str, _SeenTag] = {}
    for tag, seen in candidates:
        _, event, record = seen
        managed = event.sender in entities
        requester = record.set_by
        route = None
        if (
            (managed or event.sender == requester)
            and requester not in rejected
            and _is_requester_candidate(requester, ctx, entities)
        ):
            target = _target_user_id((record.data or {}).get("agent"), event.sender, entities)
            route = (requester, target, managed)
            if wake_for is None:
                try:
                    event_id = await _send_wake(ctx, room_id, thread_id, tag, record, target, managed=managed)
                except ValueError:
                    # Core rejected this requester before sending. Only managed tags can fall back to legacy.
                    rejected.add(requester)
                    route = None
                else:
                    if not event_id:
                        ctx.logger.warning("Failed to notify thread", room_id=room_id, thread_id=thread_id)
                        return False
                    wake_for = route
        if route is None and not managed:
            ctx.logger.warning(
                "Ignoring untrusted restart tag", room_id=room_id, thread_id=thread_id, tag=tag, sender=event.sender
            )
        elif route is None or route == wake_for:
            clearable.setdefault(tag, seen)  # Clear each logical tag once.

    if not clearable:
        return False
    if wake_for is None:
        event_id = await ctx.send_message(
            room_id=room_id,
            thread_id=thread_id,
            text="🔄 Restart completed — the legacy restart tag had no verified Matrix requester to auto-resume.",
            trigger_dispatch=False,
            mentions=[],
            extra_content={"msgtype": "m.notice"},
        )
        if not event_id:
            ctx.logger.warning("Failed to notify thread", room_id=room_id, thread_id=thread_id)
            return False

    cleared = [await _clear_restart_tag(ctx, room_id, thread_id, tag, seen) for tag, seen in clearable.items()]
    if all(cleared):
        ctx.logger.info("Notified pending-restart thread", room_id=room_id, thread_id=thread_id)
        return True
    return False


async def _notify_room_threads(
    ctx: AgentLifecycleContext,
    room_id: str,
    entities: Mapping[str, ManagedEntity],
    pending_tags: tuple[str, ...],
    *,
    timeout_seconds: float,
) -> int | None:
    """Return the count of notified threads, or None if the initial read times out."""
    try:
        # Time out only discovery; don't interrupt a notice or its tag cleanup mid-room.
        async with asyncio.timeout(timeout_seconds):
            tag_states = await ctx.query_room_state_events(room_id, THREAD_TAGS_EVENT_TYPE)
    except TimeoutError:
        ctx.logger.warning(
            "Restart notice discovery timed out for room", room_id=room_id, timeout_seconds=timeout_seconds
        )
        return None
    except Exception:
        ctx.logger.warning("Failed to query room state", room_id=room_id, exc_info=True)
        return 0
    if not tag_states:
        return 0

    records: dict[str, dict[str, list[_SeenTag]]] = {}
    tombstones: set[tuple[str, str]] = set()
    for state_key, event in tag_states.items():
        pair = _parse_tag_key(state_key)
        if pair is None or pair[1] not in pending_tags or not isinstance(event.content, dict):
            continue
        if not event.content:
            tombstones.add(pair)
            continue
        thread_id, tag = pair
        # An occupied canonical slot shadows old live records even if its own record cannot wake.
        canonical_key = _canonical_key(thread_id, tag)
        if state_key != canonical_key and canonical_key in tag_states:
            continue
        try:
            record = _TagRecord.model_validate(event.content)
        except ValidationError:
            continue
        if _valid_tag_data(tag, record.data or {}):
            records.setdefault(thread_id, {}).setdefault(tag, []).append((state_key, event, record))

    notified = 0
    for thread_id, by_tag in records.items():
        candidates: list[tuple[str, _SeenTag]] = []
        for tag in pending_tags:
            if (thread_id, tag) not in tombstones:
                candidates.extend((tag, seen) for seen in by_tag.get(tag, ()))
        if await _notify_thread(ctx, room_id, thread_id, candidates, entities):
            notified += 1
    return notified


@hook(EVENT_BOT_READY, name="notify-after-restart", scope="service", priority=100, timeout_ms=300_000)
async def notify_after_restart(ctx: AgentLifecycleContext) -> None:
    """Scan rooms for pending-restart tagged threads and notify them."""
    if ctx.room_state_events_querier is None:
        ctx.logger.warning("No room state events querier — cannot scan for pending-restart threads")
        return

    claim_path = Path(ctx.state_root) / ".restart-claim"
    claim_fd = _acquire_restart_claim(claim_path)
    if claim_fd is None:
        return

    try:
        setting = ctx.settings.get("tag")
        custom_tag = setting.strip().lower() if isinstance(setting, str) else ""
        pending_tags = (custom_tag,) if custom_tag else PENDING_RESTART_TAGS
        entities = entity_directory(ctx.config, ctx.runtime_paths)

        async def scan_pass(rooms: tuple[str, ...], timeout_seconds: float) -> tuple[int, tuple[str, ...]]:
            # Share one iterator so each worker takes the next room as soon as it is free.
            room_ids = iter(rooms)
            timed_out: list[str] = []

            async def scan_rooms() -> int:
                notified = 0
                for room_id in room_ids:
                    try:
                        count = await _notify_room_threads(
                            ctx, room_id, entities, pending_tags, timeout_seconds=timeout_seconds
                        )
                    except Exception:
                        ctx.logger.warning("Failed to process restart notices for room", room_id=room_id, exc_info=True)
                        continue
                    if count is None:
                        timed_out.append(room_id)
                    else:
                        notified += count
                return notified

            async with asyncio.TaskGroup() as group:
                scans = [group.create_task(scan_rooms()) for _ in range(min(_ROOM_WORKERS, len(rooms)))]
            return sum(scan.result() for scan in scans), tuple(timed_out)

        notified, timed_out = await scan_pass(ctx.joined_room_ids, _ROOM_TIMEOUT_SECONDS)
        if timed_out:
            retried, _ = await scan_pass(timed_out, _ROOM_RETRY_TIMEOUT_SECONDS)
            notified += retried
        if notified:
            ctx.logger.info("Restart-notify complete", notified_count=notified)
    finally:
        os.close(claim_fd)
