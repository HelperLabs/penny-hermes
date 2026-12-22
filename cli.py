"""Local diagnostics for ``hermes penny``; never contact Penny or read grants."""
import json
import math
from pathlib import Path
import time

from hermes_constants import get_hermes_home

from . import penny_config
from .penny_outbox import Outbox
from .penny_tools import detect_duplicate_mcp


def _print_senders(home):
    # penny_senders.record writes this bounded list; it has no read API.
    try:
        values = json.loads((home / 'penny' / 'senders.json').read_text(encoding='utf-8'))
        pairs = penny_config._owner_ids(values)[:5]
    except (OSError, ValueError, UnicodeError):
        pairs = []
    if pairs:
        print('Recent gateway senders:')
        for pair in pairs:
            # Do not let malformed local data inject extra output lines.
            if all(character.isprintable() for character in pair):
                print(f'  {pair}')
    else:
        print('No recent gateway senders.')
    print('owner_ids decides whose messages Penny reads; add your own platform:id pairs for owner direct messages.')


def _oldest_age(box):
    batch = box.oldest()
    if batch is None:
        return 'none'
    # Capture uses epoch milliseconds. Only timestamps leave this helper;
    # message content and all batch/account identifiers remain private.
    timestamps = [row['timestamp'] / 1000 for row in batch['messages']
                  if math.isfinite(row['timestamp'])]
    if not timestamps:
        return 'unknown'
    return f'{max(0, int(time.time() - min(timestamps)))} seconds (since capture)'


def _status(home):
    from agent.secret_scope import get_secret

    print('Penny status (local configuration)')
    try:
        config = penny_config.load(home)
    except (OSError, ValueError, UnicodeError):
        print('Penny settings could not be read; run setup to review them.')
    else:
        print(f'capture: {config.capture}')
        print(f'tools: {config.tools}')
        print(f'owner_ids: {len(config.owner_ids)}')
    print('PENNY_OAUTH_CLIENT_ID set: ' + ('yes' if get_secret('PENNY_OAUTH_CLIENT_ID') else 'no'))
    print('Setup: run hermes memory setup and choose penny from the list, then hermes auth add penny:mypenny.')
    print('Grant: hermes auth status penny:mypenny shows the grant.')
    try:
        box = Outbox(home)
        age = _oldest_age(box)
        print(f'Outbox size: {box.size_bytes()} bytes')
        print(f'Oldest batch age: {age}')
    except (OSError, ValueError, UnicodeError):
        print('Outbox metadata could not be read.')
    if detect_duplicate_mcp(home):
        print('Warning: Penny is also configured as an MCP server; the agent may receive two copies of its tools.')
    _print_senders(home)


def penny_command(args):
    """Dispatch the provider command without initializing the provider."""
    home = Path(get_hermes_home())
    command = getattr(args, 'penny_command', None)
    if command == 'status':
        _status(home)
    elif command == 'senders':
        _print_senders(home)
    else:
        print('Usage: hermes penny <status|senders>')


def register_cli(subparser):
    """Attach commands using Hermes's memory-plugin discovery convention."""
    commands = subparser.add_subparsers(dest='penny_command')
    commands.add_parser('status', help='Show local Penny settings and outbox metadata')
    commands.add_parser('senders', help='Show recent gateway sender ids for owner_ids')
    subparser.set_defaults(func=penny_command)
