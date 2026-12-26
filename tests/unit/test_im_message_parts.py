from unittest.mock import AsyncMock

import pytest

from astrbot.core.message.components import At, Node, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.satori.satori_event import SatoriPlatformEvent
from astrbot.dashboard.services.im_message_parts import build_im_message_chain


def make_platform(name: str, *, builtin: bool = True):
    module = "astrbot.core.platform.sources.fake" if builtin else "data.plugins.fake"

    class Meta:
        pass

    Meta.name = name
    return type("FakePlatform", (), {"__module__": module, "meta": lambda _: Meta})()


async def build(message, platform_name="aiocqhttp", *, builtin=True, attachment=None):
    return await build_im_message_chain(
        message,
        platform=make_platform(platform_name, builtin=builtin),
        get_attachment_by_id=AsyncMock(return_value=attachment),
    )


@pytest.mark.asyncio
async def test_rich_parts_reach_onebot_with_every_field():
    chain = await build(
        [
            {"type": "at", "user_id": "007"},
            {"type": "at_all"},
            {"type": "text", "text": "hi"},
            {"type": "face", "id": 12},
            {"type": "poke", "id": 5, "poke_type": "7"},
            {"type": "share", "url": "https://a.test", "title": "T", "content": "C"},
            {"type": "location", "lat": 1.5, "lon": 2},
            {"type": "music", "music_type": "163", "id": 9},
            {"type": "contact", "contact_type": "group", "id": 8},
            {"type": "json", "data": '{"app": "x"}'},
            {"type": "dice"},
        ]
    )
    segments = await AiocqhttpMessageEvent._parse_onebot_json(chain)
    segments = [s for s in segments if s != {"type": "text", "data": {"text": " "}}]

    assert [s["type"] for s in segments] == [
        "at",
        "at",
        "text",
        "face",
        "poke",
        "share",
        "location",
        "music",
        "contact",
        "json",
        "dice",
    ]
    data = [s["data"] for s in segments]
    assert data[0] == {"qq": "007"}
    assert data[1] == {"qq": "all"}
    assert data[2] == {"text": "hi"}
    assert data[3] == {"id": 12}
    assert data[4] == {"type": "7", "id": "5"}
    assert data[5].items() >= {"url": "https://a.test", "title": "T"}.items()
    assert data[6].items() >= {"lat": 1.5, "lon": 2.0}.items()
    assert data[7].items() >= {"type": "163", "id": 9}.items()
    assert data[8] == {"type": "group", "id": 8}
    assert data[9] == {"data": {"app": "x"}}


@pytest.mark.asyncio
async def test_forwarded_nodes_keep_sender_and_content():
    chain = await build(
        [
            {
                "type": "nodes",
                "nodes": [
                    {
                        "user_id": "1",
                        "name": "CI",
                        "content": [
                            {"type": "at", "user_id": "007"},
                            {"type": "plain", "text": "failed"},
                        ],
                    }
                ],
            }
        ]
    )
    bot = AsyncMock()
    await AiocqhttpMessageEvent.send_message(
        bot=bot, message_chain=chain, is_group=True, session_id="42"
    )

    bot.call_action.assert_awaited_once_with(
        "send_group_forward_msg",
        messages=[
            {
                "type": "node",
                "data": {
                    "user_id": "1",
                    "nickname": "CI",
                    "content": [
                        {"type": "at", "data": {"qq": "007"}},
                        {"type": "text", "data": {"text": "failed"}},
                    ],
                },
            }
        ],
        group_id="42",
    )


@pytest.mark.asyncio
async def test_action_row_renders_url_button():
    button = {
        "id": "log",
        "label": "Log",
        "action": {"type": "url", "url": "https://a.test"},
    }
    chain = await build([{"type": "actionrow", "buttons": [button]}], "wecom")

    assert chain.chain[0].toDict()["data"]["buttons"] == [
        {**button, "style": "default"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "error"),
    [
        ([], "empty"),
        ([{"type": "reply", "message_id": "1"}], "empty"),
        ({"type": "plain"}, "must be a string or list"),
        ([{"type": "view"}], "unsupported message part type: view"),
        ([{"type": "at"}], "invalid at part: missing user_id"),
        ([{"type": "at", "user_id": ["1"]}], "user_id must be"),
        ([{"type": "at", "user_id": "all"}], "at_all"),
        ([{"type": "face", "id": "smile"}], "invalid face part: id: "),
        ([{"type": "music", "music_type": "custom", "url": "u"}], "missing audio"),
        ([{"type": "actionrow", "buttons": [1]}], "buttons must be"),
        (
            [{"type": "actionrow", "buttons": [{"id": "a", "label": "A"}]}],
            "invalid actionrow part: action: ",
        ),
        ([{"type": "json", "data": "{"}], "invalid json part"),
        (
            [{"type": "node", "user_id": 1, "content": [{"type": "plain"}]}],
            "node content is empty",
        ),
        (
            [{"type": "node", "user_id": 1, "content": [{"type": "node"}]}],
            "node part is not allowed in node content",
        ),
        ([{"type": "image"}], "image part missing attachment_id"),
        ([{"type": "image", "attachment_id": "x"}], "attachment not found: x"),
    ],
)
async def test_invalid_parts_are_rejected(message, error):
    with pytest.raises(ValueError, match=error):
        await build(message)


@pytest.mark.asyncio
async def test_unsupported_platform_is_reported_only_for_builtin_adapters():
    message = [{"type": "plain", "text": "hi"}, {"type": "poke", "id": 5}]

    with pytest.raises(ValueError, match="not supported by platform telegram"):
        await build(message, "telegram")
    chain = await build(message, "custom", builtin=False)

    assert len(chain.chain) == 2


@pytest.mark.asyncio
async def test_satori_escapes_mention_and_forward_attributes():
    payload = '1"/><at type="all'
    adapter = AsyncMock(logins=[])
    chain = MessageChain(
        [At(qq=payload), Node(content=[Plain("x")], uin=payload, name=payload)]
    )

    await SatoriPlatformEvent.send_with_adapter(adapter, chain, "1")

    content = adapter.send_http_request.await_args.args[2]["content"]
    escaped = "1&quot;/&gt;&lt;at type=&quot;all"
    assert content == (
        f'<at id="{escaped}"/>'
        f'<message><author id="{escaped}" name="{escaped}"/>x</message>'
    )
