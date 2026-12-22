"""Private local state shared by capture, setup, and delivery."""
import json
import os
from pathlib import Path
import tempfile
import threading

_lock = threading.RLock()


def private_directory(hermes_home):
    directory = Path(hermes_home) / 'penny'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkdir's mode does not apply when this is an implicitly created parent.
    directory.chmod(0o700)
    return directory


def load_off_record(hermes_home):
    path = Path(hermes_home) / 'penny' / 'off_record.json'
    with _lock:
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return set()
        except (ValueError, UnicodeError):
            raise ValueError('Penny off-record state is invalid; capture remains stopped.') from None
        if not isinstance(value, list) or any(not isinstance(root, str) or not root for root in value):
            raise ValueError('Penny off-record state is invalid; capture remains stopped.')
        return set(value)


def mark_off_record(hermes_home, root):
    with _lock:
        roots = load_off_record(hermes_home)
        roots.add(root)
        directory = private_directory(hermes_home)
        fd, temporary = tempfile.mkstemp(prefix='.off-record-', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(sorted(roots), stream)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, directory / 'off_record.json')
        finally:
            Path(temporary).unlink(missing_ok=True)
        return roots


def load_account(hermes_home):
    """The opaque id of the account Penny last confirmed here, or None."""
    try:
        value = json.loads((Path(hermes_home) / 'penny' / 'account.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    tag = value.get('accountTag') if isinstance(value, dict) else None
    return tag if isinstance(tag, str) and tag else None


def save_account(hermes_home, tag):
    with _lock:
        if load_account(hermes_home) == tag:
            return
        directory = private_directory(hermes_home)
        fd, temporary = tempfile.mkstemp(prefix='.account-', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump({'accountTag': tag}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, directory / 'account.json')
        finally:
            Path(temporary).unlink(missing_ok=True)


_MAX_LINEAGE = 4096
_MAX_SESSION_ID = 512


def load_lineage(hermes_home):
    with _lock:
        try:
            path = Path(hermes_home) / 'penny' / 'lineage.json'
            if path.stat().st_size > _MAX_LINEAGE * (_MAX_SESSION_ID * 12 + 16):
                raise ValueError('Penny lineage state exceeds its limit.')
            value = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (ValueError, UnicodeError):
            raise ValueError('Penny lineage state is invalid; capture remains stopped.') from None
        if (not isinstance(value, dict) or len(value) > _MAX_LINEAGE
                or any(not isinstance(item, str) or not 0 < len(item) <= _MAX_SESSION_ID
                       for pair in value.items() for item in pair)):
            raise ValueError('Penny lineage state is invalid; capture remains stopped.')
        return value


def resolve_root(lineage, session):
    seen = set()
    root = session
    while root in lineage:
        if root in seen:
            raise ValueError('Penny lineage contains a cycle; capture remains stopped.')
        seen.add(root)
        root = lineage[root]
    # Never evict an old privacy boundary to make room. Unknown sessions fail closed
    # once full, including after a failed compression switch followed by a restart.
    if not seen and len(lineage) >= _MAX_LINEAGE:
        raise ValueError('Penny lineage is full; capture remains stopped.')
    return root


def remember_lineage(hermes_home, child, parent):
    with _lock:
        lineage = load_lineage(hermes_home)
        root = resolve_root(lineage, parent)
        if (not isinstance(child, str) or not 0 < len(child) <= _MAX_SESSION_ID
                or not isinstance(root, str) or not 0 < len(root) <= _MAX_SESSION_ID):
            raise ValueError('Penny session id is invalid; capture remains stopped.')
        if child == root:
            return lineage
        if child not in lineage and len(lineage) >= _MAX_LINEAGE:
            raise ValueError('Penny lineage is full; capture remains stopped.')
        lineage[child] = root
        directory = private_directory(hermes_home)
        fd, temporary = tempfile.mkstemp(prefix='.lineage-', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(lineage, stream)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, directory / 'lineage.json')
        finally:
            Path(temporary).unlink(missing_ok=True)
        return lineage
