"""Behavior tests for restart-resume plugin."""

from __future__ import annotations

import asyncio
import fcntl
import json
import sys
from importlib import util
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import nio
import pytest
from mindroom.agent_reply_membership import AgentReplyMembershipIndex
from mindroom.config.matrix import MindRoomUserConfig
from mindroom.config.runtime import validate_config_with_runtime
from mindroom.constants import EXACT_MENTIONS_KEY, ORIGINAL_SENDER_KEY, TURN_RESTRICTIONS_KEY, resolve_runtime_paths
from mindroom.entity_resolution import current_entity_id, persist_offline_entity_accounts
from mindroom.hooks.decorators import get_hook_metadata
from mindroom.hooks.sender import build_hook_message_sender
from mindroom.ingress_validation import IngressValidator, IngressValidatorDeps
from mindroom.matrix.identity import managed_account_key
from mindroom.matrix.state import update_matrix_state
from mindroom.plugin_api import EVENT_BOT_READY, AgentLifecycleContext, RoomStateEvent
from mindroom.turn_policy import TurnPolicy, TurnPolicyDeps

ROOM = "!room:localhost"
THREAD = "$pending"
PRIMARY = "pending-restart"
SECONDARY = "restart-pending"
NONCANONICAL_KEY = json.dumps([THREAD, PRIMARY])
ALICE = "@alice:localhost"
BOB = "@bob:localhost"
CODE = "@mindroom_code:localhost"
OTHER = "@mindroom_other:localhost"
TEAM = "@mindroom_squad:localhost"
ROUTER = "@mindroom_router:localhost"
BOT = "@builder:localhost"
RETIRED = "@former_builder:localhost"
INTERNAL = "@mindroom_user:localhost"
EVENT_TYPE = "com.mindroom.thread.tags"


def _load_hooks_module() -> ModuleType:
    hooks_path = Path(__file__).resolve().parents[1] / "hooks.py"
    module_name = "mindroom_test_restart_resume_hooks"
    spec = util.spec_from_file_location(module_name, hooks_path)
    assert spec is not None
    assert spec.loader is not None
    module = util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


hooks = _load_hooks_module()


def _tag_key(thread_id: str = THREAD, tag: str = PRIMARY) -> str:
    return json.dumps([thread_id, tag], separators=(",", ":"))


def _tag_event(
    tag: str = PRIMARY,
    thread_id: str = THREAD,
    *,
    state_key: str | None = None,
    sender: str = CODE,
    set_by: str = ALICE,
    **fields: object,
) -> RoomStateEvent:
    record = {"set_by": set_by, "set_at": "2026-11-19T00:00:00Z", **fields}
    return RoomStateEvent(EVENT_TYPE, state_key or _tag_key(thread_id, tag), sender, record)


@pytest.fixture
def runtime(tmp_path: Path):
    paths = resolve_runtime_paths(
        config_path=tmp_path / "config.yaml",
        process_env={"MATRIX_HOMESERVER": "http://localhost:8008", "MINDROOM_NAMESPACE": ""},
    )
    config = validate_config_with_runtime(
        {
            "models": {"default": {"provider": "openai", "id": "test-model"}},
            "agents": {
                "code": {
                    "display_name": "Code",
                    "access": {"users": [ALICE], "current_room_members": False, "members_of_rooms": []},
                },
                "other": {"display_name": "Other"},
            },
            "teams": {"squad": {"display_name": "Squad", "role": "Test team", "agents": ["code", "other"]}},
            "bot_accounts": [BOT],
        },
        paths,
    )
    persist_offline_entity_accounts(config, paths)
    return config, paths


@pytest.fixture
def make_context(tmp_path: Path, runtime):
    config, paths = runtime

    def make(*events: RoomStateEvent, **overrides: object) -> SimpleNamespace:
        states = {event.state_key: event for event in events}

        def read_content(_room_id: str, _type: str, *, state_key: str) -> dict[str, object] | None:
            event = states.get(state_key)
            return event.content if event else None

        return SimpleNamespace(
            **{
                "config": config,
                "runtime_paths": paths,
                "state_root": tmp_path,
                "settings": {},
                "joined_room_ids": (ROOM,),
                "room_state_events_querier": object(),
                "query_room_state_events": AsyncMock(return_value=states),
                "query_room_state": AsyncMock(side_effect=read_content),
                "send_message": AsyncMock(return_value="$restart-notice"),
                "put_room_state": AsyncMock(return_value=True),
                "logger": MagicMock(),
                **overrides,
            },
        )

    return make


@pytest.fixture
def make_real_context(runtime):
    config, paths = runtime

    def make(*events: RoomStateEvent, message_sender) -> AgentLifecycleContext:
        contents = {event.state_key: event.content for event in events}
        return AgentLifecycleContext(
            EVENT_BOT_READY,
            config,
            paths,
            "restart",
            plugin_name="restart-notify",
            entity_name="router",
            entity_type="router",
            rooms=(ROOM,),
            joined_room_ids=(ROOM,),
            matrix_user_id=ROUTER,
            room_state_events_querier=AsyncMock(return_value={event.state_key: event for event in events}),
            room_state_querier=AsyncMock(side_effect=lambda _room, _type, key: contents.get(key)),
            room_state_putter=AsyncMock(return_value=True),
            message_sender=message_sender,
            logger=MagicMock(),
        )

    return make


@pytest.fixture(params=["@alice:bad!host", RETIRED, INTERNAL])
def rejected_requester(request, runtime) -> str:
    config, paths = runtime
    if request.param == RETIRED:
        update_matrix_state(
            paths,
            lambda state: state.add_account(managed_account_key("retired"), "former_builder", None, domain="localhost"),
        )
    elif request.param == INTERNAL:
        config.mindroom_user = MindRoomUserConfig()
        persist_offline_entity_accounts(config, paths)
        config.bot_accounts = [INTERNAL]
    return request.param


def _clear_call(tag: str = PRIMARY):
    return call(ROOM, EVENT_TYPE, state_key=_tag_key(tag=tag), content={})


def test_hook_metadata_is_service_scoped() -> None:
    metadata = get_hook_metadata(hooks.notify_after_restart)

    assert metadata is not None
    assert metadata.event_name == EVENT_BOT_READY
    assert metadata.hook_name == "notify-after-restart"
    assert metadata.scope == "service"
    assert metadata.agents is None
    assert metadata.priority == 100
    assert metadata.timeout_ms == 300_000


@pytest.mark.asyncio
async def test_agent_vouches_for_wake_targeting_itself_and_quotes_note(make_context) -> None:
    ctx = make_context(_tag_event(note=f"  Check\n\t@other:localhost  {'x' * 200}\t"))

    await hooks.notify_after_restart(ctx)

    ctx.query_room_state_events.assert_awaited_once_with(ROOM, EVENT_TYPE)
    ctx.send_message.assert_awaited_once_with(
        room_id=ROOM,
        text=f"🔄 Restart completed — {CODE}, this thread's `pending-restart` changes are now live."
        f"\n> Check @other:localhost {'x' * 176}…",
        thread_id=THREAD,
        trigger_dispatch=True,
        requester_id=ALICE,
        mentions=[CODE],
        extra_content={TURN_RESTRICTIONS_KEY: {"denied": ["*"]}},
    )
    assert ctx.put_room_state.await_args_list == [_clear_call()]


@pytest.mark.parametrize(
    ("sender", "agent", "target"),
    [
        (CODE, " other ", OTHER),
        (CODE, OTHER, OTHER),
        (CODE, "squad", TEAM),
        (CODE, "router", CODE),
        (CODE, ROUTER, CODE),
        (CODE, "unknown", CODE),
        (CODE, ["other"], CODE),
        (ROUTER, "unknown", None),
        (ALICE, "unknown", None),
        (ALICE, "other", OTHER),
    ],
)
@pytest.mark.asyncio
async def test_wake_uses_requested_agent_or_team_then_tagging_agent(make_context, sender, agent, target) -> None:
    ctx = make_context(_tag_event(sender=sender, data={"agent": agent}, note=" \t "))

    await hooks.notify_after_restart(ctx)

    address = f"{target}, " if target is not None else ""
    ctx.send_message.assert_awaited_once_with(
        room_id=ROOM,
        text=f"🔄 Restart completed — {address}this thread's `pending-restart` changes are now live.",
        thread_id=THREAD,
        trigger_dispatch=True,
        requester_id=ALICE,
        mentions=[target] if target is not None else [],
        extra_content={TURN_RESTRICTIONS_KEY: {"denied": ["*"]}} if sender != ALICE else None,
    )


@pytest.mark.asyncio
async def test_configured_bot_can_self_vouch(make_context) -> None:
    ctx = make_context(_tag_event(sender=BOT, set_by=BOT))

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    assert ctx.send_message.await_args.kwargs["requester_id"] == BOT
    assert ctx.send_message.await_args.kwargs["mentions"] == []


@pytest.mark.asyncio
async def test_untrusted_tag_warns_without_sending_or_clearing(make_context) -> None:
    ctx = make_context(_tag_event(sender=BOB, set_by=ALICE))

    await hooks.notify_after_restart(ctx)

    ctx.logger.warning.assert_called_once()
    assert ctx.logger.warning.call_args.kwargs["sender"] == BOB
    ctx.send_message.assert_not_awaited()
    ctx.put_room_state.assert_not_awaited()


@pytest.mark.parametrize("set_by", ["code", CODE])
@pytest.mark.asyncio
async def test_legacy_managed_tag_posts_one_non_waking_notice_and_clears(make_context, set_by) -> None:
    ctx = make_context(
        _tag_event(set_by=set_by),
        _tag_event(SECONDARY, set_by=set_by),
        _tag_event("keep-me"),
    )

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    notice = ctx.send_message.await_args.kwargs
    assert "no verified Matrix requester" in notice["text"]
    assert {key: value for key, value in notice.items() if key != "text"} == {
        "room_id": ROOM,
        "thread_id": THREAD,
        "trigger_dispatch": False,
        "mentions": [],
        "extra_content": {"msgtype": "m.notice"},
    }
    assert ctx.put_room_state.await_args_list == [_clear_call(), _clear_call(SECONDARY)]


@pytest.mark.parametrize(
    ("primary_sender", "primary_requester", "waking_tag", "cleared_tags"),
    [
        ("@mallory:localhost", ALICE, SECONDARY, [SECONDARY]),
        (CODE, "code", SECONDARY, [PRIMARY, SECONDARY]),
        (CODE, BOB, PRIMARY, [PRIMARY, SECONDARY]),
    ],
)
@pytest.mark.asyncio
async def test_first_vouched_alias_wins_and_only_trusted_aliases_clear(
    make_context,
    primary_sender,
    primary_requester,
    waking_tag,
    cleared_tags,
) -> None:
    ctx = make_context(
        _tag_event(SECONDARY, sender=OTHER, set_by=BOB, data={"agent": "code"}),
        _tag_event(sender=primary_sender, set_by=primary_requester),
        _tag_event("keep-me"),
    )

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    wake = ctx.send_message.await_args.kwargs
    assert f"`{waking_tag}`" in wake["text"]
    assert wake["mentions"] == [CODE]
    assert wake["requester_id"] == BOB
    assert ctx.put_room_state.await_args_list == [_clear_call(tag) for tag in cleared_tags]
    assert ctx.logger.warning.call_count == (primary_sender != CODE)


@pytest.mark.parametrize(
    ("other_sender", "other_requester", "other_target"),
    [(CODE, BOB, "code"), (CODE, ALICE, "other"), (ALICE, ALICE, "code")],
)
@pytest.mark.asyncio
async def test_wake_does_not_clear_alias_with_different_requester_target_or_restrictions(
    make_context, other_sender, other_requester, other_target
) -> None:
    ctx = make_context(
        _tag_event(SECONDARY, sender=other_sender, set_by=other_requester, data={"agent": other_target}), _tag_event()
    )

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    assert ctx.send_message.await_args.kwargs["requester_id"] == ALICE
    assert ctx.send_message.await_args.kwargs["mentions"] == [CODE]
    assert ctx.put_room_state.await_args_list == [_clear_call()]


@pytest.mark.parametrize("has_fallback", [False, True])
@pytest.mark.asyncio
async def test_managed_requester_rejected_by_core_is_legacy(
    make_real_context, rejected_requester, has_fallback
) -> None:
    sender = AsyncMock(return_value="$restart-notice")
    tags = [_tag_event(set_by=rejected_requester)]
    if has_fallback:
        tags.append(_tag_event(SECONDARY, sender=OTHER))
    ctx = make_real_context(*tags, message_sender=sender)

    await hooks.notify_after_restart(ctx)

    sender.assert_awaited_once()  # The rejected request never makes it to the actual sender.
    _, text, _, _, content = sender.await_args.args
    assert sender.await_args.kwargs["trigger_dispatch"] is has_fallback
    assert sender.await_args.kwargs["mentions"] == ([OTHER] if has_fallback else [])
    if has_fallback:
        assert f"`{SECONDARY}`" in text
        assert content[ORIGINAL_SENDER_KEY] == ALICE
    else:
        assert "no verified Matrix requester" in text
        assert content["msgtype"] == "m.notice"
        assert ORIGINAL_SENDER_KEY not in content
    expected_keys = [call(ROOM, EVENT_TYPE, tag.state_key, {}) for tag in tags]
    assert ctx.room_state_putter.await_args_list == expected_keys


@pytest.mark.parametrize("has_fallback", [False, True])
@pytest.mark.asyncio
async def test_self_vouched_requester_rejected_by_core_fails_closed(
    make_real_context, rejected_requester, has_fallback
) -> None:
    sender = AsyncMock(return_value="$restart-notice")
    tags = [_tag_event(sender=rejected_requester, set_by=rejected_requester)]
    if has_fallback:
        tags.append(_tag_event(SECONDARY, sender=OTHER))
    ctx = make_real_context(*tags, message_sender=sender)

    await hooks.notify_after_restart(ctx)

    if has_fallback:
        sender.assert_awaited_once()
        assert sender.await_args.args[4][ORIGINAL_SENDER_KEY] == ALICE
        assert ctx.room_state_putter.await_args_list == [call(ROOM, EVENT_TYPE, _tag_key(tag=SECONDARY), {})]
    else:
        sender.assert_not_awaited()
        ctx.room_state_putter.assert_not_awaited()
    ctx.logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_live_canonical_tag_ignores_spoofed_noncanonical_duplicate(make_context) -> None:
    ctx = make_context(_tag_event(), _tag_event(state_key=NONCANONICAL_KEY, sender=BOB))

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    assert ctx.send_message.await_args.kwargs["mentions"] == [CODE]
    assert ctx.put_room_state.await_args_list == [_clear_call()]
    ctx.logger.warning.assert_not_called()


@pytest.mark.parametrize(
    "canonical",
    [
        pytest.param(_tag_event(sender=BOB), id="untrusted"),
        pytest.param(RoomStateEvent(EVENT_TYPE, _tag_key(), CODE, {}), id="tombstone"),
        pytest.param(RoomStateEvent(EVENT_TYPE, _tag_key(), CODE, {"set_by": ALICE}), id="malformed"),
    ],
)
@pytest.mark.asyncio
async def test_occupied_canonical_slot_blocks_noncanonical_wake(make_context, canonical) -> None:
    ctx = make_context(_tag_event(state_key=NONCANONICAL_KEY), canonical)

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_not_awaited()
    ctx.put_room_state.assert_not_awaited()
    assert ctx.logger.warning.call_count == (canonical.sender == BOB)


@pytest.mark.asyncio
async def test_canonical_legacy_tag_posts_notice_instead_of_noncanonical_wake(make_context) -> None:
    ctx = make_context(_tag_event(state_key=NONCANONICAL_KEY), _tag_event(set_by="code"))

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    assert ctx.send_message.await_args.kwargs["trigger_dispatch"] is False
    assert ctx.put_room_state.await_args_list == [_clear_call()]


@pytest.mark.asyncio
async def test_legacy_notice_does_not_clear_spoofed_alias(make_context) -> None:
    ctx = make_context(_tag_event(sender=BOB), _tag_event(SECONDARY, set_by="code"))

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    assert ctx.send_message.await_args.kwargs["trigger_dispatch"] is False
    assert ctx.put_room_state.await_args_list == [_clear_call(SECONDARY)]


@pytest.mark.parametrize(("canonical", "same_content"), [(True, False), (False, False), (False, True)])
@pytest.mark.asyncio
async def test_fresh_canonical_re_tag_is_not_erased_by_cleanup(make_context, canonical, same_content) -> None:
    state_key = _tag_key() if canonical else NONCANONICAL_KEY
    scanned = _tag_event(state_key=state_key)
    fresh = scanned.content if same_content else {**scanned.content, "set_at": "2026-11-19T00:05:00Z"}
    ctx = make_context(scanned, query_room_state=AsyncMock(return_value=fresh))

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    ctx.query_room_state.assert_awaited_once_with(ROOM, EVENT_TYPE, state_key=_tag_key())
    ctx.put_room_state.assert_not_awaited()
    ctx.logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_unreadable_canonical_tag_is_kept_with_distinct_log(make_context) -> None:
    ctx = make_context(_tag_event(), query_room_state=AsyncMock(return_value=None))

    await hooks.notify_after_restart(ctx)

    ctx.put_room_state.assert_not_awaited()
    ctx.logger.info.assert_any_call("Could not re-read restart tag; keeping it", room_id=ROOM, thread_id=THREAD)


@pytest.mark.asyncio
async def test_noncanonical_record_is_tombstoned_at_canonical_key(make_context) -> None:
    ctx = make_context(_tag_event(state_key=NONCANONICAL_KEY))

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    ctx.query_room_state.assert_awaited_once_with(ROOM, EVENT_TYPE, state_key=_tag_key())
    assert ctx.put_room_state.await_args_list == [_clear_call()]


@pytest.mark.parametrize("state_key", [_tag_key(), NONCANONICAL_KEY])
@pytest.mark.asyncio
async def test_noncanonical_tombstone_wins_and_old_state_is_ignored(make_context, state_key) -> None:
    legacy_key = "$old"
    ctx = make_context(
        _tag_event(state_key=state_key),
        RoomStateEvent(EVENT_TYPE, f" {NONCANONICAL_KEY}", CODE, {}),
        RoomStateEvent(EVENT_TYPE, _tag_key("$missing_date"), CODE, {"set_by": ALICE}),
        RoomStateEvent(EVENT_TYPE, legacy_key, CODE, {"tags": {PRIMARY: {"set_by": ALICE}}}),
    )

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_not_awaited()
    ctx.put_room_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_object_content_is_not_a_tombstone(make_context) -> None:
    malformed = RoomStateEvent(EVENT_TYPE, f" {NONCANONICAL_KEY}", CODE, [])  # type: ignore[arg-type]
    ctx = make_context(_tag_event(state_key=NONCANONICAL_KEY), malformed)

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    assert ctx.put_room_state.await_args_list == [_clear_call()]


@pytest.mark.parametrize(
    ("tag", "fields"),
    [
        ("deploy-pending", {"set_at": "later"}),
        ("deploy-pending", {"note": 5}),
        ("deploy-pending", {"data": []}),
        ("blocked", {"data": {"blocked_by": [""]}}),
        ("waiting", {"data": {"waiting_on": " "}}),
        ("priority", {"data": {"level": "urgent"}}),
        ("due", {"data": {"deadline": "today"}}),
        ("snoozed", {"data": {}}),
    ],
)
@pytest.mark.asyncio
async def test_malformed_configured_tag_record_does_not_wake(make_context, tag, fields) -> None:
    ctx = make_context(_tag_event(tag, **fields), settings={"tag": tag})

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_not_awaited()
    ctx.put_room_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_notification_keeps_tags_and_continues_to_next_thread(make_context) -> None:
    ctx = make_context(
        _tag_event(),
        _tag_event(SECONDARY, sender=OTHER),
        _tag_event(thread_id="$next"),
        send_message=AsyncMock(side_effect=[None, "$next-wake"]),
    )

    await hooks.notify_after_restart(ctx)

    assert ctx.send_message.await_count == 2
    assert ctx.put_room_state.await_args_list == [call(ROOM, EVENT_TYPE, state_key=_tag_key("$next"), content={})]
    ctx.logger.warning.assert_called_once()


@pytest.mark.parametrize(("failure", "reason"), [(False, "false_result"), (RuntimeError("unavailable"), "exception")])
@pytest.mark.asyncio
async def test_failed_state_clear_is_not_counted_as_notified(make_context, failure, reason) -> None:
    ctx = make_context(_tag_event(), put_room_state=AsyncMock(side_effect=[failure]))

    await hooks.notify_after_restart(ctx)

    ctx.logger.info.assert_not_called()
    ctx.logger.warning.assert_called_once()
    assert ctx.logger.warning.call_args.kwargs["reason"] == reason


@pytest.mark.asyncio
async def test_ready_hook_requires_sender_aware_query(make_context) -> None:
    ctx = make_context(_tag_event(), room_state_events_querier=None)

    await hooks.notify_after_restart(ctx)

    ctx.logger.warning.assert_called_once()
    ctx.query_room_state_events.assert_not_awaited()
    ctx.query_room_state.assert_not_awaited()
    ctx.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_ready_hook_honors_configured_tag_and_releases_claim(tmp_path: Path, make_context) -> None:
    custom = "deploy-pending"
    ctx = make_context(_tag_event(custom), _tag_event(), settings={"tag": " Deploy-Pending "})

    await hooks.notify_after_restart(ctx)

    ctx.send_message.assert_awaited_once()
    assert "`deploy-pending`" in ctx.send_message.await_args.kwargs["text"]
    assert ctx.put_room_state.await_args_list == [_clear_call(custom)]
    ctx.logger.info.assert_any_call("Restart-notify complete", notified_count=1)
    with (tmp_path / ".restart-claim").open() as claim:
        fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.asyncio
async def test_ready_hook_does_not_steal_held_claim(tmp_path: Path, make_context) -> None:
    ctx = make_context(_tag_event())
    with (tmp_path / ".restart-claim").open("w") as claim:
        fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)

        await hooks.notify_after_restart(ctx)

        ctx.query_room_state_events.assert_not_awaited()
        assert (tmp_path / ".restart-claim").exists()


@pytest.mark.parametrize("recovers_on_retry", [True, False])
@pytest.mark.asyncio
async def test_slow_room_is_retried_after_fast_rooms_with_longer_deadline(
    make_context,
    monkeypatch: pytest.MonkeyPatch,
    recovers_on_retry: bool,
) -> None:
    monkeypatch.setattr(hooks, "_ROOM_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(hooks, "_ROOM_RETRY_TIMEOUT_SECONDS", 0.15)
    slow = "!slow:localhost"
    fast_rooms = [f"!fast{i}:localhost" for i in range(5)]
    reads: list[str] = []
    closed_reads = 0
    state = _tag_event()

    async def query(room_id: str, _type: str) -> dict[str, RoomStateEvent]:
        nonlocal closed_reads
        reads.append(room_id)
        if room_id == slow:
            if reads.count(slow) == 1 or not recovers_on_retry:
                try:
                    await asyncio.Future()
                finally:
                    closed_reads += 1
            await asyncio.sleep(0.06)  # Longer than the initial deadline.
        return {state.state_key: state}

    ctx = make_context(state, joined_room_ids=(slow, *fast_rooms), query_room_state_events=query)
    async with asyncio.timeout(1):
        await hooks.notify_after_restart(ctx)

    notified_rooms = [*fast_rooms, slow] if recovers_on_retry else fast_rooms
    assert closed_reads == 2 - recovers_on_retry
    assert reads == [slow, *fast_rooms, slow]
    assert [notice.kwargs["room_id"] for notice in ctx.send_message.await_args_list] == notified_rooms
    assert [clear.args[0] for clear in ctx.put_room_state.await_args_list] == notified_rooms


@pytest.mark.asyncio
async def test_discovery_deadline_does_not_interrupt_cleanup_after_send(make_context, monkeypatch) -> None:
    monkeypatch.setattr(hooks, "_ROOM_TIMEOUT_SECONDS", 0.05)
    threads = ["$first", "$second", "$third"]
    states = {_tag_key(thread): _tag_event(thread_id=thread) for thread in threads}
    ctx = make_context(*states.values())
    ctx.query_room_state_events.side_effect = lambda *_: dict(states)

    async def clear(_room: str, _type: str, *, state_key: str, content: dict[str, object]) -> bool:
        if state_key == _tag_key("$first"):
            await asyncio.sleep(0.1)
        states[state_key] = RoomStateEvent(EVENT_TYPE, state_key, ROUTER, content)
        return True

    ctx.put_room_state.side_effect = clear
    async with asyncio.timeout(1):
        await hooks.notify_after_restart(ctx)
        assert [notice.kwargs["thread_id"] for notice in ctx.send_message.await_args_list] == threads
        await hooks.notify_after_restart(ctx)

    assert ctx.send_message.await_count == len(threads)
    assert all(event.content == {} for event in states.values())


@pytest.mark.asyncio
async def test_ready_hook_bounds_parallel_room_reads(make_context) -> None:
    rooms = tuple(f"!room{i}:localhost" for i in range(8))
    completed = []
    active = peak = 0

    async def query(room_id: str, _type: str) -> dict[str, RoomStateEvent]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        completed.append(room_id)
        return {}

    await hooks.notify_after_restart(make_context(joined_room_ids=rooms, query_room_state_events=query))

    assert sorted(completed) == list(rooms)
    assert 1 < peak <= 3


@pytest.mark.parametrize(
    ("author", "requester", "admitted"), [(CODE, ALICE, True), (CODE, BOB, False), (ALICE, ALICE, True)]
)
@pytest.mark.asyncio
async def test_service_wake_preserves_requester_and_restrictions_at_real_ingress(
    runtime, make_real_context, author, requester, admitted
) -> None:
    config, paths = runtime
    room = nio.MatrixRoom(ROOM, CODE)
    for member in (CODE, ROUTER, OTHER, ALICE, BOB):
        room.add_member(member, None, None)
    client = AsyncMock(spec=nio.AsyncClient, user_id=ROUTER, rooms={ROOM: room})
    client.room_send.return_value = nio.RoomSendResponse("$wake", ROOM)
    tag = _tag_event(sender=author, set_by=requester, note=f"not a wake for {OTHER}", data={"agent": "code"})
    ctx = make_real_context(
        tag,
        message_sender=build_hook_message_sender(
            client,
            config,
            paths,
            conversation_reader=SimpleNamespace(latest_thread_event_id=AsyncMock(return_value=THREAD)),
        ),
    )

    await hooks.notify_after_restart(ctx)

    client.room_send.assert_awaited_once()
    content = client.room_send.await_args.kwargs["content"]
    assert content[ORIGINAL_SENDER_KEY] == requester
    assert content["m.mentions"] == {"user_ids": [CODE]}
    assert content[EXACT_MENTIONS_KEY] is True
    assert content["m.relates_to"]["event_id"] == THREAD
    if author == CODE:
        assert content[TURN_RESTRICTIONS_KEY] == {"denied": ["*"]}
    else:
        assert TURN_RESTRICTIONS_KEY not in content
    event = nio.RoomMessageText.from_dict(
        {"event_id": "$wake", "sender": ROUTER, "origin_server_ts": 1234567890, "content": content},
    )
    membership = AgentReplyMembershipIndex()
    runtime_view = SimpleNamespace(
        config=config,
        agent_reply_memberships=membership,
        orchestrator=SimpleNamespace(room_steward=lambda _room: None),
    )
    identity = current_entity_id("code", paths)
    turn_policy = TurnPolicy(TurnPolicyDeps(runtime_view, ctx.logger, paths, "code", identity, membership))
    turn_store = SimpleNamespace(is_handled=AsyncMock(return_value=False), record_turn=AsyncMock())
    validator = IngressValidator(
        IngressValidatorDeps(runtime_view, paths, "code", identity, turn_store, turn_policy, AsyncMock()),
    )
    facts = validator.classify(event, room_id=ROOM)
    assert facts.run_requester_id == requester
    assert facts.restrictions.denies("slack:write") == (author == CODE)
    assert facts.restrictions.denies("automation:write") == (author == CODE)
    assert facts.restrictions.no_tools is False
    assert await validator.precheck_event(room, event, facts) is admitted
