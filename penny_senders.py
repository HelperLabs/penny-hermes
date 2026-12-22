"""Private, bounded sender-id hints for setup; never store turn content."""
import json
import os
from .penny_state import private_directory
import tempfile
import threading

from .penny_gate import DM_CHAT_TYPES

_lock = threading.Lock()


def record(hermes_home, platform, author_id, *, chat_type='dm', chat_id='', author_is_bot=False):
    if (not platform or not author_id or author_is_bot or str(author_id).startswith('bot:')
            or chat_type not in DM_CHAT_TYPES or platform == 'slack' and not chat_id.startswith('D')):
        return
    pair = f'{platform}:{author_id}'
    with _lock:
        directory = private_directory(hermes_home)
        path = directory / 'senders.json'
        try:
            previous = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError, UnicodeError):
            previous = []
        pairs = [pair]
        if isinstance(previous, list):
            for item in previous:
                if isinstance(item, str) and ':' in item and item not in pairs:
                    pairs.append(item)
                if len(pairs) == 5:
                    break
        fd, temporary = tempfile.mkstemp(prefix='.senders-', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(pairs, stream)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
