"""Ownership and host services for a delegated input, separate from its runtime."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from astrbot.core.agent.runtime import AgentInput, AgentPermissions
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType

from .store import AgentRequester

if TYPE_CHECKING:
    from astrbot.core.agent.tool import ToolSet
    from astrbot.core.astr_agent_runtime.context import AstrAgentContext
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.star.context import Context

    from .store import AgentRecord, AgentScope


@dataclass
class AgentCaller:
    """Current owner, services, and permissions supplied to an agent runtime."""

    context: Context
    event: AstrMessageEvent
    scope: AgentScope
    tools: ToolSet
    agent_context: AstrAgentContext
    limits: dict = field(default_factory=dict)

    @property
    def permissions(self) -> AgentPermissions:
        """Authorization captured for this execution, or the event's effective role."""
        return self.agent_context.permissions or AgentPermissions.from_event(self.event)

    @property
    def requester(self) -> AgentRequester:
        """Identity that owns work submitted by this execution."""
        return AgentRequester(
            self.scope, str(self.event.get_sender_id()), self.permissions.is_admin
        )

    def can_access(self, agent: AgentRecord) -> bool:
        """Check whether this caller may read or control an agent.

        A private chat has one user, whose programmatic turns can carry another
        sender ID. Elsewhere, members only reach agents whose every input is theirs,
        because an agent's context exposes all of its earlier inputs and results.

        Args:
            agent: Agent registered in any conversation.

        Returns:
            Whether the agent is visible to this caller.
        """
        if agent.scope != self.scope:
            return False
        session = MessageSession.from_str(self.scope.umo)
        if (
            self.permissions.is_admin
            or session.message_type == MessageType.FRIEND_MESSAGE
        ):
            return True
        sender_id = self.requester.sender_id
        return all(turn.owner["sender_id"] == sender_id for turn in agent.turns)

    def owner_metadata(self) -> dict:
        """Snapshot only the information required for safe result wakeups.

        Returns:
            Serializable sender, group, plugin, and role information.
        """
        return {
            "sender_id": str(self.event.get_sender_id()),
            "sender_name": self.event.message_obj.sender.nickname,
            "group_id": self.event.get_group_id(),
            "plugins_name": copy.copy(self.event.plugins_name),
            "was_admin": self.permissions.is_admin,
        }


@dataclass
class DelegatedAgentInput(AgentInput):
    """Delegated input with its owning main context and accepted sequence."""

    caller: AgentCaller | None = None
    sequence: int = 1
