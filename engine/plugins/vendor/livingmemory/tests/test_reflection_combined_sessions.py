"""共享触发组：两个主人号的未总结轮数相加后一起反思。"""

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest

from tests.event_handler_support import (
    _make_event,
    _make_real_handler,
    _make_resp,
)


async def _seed_partial_turns(manager, session_id: str, message_count: int) -> None:
    now = time.time()
    for index in range(message_count):
        await manager.add_message(
            session_id=session_id,
            role="user" if index % 2 == 0 else "assistant",
            content=f"{session_id}-message-{index}",
            sender_id="user-1" if index % 2 == 0 else "bot-1",
            timestamp=now + index,
        )


@pytest.mark.asyncio
async def test_two_owner_sessions_share_the_30_round_trigger(tmp_path):
    handler, manager, store = await _make_real_handler(tmp_path)
    reflection = handler._memory_reflection
    first = "test:private:owner-a"
    second = "test:private:owner-b"

    # 39 + 21 条已存消息，对应用户视角 19 + 10 轮；本次助手回复再让
    # 第一个会话达到 20 轮，因此合计正好 30 轮。
    await _seed_partial_turns(manager, first, 39)
    await _seed_partial_turns(manager, second, 21)

    cfg = handler.config_manager._config
    cfg["reflection_engine"].update(
        {
            "summary_trigger_rounds": 30,
            "combined_session_groups": [f"{first}|{second}"],
            "window_split_by_day": False,
        }
    )
    cfg["filtering_settings"]["memory_scope_mode"] = "global"

    async def summarize(*args, **kwargs):
        return "combined summary", {"topics": ["shared"]}, 0.7

    handler.memory_processor.process_conversation = AsyncMock(side_effect=summarize)
    handler.memory_processor.classify_atoms_from_metadata = Mock(return_value=[])
    handler.memory_engine.find_similar_memory = AsyncMock(return_value=None)
    handler.memory_engine.add_memory = AsyncMock(return_value=1)

    event = _make_event()
    event.unified_msg_origin = first
    try:
        before_reply = await reflection._combined_group_status((first, second))
        assert sum(status["rounds"] for status in before_reply) == 29

        plans = await reflection._reflection_plan(
            event, first, "assistant reply that completes the shared threshold"
        )
        assert isinstance(plans, list)
        assert {plan.session_id for plan in plans} == {first, second}

        await reflection._schedule_combined_reflection(plans)
        await asyncio.gather(*list(handler._storage_tasks))

        assert handler.memory_processor.process_conversation.await_count == 2
        assert (
            await manager.get_session_metadata(
                first, "last_summarized_index", 0
            )
            == 40
        )
        assert (
            await manager.get_session_metadata(
                second, "last_summarized_index", 0
            )
            == 21
        )
        scopes = {
            call.kwargs["session_id"]
            for call in handler.memory_engine.add_memory.await_args_list
        }
        assert scopes == {"livingmemory:global"}
    finally:
        await handler.shutdown()
        await store.close()
