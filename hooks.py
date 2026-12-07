"""Resume pending-restart threads on behalf of verified Matrix requesters."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from mindroom.plugin_api import EVENT_BOT_READY, entity_directory, hook, is_human_user
from mindroom.thread_tags import parse_thread_tag_record, parse_thread_tag_state_key

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mindroom.plugin_api import AgentLifecycleContext, ManagedEntity, RoomStateEvent
    from mindroom.thread_tags import ThreadTagRecord

THREAD_TAGS_EVENT_TYPE = "com.mindroom.thread.tags"
PENDING_RESTART_TAGS = ("pending-restart", "restart-pending")
_ROOM_WORKERS = 3
_ROOM_TIMEOUT_SECONDS = 10
_ROOM_RETRY_TIMEOUT_SECONDS = 60
_NOTE_LIMIT = 200
type _SeenTag = tuple[str, RoomStateEvent, ThreadTagRecord]
type _Wake = tuple[str, _SeenTag]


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


async def _clear_restart_tag(ctx: AgentLifecycleContext, room_id: str, thread_id: str, seen: _SeenTag) -> bool:
    """Tombstone a tag at its canonical key, as MindRoom does, unless that key changed since the scan."""
    state_key, event, _ = seen
    failure_message = "Failed to clear restart tag after notification"
    try:
        canonical_key = json.dumps(parse_thread_tag_state_key(state_key), separators=(",", ":"))
        current = await ctx.query_room_state(room_id, THREAD_TAGS_EVENT_TYPE, state_key=canonical_key)
        # An empty/missing canonical key is expected when the scanned record lives under a noncanonical spelling.
        if current != event.content and (current or state_key == canonical_key):
            msg = "Could not re-read restart tag; keeping it"
            if current is not None:
                msg = "Restart tag changed since scan; leaving it"
            ctx.logger.info(msg, room_id=room_id, thread_id=thread_id)
            return True
        if await ctx.put_room_state(room_id, THREAD_TAGS_EVENT_TYPE, state_key=canonical_key, content={}):
            return True
    except Exception:
        ctx.logger.warning(failure_message, room_id=room_id, thread_id=thread_id, reason="exception", exc_info=True)
        return False
    ctx.logger.warning(failure_message, room_id=room_id, thread_id=thread_id, reason="false_result")
    return False


def _is_valid_requester(candidate: str, ctx: AgentLifecycleContext, entities: Mapping[str, ManagedEntity]) -> bool:
    """Accept only human or configured bot MXIDs, never managed entity IDs."""
    if not isinstance(candidate, str) or not candidate.startswith("@") or any(char.isspace() for char in candidate):
        return False
    localpart, _, domain = candidate.partition(":")
    if len(localpart) <= 1 or not domain or candidate in entities:
        return False
    return candidate in ctx.config.bot_accounts or is_human_user(candidate, ctx.config, ctx.runtime_paths)


def _target_user_id(agent: object, sender: str, entities: Mapping[str, ManagedEntity]) -> str | None:
    if isinstance(agent, str) and (agent := agent.strip()):
        for user_id, entity in entities.items():
            if entity.kind in ("agent", "team") and agent in (entity.name, user_id):
                return user_id
    entity = entities.get(sender)
    return sender if entity is not None and entity.kind in ("agent", "team") else None


async def _post_restart(
    ctx: AgentLifecycleContext, room_id: str, thread_id: str, wake: _Wake | None, entities: Mapping[str, ManagedEntity]
) -> str | None:
    if wake is None:
        return await ctx.send_message(
            room_id=room_id,
            thread_id=thread_id,
            text="🔄 Restart completed — the legacy restart tag had no verified Matrix requester to auto-resume.",
            trigger_dispatch=False,
            mentions=[],
            extra_content={"msgtype": "m.notice"},
        )
    tag, (_, event, record) = wake
    target = _target_user_id(record.data.get("agent"), event.sender, entities)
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
    )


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

    # Mirror MindRoom's room snapshot: valid records per parsed (thread, tag); any `{}` tombstone wins.
    records: dict[str, dict[str, _SeenTag]] = {}
    tombstones: set[tuple[str, str]] = set()
    for state_key, event in (tag_states or {}).items():
        pair = parse_thread_tag_state_key(state_key)
        if pair is None or pair[1] not in pending_tags or not isinstance(event.content, dict):
            continue
        thread_id, tag = pair
        if not event.content:
            tombstones.add(pair)
        elif (record := parse_thread_tag_record(tag, event.content)) is not None:
            records.setdefault(thread_id, {})[tag] = (state_key, event, record)

    notified = 0
    for thread_id, by_tag in records.items():
        wake: _Wake | None = None
        clearable = []
        for tag in pending_tags:
            seen = by_tag.get(tag)
            if seen is None or (thread_id, tag) in tombstones:
                continue
            _, event, record = seen
            managed = event.sender in entities
            if (managed or event.sender == record.set_by) and _is_valid_requester(record.set_by, ctx, entities):
                wake = wake or (tag, seen)
            elif not managed:
                ctx.logger.warning(
                    "Ignoring untrusted restart tag",
                    room_id=room_id,
                    thread_id=thread_id,
                    tag=tag,
                    sender=event.sender,
                )
                continue
            clearable.append(seen)
        if not clearable:
            continue
        try:
            event_id = await _post_restart(ctx, room_id, thread_id, wake, entities)
        except ValueError:
            ctx.logger.warning("Restart notification rejected", room_id=room_id, thread_id=thread_id, exc_info=True)
            continue
        if not event_id:
            ctx.logger.warning("Failed to notify thread", room_id=room_id, thread_id=thread_id)
            continue
        cleared = [await _clear_restart_tag(ctx, room_id, thread_id, seen) for seen in clearable]
        if all(cleared):
            ctx.logger.info("Notified pending-restart thread", room_id=room_id, thread_id=thread_id)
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
