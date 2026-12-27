"""Access control by Lark user_id, from the platform payload to the pipeline decision."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

import astrbot.core.astr_agent_runtime.tools.computer_tools.shell as shell
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.components import Plain
from astrbot.core.pipeline.session_status_check.stage import SessionStatusCheckStage
from astrbot.core.pipeline.waking_check import stage as waking
from astrbot.core.pipeline.whitelist_check.stage import WhitelistCheckStage
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.button_interaction import encode_button_callback
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.lark import lark_adapter

SENDER_IDS = {"open_id": "ou_alice", "union_id": "on_alice", "user_id": "10001"}
ALL_IDS = ("ou_alice", "on_alice", "10001")
GLOBAL_IDS = ("ou_alice", "on_alice")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["message", "card"])
@pytest.mark.parametrize(
    ("ids", "sender_tenant", "app_tenant", "expected"),
    [
        (SENDER_IDS, "tenant-a", "tenant-a", ALL_IDS),
        # Another tenant may assign the same employee number to someone else.
        (SENDER_IDS, "tenant-b", "tenant-a", GLOBAL_IDS),
        (SENDER_IDS, None, None, GLOBAL_IDS),
        # Without the employee_id permission Lark leaves user_id empty.
        ({**SENDER_IDS, "user_id": ""}, "tenant-a", "tenant-a", GLOBAL_IDS),
        ({**SENDER_IDS, "user_id": None}, "tenant-a", "tenant-a", GLOBAL_IDS),
    ],
)
async def test_lark_only_trusts_user_id_from_its_own_tenant(
    monkeypatch, kind, ids, sender_tenant, app_tenant, expected
):
    monkeypatch.setattr(lark_adapter.sp, "put_async", AsyncMock())
    adapter = object.__new__(lark_adapter.LarkPlatformAdapter)
    adapter.config = {"id": "lark-test"}
    adapter.appid = "cli_test"
    adapter.bot_open_id = "ou_bot"
    adapter.bot_name = "AstrBot"
    adapter.event_id_timestamps = {}
    adapter._user_name_cache = {"ou_alice": ("Alice", float("inf"))}
    adapter.handle_msg = AsyncMock()
    header = {"event_id": "event-1", "tenant_key": app_tenant}
    if kind == "message":
        await adapter.convert_msg(
            P2ImMessageReceiveV1(
                {
                    "header": header,
                    "event": {
                        "sender": {
                            "sender_id": ids,
                            "sender_type": "user",
                            "tenant_key": sender_tenant,
                        },
                        "message": {
                            "message_id": "om_1",
                            "chat_id": "oc_group",
                            "chat_type": "group",
                            "message_type": "text",
                            "content": json.dumps({"text": "hello"}),
                        },
                    },
                }
            )
        )
    else:
        await adapter.convert_card_action(
            {
                "header": header,
                "event": {
                    "operator": {**ids, "tenant_key": sender_tenant},
                    "action": {
                        "value": {"astrbot_callback": encode_button_callback("ok")}
                    },
                    "context": {"open_chat_id": "oc_group"},
                },
            }
        )

    message = adapter.handle_msg.await_args.args[0]
    assert message.sender.access_ids == expected
    # Mentions, private routing and ownership still depend on the open_id.
    assert message.sender.user_id == "ou_alice"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message_type", [MessageType.GROUP_MESSAGE, MessageType.FRIEND_MESSAGE]
)
@pytest.mark.parametrize("access_id", ALL_IDS)
@pytest.mark.parametrize(
    ("lists", "is_admin", "allowed"),
    [
        ({"id_whitelist": True}, False, True),
        ({"id_whitelist": False}, False, False),
        ({"id_blacklist": True}, False, False),
        ({"id_blacklist": False}, False, True),
        ({"admins_id": True, "id_whitelist": False}, True, True),
        # The blacklist outranks both the whitelist and the administrator role.
        ({"admins_id": True, "id_whitelist": True, "id_blacklist": True}, True, False),
    ],
)
async def test_access_lists_match_any_sender_access_id(
    monkeypatch, message_type, access_id, lists, is_admin, allowed
):
    """Run the real access stages with lists that do or do not name the sender."""
    entries = {
        name: [f" {access_id} " if name != "admins_id" else access_id]
        if listed
        else ["someone-else"]
        for name, listed in lists.items()
    }
    config = copy.deepcopy(DEFAULT_CONFIG)
    config.update(admins_id=entries.pop("admins_id", []), plugin_set=[])
    config["platform_settings"].update(enable_id_white_list=True, **entries)
    context = SimpleNamespace(
        astrbot_config=config,
        astrbot_config_id="test",
        db_helper=None,
        plugin_manager=SimpleNamespace(
            context=SimpleNamespace(
                get_config=lambda **_: config,
                conversation_manager=AsyncMock(),
            )
        ),
    )
    monkeypatch.setattr(
        waking.star_handlers_registry, "get_handlers_by_event_type", lambda *a, **k: []
    )
    message = AstrBotMessage()
    message.type = message_type
    message.group_id = "oc_group" if message_type is MessageType.GROUP_MESSAGE else ""
    message.sender = MessageMember("ou_alice", "Alice", access_ids=ALL_IDS)
    message.message = [Plain("/hi")]
    message.raw_message = None
    event = AstrMessageEvent(
        "/hi",
        message,
        PlatformMetadata(name="lark", description="Lark", id="lark"),
        message.group_id or "ou_alice",
    )
    event.is_wake = True

    for stage in (
        waking.WakingCheckStage(),
        WhitelistCheckStage(),
        SessionStatusCheckStage(),
    ):
        await stage.initialize(context)
        if not event.is_stopped():
            await stage.process(event)

    assert event.is_admin() is is_admin
    assert event.is_stopped() is not allowed


@pytest.mark.asyncio
async def test_shell_session_follows_admin_access_id_revocation(monkeypatch, tmp_path):
    """Keep managed shells usable for a user_id admin until that ID is removed."""
    config = {
        "admins_id": ["10001"],
        "provider_settings": {"computer_use_runtime": "local"},
    }
    event = SimpleNamespace(
        role="admin",
        unified_msg_origin="lark:GroupMessage:oc_group",
        get_sender_id=lambda: "ou_alice",
        get_sender_access_ids=lambda: ALL_IDS,
        get_platform_name=lambda: "lark",
    )
    context = ContextWrapper(
        context=SimpleNamespace(
            context=SimpleNamespace(get_config=lambda umo: config), event=event
        ),
        tool_call_timeout=20,
    )
    component = MagicMock(spec=shell.LocalShellComponent)
    component.exec_managed = AsyncMock(
        return_value={
            "status": "completed",
            "session_closed": True,
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
        }
    )
    monkeypatch.setattr(
        shell, "get_booter", AsyncMock(return_value=SimpleNamespace(shell=component))
    )
    monkeypatch.setattr(
        shell, "workspace_root_for_context", AsyncMock(return_value=tmp_path)
    )

    await shell.LocalExecuteShellTool().call(context, command="echo hi")

    still_permitted = component.exec_managed.await_args.kwargs["permission_check"]
    assert still_permitted()
    config["admins_id"] = ["someone-else"]
    assert not still_permitted()
