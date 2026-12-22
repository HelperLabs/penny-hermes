"""One ordered outbox sender. Logs contain counts and HTTP statuses only."""
import hashlib
import logging
import math
import threading
import time

from . import penny_state

logger = logging.getLogger(__name__)


class Sender:
    def __init__(self, provider):
        self.provider = provider
        self.wake = threading.Event()
        self._sending = threading.Lock()
        self.dropped_count = 0

    def run(self):
        while not self.provider._stop.is_set():
            self.wake.clear()
            try:
                progressed = self.send_once()
            except Exception:
                # Disk failures must neither kill the worker nor expose parser/file content.
                logger.warning('Penny sender failed')
                time.sleep(2)
                progressed = False
            if not progressed:
                self.wake.wait(.1)

    def _drop(self, batch):
        self.provider._outbox.remove(batch['batchId'])
        self.dropped_count += 1
        logger.warning('Penny sender dropped=%d', self.dropped_count)

    def _retry(self, batch, delay=None):
        batch = dict(batch, attempts=batch['attempts'] + 1)
        self.provider._outbox.append(batch)
        if delay is None:
            delay = min(300, 2 ** min(batch['attempts'], 9))
        time.sleep(delay)

    def send_once(self):
        """Send the oldest batch, or pause. Only the sender thread performs I/O."""
        p = self.provider
        with self._sending:
            batch = p._outbox.oldest()
            if batch is None or p._stop.is_set():
                return False
            # Account updates and requests share this lock; capture never takes it.
            with p._account_lock:
                with p._lock:
                    p._off_record.update(penny_state.load_off_record(p._home))
                    signed_in, tag = p._signed_in, p._account_tag
                    off_record = batch['sessionId'] in p._off_record
                if not batch['accountTag']:
                    self._drop(batch)
                    return True
                if off_record:
                    p._outbox.drop_session(batch['sessionId'])
                    return True
                if signed_in is not True:
                    return False
                if batch['accountTag'] and not tag:
                    return False  # Identity must be known before a tagged batch can leave.
                if batch['accountTag'] and tag and batch['accountTag'] != tag:
                    self._drop(batch)
                    return True
                payload = {key: batch[key] for key in ('sessionId', 'projectKey', 'batchId', 'messages', 'accountTag')}
                try:
                    status, headers, body = p._client.ingest(payload)
                except Exception as error:
                    if p._is_auth_error(error):
                        p._not_signed_in(p._client)
                        return False
                    logger.warning('Penny ingest failed')
                    retry = True
                else:
                    retry = False
                    if status == 401:
                        p._not_signed_in(p._client)
                        return False
                    if isinstance(body, dict):
                        if status == 409 and body.get('error') == 'account_mismatch':
                            self._drop(batch)
                            with p._lock:
                                p._account_tag = None
                            p._client.reset_session()
                            p._profile_refresh.set()
                            p._enqueue('profile', '')
                            return True
                        if status == 400 and body.get('error') == 'invalid_account_tag':
                            self._drop(batch)
                            return True
                    if 200 <= status < 300:
                        if isinstance(body, dict) and body.get('offRecord') is True:
                            p._mark_off_record(batch['sessionId'])
                        p._outbox.remove(batch['batchId'])
                        return True
                    if status == 413:
                        rows = batch['messages']
                        if len(rows) <= 1:
                            self._drop(batch)
                        else:
                            middle = len(rows) // 2
                            # Fixed length, deterministic split ids survive retries and recursion.
                            for index, half in enumerate((rows[:middle], rows[middle:])):
                                identifier = hashlib.sha256(f"{batch['batchId']}/{index}".encode()).hexdigest()
                                p._outbox.append(dict(batch, batchId=identifier, messages=half, attempts=0))
                            p._outbox.remove(batch['batchId'])
                        return True
                    logger.warning('Penny ingest HTTP status=%d', status)
            # Never hold the account or provider lock during backoff.
            delay = None
            if not retry and status == 429:
                try:
                    value = next((value for key, value in headers.items() if key.lower() == 'retry-after'), '2')
                    delay = float(value)
                    delay = min(300, max(0, delay)) if math.isfinite(delay) else 2
                except (ValueError, TypeError, AttributeError):
                    delay = 2
            self._retry(batch, delay)
            return True
