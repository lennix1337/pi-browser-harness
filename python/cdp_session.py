"""Shared dedicated WebSocket CDP session transport and validation helpers."""
from concurrent.futures import Future
import json
import threading
import time

SETUP_TIMEOUT = 5.0


def is_valid_text(value, maximum=2048, empty=False):
    return isinstance(value, str) and (empty or bool(value)) and len(value) <= maximum and not any(c in value for c in '\r\n\0')


def cdp_error_info(error):
    if isinstance(error, dict):
        code = error.get('code')
        message = error.get('message')
        return code if type(code) is int else None, message if isinstance(message, str) else ''
    return None, ''


def _cdp_error(message, reason):
    err = RuntimeError(message)
    err._safe_reason = reason
    return err


class DedicatedCDPSession:
    """Base class for tab-scoped CDP clients running on a dedicated WebSocket connection."""

    _backlog_limit = 256
    _backlog_error = 'CDP session backlog exceeded'
    _detach_error = 'Owned target detached; session released'
    _transport_error = 'CDP session transport lost; connection released'

    def __init__(self):
        self.lock = threading.RLock()
        self.pending = {}
        self.sequence = 0
        self.session = None
        self.ws = None
        self.thread = None
        self.error = None

    def _connect(self, ws_url, target, *, max_size, setup_timeout=SETUP_TIMEOUT):
        from websockets.sync.client import connect

        self.ws = connect(ws_url, open_timeout=3, close_timeout=2, max_size=max_size, proxy=None)
        self.thread = threading.Thread(target=self.receive, daemon=True)
        self.thread.start()
        attached = self.send('Target.attachToTarget', {'targetId': target, 'flatten': True}).result(timeout=setup_timeout)
        self.session = attached['sessionId']
        return self.session

    def send(self, method, params):
        future = Future()
        with self.lock:
            if len(self.pending) >= self._backlog_limit:
                raise RuntimeError(self._backlog_error)
            self.sequence += 1
            message = {'id': self.sequence, 'method': method, 'params': params}
            if self.session:
                message['sessionId'] = self.session
            self.pending[self.sequence] = (method, future)
            try:
                self.ws.send(json.dumps(message))
            except Exception:
                self.pending.pop(self.sequence, None)
                raise
        return future

    def _format_cdp_error(self, method, error):
        code, _ = cdp_error_info(error)
        reason = f'CDP error code {code}' if code is not None else 'CDP error'
        detail = f' (code {code})' if code is not None else ''
        return _cdp_error(f'CDP {method} failed{detail}', reason)

    def _is_detached(self, message):
        method = message.get('method')
        return (
            (method == 'Target.detachedFromTarget' and (message.get('params') or {}).get('sessionId') == self.session)
            or (method == 'Inspector.detached' and message.get('sessionId') == self.session)
        )

    def _on_detached(self):
        with self.lock:
            self.error = self._detach_error

    def _on_event(self, message):
        pass

    def _on_transport_error(self, _exc):
        with self.lock:
            self.error = self._transport_error

    def _before_receive_close(self):
        pass

    def _on_receive_closed_locked(self):
        pass

    def _close_error_detail(self):
        return self.error or 'connection closed'

    def _after_receive_closed(self, _close_detail):
        pass

    def receive(self):
        try:
            for raw in self.ws:
                message = json.loads(raw)
                if 'id' in message:
                    with self.lock:
                        entry = self.pending.pop(message['id'], None)
                    if entry is not None:
                        method, future = entry
                        if 'error' in message:
                            future.set_exception(self._format_cdp_error(method, message['error']))
                        else:
                            future.set_result(message.get('result', {}))
                elif self._is_detached(message):
                    self._on_detached()
                    break
                else:
                    self._on_event(message)
        except Exception as exc:
            self._on_transport_error(exc)
        finally:
            self._before_receive_close()
            if self.ws is not None:
                try:
                    self.ws.close()
                except Exception:
                    pass
            with self.lock:
                self._on_receive_closed_locked()
                waiting = list(self.pending.values())
                self.pending.clear()
                close_detail = self._close_error_detail()
            for method, future in waiting:
                if not future.done():
                    future.set_exception(_cdp_error(f'CDP {method} failed: {close_detail}', 'connection closed'))
            self._after_receive_closed(close_detail)

    def _disconnect(self, deadline=None):
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
        join_timeout = 3.0 if deadline is None else max(0.0, min(3.0, deadline - time.monotonic()))
        if self.thread is not None and self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=join_timeout)
