"""Owner-only atomic JSON queue. No transcript content enters logging.

    append returns its cap-eviction count. oldest returns a batch or None.
    Corrupt records are discarded and counted once in corrupt_count. Methods
    serialize access by the capture and sender threads of one provider instance.
"""
import hashlib
import json
import logging
import os
from pathlib import Path
from .penny_state import private_directory
import tempfile
import threading
import time

logger = logging.getLogger(__name__)


def _digest(identifier):
    return hashlib.sha256(identifier.encode('utf-8')).hexdigest()


def _valid_batch(batch):
    return (isinstance(batch, dict)
            and all(isinstance(batch.get(key), str) for key in ('batchId', 'sessionId', 'projectKey'))
            and 'accountTag' in batch
            and (batch['accountTag'] is None or isinstance(batch['accountTag'], str))
            and isinstance(batch.get('messages'), list)
            and isinstance(batch.get('attempts'), int)
            and batch['attempts'] >= 0
            and all(isinstance(row, dict) and row.get('role') in ('user', 'assistant', 'tool')
                    and isinstance(row.get('content'), str)
                    and isinstance(row.get('timestamp'), (int, float)) for row in batch['messages']))


class Outbox:
    def __init__(self, hermes_home):
        self.directory = private_directory(hermes_home) / 'outbox'
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        self._lock = threading.RLock()
        self.corrupt_count = 0

    def _files(self):
        return sorted(self.directory.glob('*.json'))

    def _read(self, path):
        try:
            with path.open(encoding='utf-8') as stream:
                batch = json.load(stream)
            if _valid_batch(batch):
                return batch
        except FileNotFoundError:
            return None
        except (ValueError, UnicodeError):
            pass
        # Never echo a parser exception: it may contain customer data.
        path.unlink(missing_ok=True)
        self.corrupt_count += 1
        return None

    def append(self, batch):
        """Atomically persist a complete batch, then enforce the 5 MB cap."""
        if not _valid_batch(batch):
            raise ValueError('Invalid outbox batch')
        payload = json.dumps(batch, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
        digest = _digest(batch['batchId'])
        with self._lock:
            files = self._files()
            existing = next((path for path in files if path.name.endswith(f'-{digest}.json')), None)
            if existing is None:
                # Zero-padding preserves chronological filename order. Advance
                # past persisted names on ties or a wall-clock rollback.
                previous = max((int(path.name.split('-', 1)[0]) for path in files
                                if path.name.split('-', 1)[0].isdigit()), default=0)
                stamp = max(int(time.time() * 1000), previous + 1)
                existing = self.directory / f'{stamp:020d}-{digest}.json'
            descriptor, temporary = tempfile.mkstemp(prefix='.pending-', dir=self.directory)
            try:
                with os.fdopen(descriptor, 'wb') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, existing)
            finally:
                Path(temporary).unlink(missing_ok=True)
            dropped = self.drop_oldest_until()
            if dropped:
                logger.warning('outbox cap reached, dropped=%d', dropped)
            return dropped

    def oldest(self):
        with self._lock:
            for path in self._files():
                batch = self._read(path)
                if batch is not None:
                    return batch
        return None

    def remove(self, batch_id):
        digest = _digest(batch_id)
        with self._lock:
            for path in self.directory.glob(f'*-{digest}.json'):
                path.unlink(missing_ok=True)

    def drop_session(self, session_id):
        with self._lock:
            for path in self._files():
                batch = self._read(path)
                if batch is not None and batch['sessionId'] == session_id:
                    path.unlink(missing_ok=True)

    def size_bytes(self):
        with self._lock:
            return sum(path.stat().st_size for path in self._files())

    def drop_oldest_until(self, limit_bytes=5_000_000) -> int:
        if limit_bytes < 0:
            raise ValueError('Outbox limit must be nonnegative')
        with self._lock:
            files = [(path, path.stat().st_size) for path in self._files()]
            total = sum(size for _, size in files)
            dropped = 0
            for path, size in files:
                if total <= limit_bytes:
                    break
                path.unlink(missing_ok=True)
                total -= size
                dropped += 1
            return dropped
