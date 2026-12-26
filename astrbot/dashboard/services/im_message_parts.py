"""Build outbound message chains from Open API IM message parts."""

from typing import Any

import astrbot.core.message.components as Comp
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import Platform
from astrbot.core.platform.sources.webchat.message_parts_helper import (
    AttachmentGetter,
    build_webchat_message_parts,
    parse_webchat_message_parts,
)

_TYPE_ALIASES = {"text": "plain", "audio": "record"}
_BASIC_PART_TYPES = frozenset(
    {"plain", "image", "record", "video", "file", "reply", "button_interaction"}
)
_NODE_CONTENT_TYPES = frozenset(
    {"plain", "image", "record", "video", "file", "at", "face", "json"}
)

_ONEBOT = frozenset({"aiocqhttp"})
_AT_ALL_PLATFORMS = frozenset(
    {
        "aiocqhttp",
        "discord",
        "kook",
        "lark",
        "mattermost",
        "qq_official",
        "qq_official_webhook",
    }
)
# Built-in adapters that render each part type. The others drop it without an
# error, so sending it there would report success for a message nobody receives.
# ActionRow is absent because every adapter renders it or falls back to text.
_PART_PLATFORMS = {
    "at": _AT_ALL_PLATFORMS
    | {"line", "misskey", "satori", "slack", "telegram", "wecom_ai_bot"},
    "at_all": _AT_ALL_PLATFORMS,
    "json": frozenset({"aiocqhttp", "kook", "webchat"}),
    "node": frozenset({"aiocqhttp", "satori"}),
    "nodes": frozenset({"aiocqhttp", "satori"}),
    "face": _ONEBOT,
    "poke": _ONEBOT,
    "share": _ONEBOT,
    "location": _ONEBOT,
    "music": _ONEBOT,
    "contact": _ONEBOT,
    "rps": _ONEBOT,
    "dice": _ONEBOT,
    "shake": _ONEBOT,
}


def _require(part: dict, key: str) -> Any:
    value = part.get(key)
    if value is None or value == "":
        raise ValueError(f"missing {key}")
    return value


def _require_list(part: dict, key: str) -> list[dict]:
    value = _require(part, key)
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, dict) for item in value)
    ):
        raise ValueError(f"{key} must be a non-empty array of objects")
    return value


def _require_id(part: dict, key: str) -> str:
    value = _require(part, key)
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ValueError(f"{key} must be a string or integer")
    text = str(value).strip()
    if not text:
        raise ValueError(f"missing {key}")
    return text


def _pick(part: dict, *keys: str) -> dict:
    return {key: part[key] for key in keys if part.get(key) is not None}


def _build_simple_component(part: dict) -> Comp.BaseMessageComponent:
    """Build a component that needs neither attachments nor nested parts.

    Args:
        part: Message part whose type has been normalized.

    Returns:
        The matching message component.

    Raises:
        ValueError: If a field is missing or invalid.
    """
    match part["type"]:
        case "at":
            user_id = _require_id(part, "user_id")
            if user_id == "all":
                raise ValueError("use an at_all part to mention everyone")
            mention = Comp.At(qq=user_id, name=str(part.get("name") or user_id))
            # The component coerces numeric strings, which strips leading zeros.
            mention.qq = user_id
            return mention
        case "at_all":
            return Comp.AtAll()
        case "face":
            return Comp.Face(id=_require(part, "id"))
        case "poke":
            return Comp.Poke(
                poke_type=part.get("poke_type"), id=_require_id(part, "id")
            )
        case "json":
            return Comp.Json(data=_require(part, "data"))
        case "share":
            return Comp.Share(
                url=_require(part, "url"),
                title=_require(part, "title"),
                **_pick(part, "content", "image"),
            )
        case "location":
            return Comp.Location(
                lat=_require(part, "lat"),
                lon=_require(part, "lon"),
                **_pick(part, "title", "content"),
            )
        case "music":
            music_type = _require(part, "music_type")
            if music_type not in ("qq", "163", "xm", "custom"):
                raise ValueError("music_type must be qq, 163, xm or custom")
            required = ("url", "audio", "title") if music_type == "custom" else ("id",)
            for key in required:
                _require(part, key)
            return Comp.Music(
                _type=music_type,
                **_pick(part, "id", "url", "audio", "title", "content", "image"),
            )
        case "contact":
            contact_type = _require(part, "contact_type")
            if contact_type not in ("qq", "group"):
                raise ValueError("contact_type must be qq or group")
            return Comp.Contact(_type=contact_type, id=_require(part, "id"))
        case "rps":
            return Comp.RPS()
        case "dice":
            return Comp.Dice()
        case "shake":
            return Comp.Shake()
        case "actionrow":
            return Comp.ActionRow(
                buttons=[
                    Comp.Button(**_pick(button, "id", "label", "action", "style"))
                    for button in _require_list(part, "buttons")
                ],
                **_pick(part, "fallback_text", "action_timeout"),
            )
        case _:
            raise ValueError("unsupported message part type")


async def _build_components(
    parts: list,
    *,
    platform: Platform,
    get_attachment_by_id: AttachmentGetter,
    in_node: bool = False,
) -> tuple[list[Comp.BaseMessageComponent], bool]:
    """Convert message parts, descending into forwarded nodes.

    Args:
        parts: Raw message parts from the request.
        platform: Destination platform instance.
        get_attachment_by_id: Lookup for uploaded attachments.
        in_node: Whether the parts are the content of a forwarded node.

    Returns:
        The components and whether any of them is more than a reply reference.

    Raises:
        ValueError: If a part is invalid or the platform cannot render it.
    """
    platform_name = platform.meta().name
    # Plugin adapters may render any component, so only built-in ones are checked.
    is_builtin = type(platform).__module__.startswith("astrbot.core.platform.sources.")
    components: list[Comp.BaseMessageComponent] = []
    has_content = False

    async def build_node(node_part: dict) -> Comp.Node:
        user_id = _require_id(node_part, "user_id")
        content, node_has_content = await _build_components(
            _require_list(node_part, "content"),
            platform=platform,
            get_attachment_by_id=get_attachment_by_id,
            in_node=True,
        )
        if not node_has_content:
            raise ValueError("node content is empty")
        return Comp.Node(
            content=content, uin=user_id, name=str(node_part.get("name") or user_id)
        )

    for raw_part in parts:
        if not isinstance(raw_part, dict):
            raise ValueError("message part must be an object")
        part_type = str(raw_part.get("type", "")).strip()
        part_type = _TYPE_ALIASES.get(part_type, part_type)
        part = {**raw_part, "type": part_type}

        if in_node and part_type not in _NODE_CONTENT_TYPES:
            raise ValueError(f"{part_type} part is not allowed in node content")
        supported = _PART_PLATFORMS.get(part_type)
        if is_builtin and supported and platform_name not in supported:
            raise ValueError(
                f"{part_type} part is not supported by platform {platform_name}; "
                f"supported platforms: {', '.join(sorted(supported))}"
            )

        if part_type in _BASIC_PART_TYPES:
            basic_parts = await build_webchat_message_parts(
                [part], get_attachment_by_id=get_attachment_by_id, strict=True
            )
            basic, _, basic_has_content = await parse_webchat_message_parts(
                basic_parts, strict=True
            )
            components.extend(basic)
            has_content = has_content or basic_has_content
            continue
        if part_type not in _PART_PLATFORMS and part_type != "actionrow":
            raise ValueError(f"unsupported message part type: {part_type}")

        try:
            if part_type == "node":
                component = await build_node(part)
            elif part_type == "nodes":
                component = Comp.Nodes(
                    nodes=[
                        await build_node(node) for node in _require_list(part, "nodes")
                    ]
                )
            else:
                component = _build_simple_component(part)
        except (TypeError, ValueError) as exc:
            detail = str(exc)
            if hasattr(exc, "errors"):
                # Flatten Pydantic's multi-line message into one API error.
                detail = "; ".join(
                    f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
                    for error in exc.errors()
                )
            raise ValueError(f"invalid {part_type} part: {detail}") from exc
        components.append(component)
        has_content = True

    return components, has_content


async def build_im_message_chain(
    message_payload: object,
    *,
    platform: Platform,
    get_attachment_by_id: AttachmentGetter,
) -> MessageChain:
    """Build the message chain for a proactive IM message.

    Args:
        message_payload: Plain text or a list of message parts.
        platform: Destination platform instance.
        get_attachment_by_id: Lookup for uploaded attachments.

    Returns:
        The message chain to hand to the platform adapter.

    Raises:
        ValueError: If the payload is empty or invalid, or the platform cannot
            render one of its parts.
    """
    if isinstance(message_payload, str):
        message_payload = [{"type": "plain", "text": message_payload.strip()}]
    if not isinstance(message_payload, list):
        raise ValueError("message must be a string or list")
    components, has_content = await _build_components(
        message_payload,
        platform=platform,
        get_attachment_by_id=get_attachment_by_id,
    )
    if not has_content:
        raise ValueError("Message content is empty (reply only is not allowed)")
    return MessageChain(chain=components)
