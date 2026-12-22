"""Pure, fail-closed authorization for one Penny turn."""
from dataclasses import dataclass
from typing import NamedTuple

LOCAL_PLATFORMS = frozenset({'cli', 'terminal', 'tui', 'desktop'})
DM_CHAT_TYPES = frozenset({'dm', 'direct', 'private'})
GATEWAY_PLATFORMS = frozenset({
    'telegram', 'discord', 'slack', 'whatsapp', 'whatsapp_cloud', 'signal', 'email', 'simplex',
})


@dataclass(frozen=True)
class Turn:
    agent_context: str
    platform: str
    chat_type: str
    author_id: str | None
    author_is_bot: bool
    single_author: bool
    chat_id: str = ''
    author_id_alt: str | None = None
    # Email only: Hermes drops mail whose From: fails authentication unless the operator turned that off.
    sender_verified: bool = True


class Decision(NamedTuple):
    status: str
    reason: str | None


def allowed(turn, owner_ids) -> Decision:
    if turn.agent_context != 'primary':
        return Decision('refused', 'not_primary')
    if turn.author_is_bot or (turn.author_id and turn.author_id.startswith('bot:')):
        return Decision('refused', 'author_is_bot')
    if turn.platform in LOCAL_PLATFORMS:
        return Decision('ok', None)
    if turn.platform not in GATEWAY_PLATFORMS:
        return Decision('refused', 'platform_unsupported')
    if turn.chat_type not in DM_CHAT_TYPES or (turn.platform == 'slack' and not turn.chat_id.startswith('D')):
        return Decision('refused', 'gateway_not_dm')
    if not turn.author_id:
        return Decision('refused', 'author_unknown')
    if turn.platform == 'email' and not turn.sender_verified:
        return Decision('refused', 'sender_unverified')
    if not turn.single_author:
        return Decision('refused', 'multiple_authors')
    identities = [turn.author_id]
    if turn.author_id_alt:
        identities.append(turn.author_id_alt)
    if not any(f'{turn.platform}:{identity}' in owner_ids for identity in identities):
        return Decision('refused', 'author_not_owner')
    return Decision('ok', None)
