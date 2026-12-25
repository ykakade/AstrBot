"""Tests for the administrator-only session listing tool."""

import csv
import io
from types import SimpleNamespace

import pytest

from astrbot.core.agent_input import append_system_reminders
from astrbot.core.astr_agent_runtime.tools.message_tools import ListMessageSessionsTool
from astrbot.core.event_bus import UNIQUE_SESSION_ID_BUILDERS
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import ProviderRequest


def _make_context(db, *platforms, role="admin", extras=None):
    """Build a tool context backed by a real database and loaded platforms."""
    insts = [
        SimpleNamespace(meta=lambda meta=meta: meta)
        for meta in (
            PlatformMetadata(name=name, description="", id=platform_id)
            for platform_id, name in platforms
        )
    ]
    event = SimpleNamespace(role=role, get_extra=(extras or {}).get)
    star_context = SimpleNamespace(
        get_db=lambda: db,
        platform_manager=SimpleNamespace(platform_insts=insts),
    )
    return SimpleNamespace(context=SimpleNamespace(event=event, context=star_context))


def _parse(result: str) -> tuple[list[dict[str, str]], list[str]]:
    lines = result.split("\n")
    end = next(i for i, line in enumerate(lines) if line.startswith("total="))
    return list(csv.DictReader(io.StringIO("\n".join(lines[:end])))), lines[end:]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "extras"),
    [("member", {}), ("admin", {"_api_key_allow_admin_role": False})],
)
async def test_non_admin_cannot_list_sessions(temp_db, role, extras):
    """Reject members and API keys that may not act as an administrator."""
    await temp_db.upsert_umo_auto_name("qq:GroupMessage:1", "u", "Secret group")
    context = _make_context(temp_db, ("qq", "aiocqhttp"), role=role, extras=extras)

    result = await ListMessageSessionsTool().call(context)

    assert result.startswith("error: Permission denied.")
    assert "Secret group" not in result


@pytest.mark.asyncio
async def test_isolated_member_sessions_collapse_into_their_group(temp_db):
    """Show one deliverable group without borrowing a member's private alias."""
    group = "bot:GroupMessage:GROUP"
    await temp_db.upsert_umo_auto_name(f"{group[:17]}alice_GROUP", "alice", "Release")
    await temp_db.upsert_umo_alias(
        f"{group[:17]}bob_GROUP", "bob", "Release", "Bob's corner"
    )
    # Platforms without group names, such as QQ Official, only record senders.
    await temp_db.upsert_umo_sender(f"{group[:17]}carol_GROUP", "carol", "Carol")
    # Neither an unloaded platform nor a malformed UMO is a possible target.
    await temp_db.upsert_umo_sender("removed:GroupMessage:1", "u", "U")
    await temp_db.upsert_umo_sender("legacy", "u", "U")
    context = _make_context(temp_db, ("bot", "qq_official"))

    rows, _ = _parse(await ListMessageSessionsTool().call(context))

    assert [(r["session"], r["name"], r["alias"]) for r in rows] == [
        (group, "Release", "")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_type", sorted(UNIQUE_SESSION_ID_BUILDERS))
async def test_every_isolated_session_format_resolves_to_its_group(
    temp_db, platform_type
):
    """Keep the tool in step with every session format that isolation creates."""
    sender, group = {
        "matrix": ("@a_b:example.org", "!room_1:example.org"),
        "misskey": ("user1", "room%abc"),
        "dingtalk": ("staff1", "cidGroup=="),
    }.get(platform_type, ("user1", "group1"))
    isolated = UNIQUE_SESSION_ID_BUILDERS[platform_type](
        SimpleNamespace(
            get_sender_id=lambda: sender,
            get_group_id=lambda: group,
            get_session_id=lambda: group,
        )
    )
    await temp_db.upsert_umo_sender(f"bot:GroupMessage:{isolated}", sender, "User")
    context = _make_context(temp_db, ("bot", platform_type))
    tool = ListMessageSessionsTool()

    rows, _ = _parse(await tool.call(context))

    # DingTalk keeps only the member ID, so there is no group to deliver to.
    expected = [] if platform_type == "dingtalk" else [f"bot:GroupMessage:{group}"]
    assert [row["session"] for row in rows] == expected

    # The group's own session ID must pass through unchanged.
    await temp_db.upsert_umo_sender(f"bot:GroupMessage:{group}", sender, "User")
    rows, _ = _parse(await tool.call(context))
    assert [row["session"] for row in rows] == [f"bot:GroupMessage:{group}"]


@pytest.mark.asyncio
async def test_sessions_can_be_filtered_and_paginated(temp_db):
    """Match either name, filter by type, and page without gaps or repeats."""
    for index in range(3):
        await temp_db.upsert_umo_auto_name(f"tg:GroupMessage:{index}", "u", "Team")
    await temp_db.upsert_umo_alias("tg:FriendMessage:9", "u", "Alice", "Boss")
    context = _make_context(temp_db, ("tg", "telegram"))
    tool = ListMessageSessionsTool()

    for keyword in ("alice", "BOSS"):
        rows, _ = _parse(await tool.call(context, keyword=keyword))
        assert [row["session"] for row in rows] == ["tg:FriendMessage:9"]

    first, metadata = _parse(
        await tool.call(context, message_type="GroupMessage", limit=2)
    )
    assert metadata[:2] == ["total=3", "next_offset=2"]
    second, metadata = _parse(
        await tool.call(context, message_type="GroupMessage", limit=2, offset=2)
    )
    assert not any(line.startswith("next_offset=") for line in metadata)
    assert sorted(row["session"] for row in first + second) == [
        f"tg:GroupMessage:{index}" for index in range(3)
    ]


@pytest.mark.parametrize(
    ("role", "extras", "expected"),
    [
        ("admin", {}, "User ID: 42, Role: admin, Nickname: Bob"),
        ("member", {}, "User ID: 42, Nickname: Bob"),
        (
            "admin",
            {"_api_key_allow_admin_role": False},
            "User ID: 42, Nickname: Bob",
        ),
    ],
)
def test_identifier_marks_only_effective_admins(role, extras, expected):
    """Tell the model about the administrator role that tools will enforce."""
    event = SimpleNamespace(
        role=role,
        get_extra=extras.get,
        message_obj=SimpleNamespace(
            sender=SimpleNamespace(user_id="42", nickname="Bob"), group_id=""
        ),
    )
    req = ProviderRequest(prompt="Hello")

    append_system_reminders(event, req, {"identifier": True}, None)

    assert [part.text for part in req.extra_user_content_parts] == [
        f"<system_reminder>{expected}</system_reminder>"
    ]
