"""Bounded request editing, response fulfillment, and request aborting on a dedicated, tab-scoped CDP session. No request or response values in journals."""
import base64
from collections import deque
from concurrent.futures import Future
from fnmatch import fnmatchcase
import json
import re
import threading
from urllib.parse import urlsplit, urlunsplit

TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
FORBIDDEN_HEADERS = frozenset({'host', 'content-length', 'connection', 'transfer-encoding'})
ABORT_REASONS = frozenset({
    'Failed', 'Aborted', 'TimedOut', 'AccessDenied', 'ConnectionClosed',
    'ConnectionReset', 'ConnectionRefused', 'ConnectionAborted', 'ConnectionFailed',
    'NameNotResolved', 'InternetDisconnected', 'AddressUnreachable',
    'BlockedByClient', 'BlockedByResponse',
})
ABORT_REASONS_LIST = ', '.join(sorted(ABORT_REASONS))
CDP_RESOURCE_TYPES = frozenset({
    'Document', 'Stylesheet', 'Image', 'Media', 'Font', 'Script', 'TextTrack',
    'XHR', 'Fetch', 'Prefetch', 'EventSource', 'WebSocket', 'Manifest',
    'SignedExchange', 'Ping', 'CSPViolationReport', 'Preflight', 'FedCM', 'Other',
})
CDP_RESOURCE_TYPES_BY_LOWER = {name.lower(): name for name in CDP_RESOURCE_TYPES}
SETUP_TIMEOUT = 5


def text(value, maximum=2048, empty=False):
    return isinstance(value, str) and (empty or bool(value)) and len(value) <= maximum and not any(c in value for c in '\r\n\0')


def http_url(value):
    if not text(value, 8192):
        return False
    try:
        u = urlsplit(value)
        return u.scheme in {'http', 'https'} and bool(u.hostname) and not u.username and not u.password and (u.port is None or u.port > 0)
    except ValueError:
        return False


def _cdp_error_code(error):
    if isinstance(error, dict):
        code = error.get('code')
        if type(code) is int:
            return code
    return None


def _cdp_error(message, reason):
    err = RuntimeError(message)
    err._safe_reason = reason
    return err


def validate_rules(rules):
    if not isinstance(rules, list) or not 1 <= len(rules) <= 16:
        raise ValueError('rules must be a list of 1-16 rule objects')
    try:
        encoded = json.dumps(rules, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError):
        raise ValueError('rules must be JSON-serializable') from None
    if len(encoded) > 262144:
        raise ValueError('rules serialized JSON size must not exceed 262144 bytes')
    for index, rule in enumerate(rules):
        prefix = f'rules[{index}]'
        if not isinstance(rule, dict):
            raise ValueError(f'{prefix} must be a dict with keys match, one of edit/fulfill/abort, and optional maxMatches')
        unknown_rule = set(rule) - {'match', 'edit', 'fulfill', 'abort', 'maxMatches'}
        if unknown_rule:
            bad = sorted(unknown_rule, key=str)[0]
            raise ValueError(f'{prefix} has unknown key {str(bad)[:64]!r}; allowed keys: match, edit, fulfill, abort, maxMatches')
        m, limit = rule.get('match'), rule.get('maxMatches', 1)
        if not isinstance(m, dict):
            raise ValueError(f'{prefix}.match must be a dict')
        unknown_match = set(m) - {'urlPattern', 'urlContains', 'method', 'resourceType'}
        if unknown_match:
            bad = sorted(unknown_match, key=str)[0]
            raise ValueError(f'{prefix}.match has unknown key {str(bad)[:64]!r}; allowed keys: urlPattern, urlContains, method, resourceType')
        if not text(m.get('urlPattern')) or not re.match(r'https?://[^/]+/', m['urlPattern']):
            raise ValueError(f'{prefix}.match.urlPattern must be a non-empty string (<= 2048 chars, no CR/LF/NUL) starting with http(s)://host/')
        for key in ('urlContains', 'resourceType'):
            if key in m and not text(m[key]):
                raise ValueError(f'{prefix}.match.{key} must be a non-empty string (<= 2048 chars, no CR/LF/NUL)')
        if 'method' in m and (not text(m['method'], 32) or not TOKEN.fullmatch(m['method'])):
            raise ValueError(f'{prefix}.match.method must be a valid HTTP method token (1-32 chars)')
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError(f'{prefix}.maxMatches must be an integer between 1 and 100')
        actions = [k for k in ('edit', 'fulfill', 'abort') if k in rule]
        if len(actions) != 1:
            raise ValueError(f'{prefix} must specify exactly one of edit, fulfill, or abort')
        action = actions[0]
        if action == 'edit':
            e = rule['edit']
            if not isinstance(e, dict) or not e:
                raise ValueError(f'{prefix}.edit must be a non-empty dict')
            unknown_edit = set(e) - {'url', 'method', 'headers', 'postData'}
            if unknown_edit:
                bad = sorted(unknown_edit, key=str)[0]
                raise ValueError(f'{prefix}.edit has unknown key {str(bad)[:64]!r}; allowed keys: url, method, headers, postData')
            if 'url' in e and not http_url(e['url']):
                raise ValueError(f'{prefix}.edit.url must be an http(s) URL without credentials (<= 8192 chars, no CR/LF/NUL)')
            if 'method' in e and (not text(e['method'], 32) or not TOKEN.fullmatch(e['method'])):
                raise ValueError(f'{prefix}.edit.method must be a valid HTTP method token (1-32 chars)')
            if 'postData' in e and (not isinstance(e['postData'], str) or len(e['postData']) > 65536):
                raise ValueError(f'{prefix}.edit.postData must be a string of at most 65536 characters')
            if 'headers' in e:
                h = e['headers']
                if not isinstance(h, dict) or not 1 <= len(h) <= 32:
                    raise ValueError(f'{prefix}.edit.headers must be a dict of 1-32 headers')
                seen = set()
                for name, value in h.items():
                    if not isinstance(name, str) or not TOKEN.fullmatch(name) or len(name) > 128:
                        raise ValueError(f'{prefix}.edit.headers contains an invalid header name (must be an HTTP token of 1-128 chars)')
                    lower = name.lower()
                    if lower in seen:
                        raise ValueError(f'{prefix}.edit.headers has duplicate header name {lower!r} (case-insensitive)')
                    if lower in FORBIDDEN_HEADERS:
                        raise ValueError(f'{prefix}.edit.headers forbids header {lower!r}')
                    if value is not None and not text(value, 8192, empty=True):
                        raise ValueError(f'{prefix}.edit.headers[{name!r}] value must be None or a string (<= 8192 chars, no CR/LF/NUL)')
                    seen.add(lower)
        elif action == 'fulfill':
            f = rule['fulfill']
            if not isinstance(f, dict):
                raise ValueError(f'{prefix}.fulfill must be a dict')
            unknown_fulfill = set(f) - {'status', 'headers', 'contentType', 'body', 'responsePhrase'}
            if unknown_fulfill:
                bad = sorted(unknown_fulfill, key=str)[0]
                raise ValueError(f'{prefix}.fulfill has unknown key {str(bad)[:64]!r}; allowed keys: status, headers, contentType, body, responsePhrase')
            status = f.get('status')
            if type(status) is not int or not 100 <= status <= 599:
                raise ValueError(f'{prefix}.fulfill.status must be an integer between 100 and 599')
            if 'contentType' in f and not text(f['contentType'], 8192):
                raise ValueError(f'{prefix}.fulfill.contentType must be a non-empty string (<= 8192 chars, no CR/LF/NUL)')
            if 'body' in f and (not isinstance(f['body'], str) or len(f['body']) > 65536):
                raise ValueError(f'{prefix}.fulfill.body must be a string of at most 65536 characters')
            if 'responsePhrase' in f and not text(f['responsePhrase'], 128):
                raise ValueError(f'{prefix}.fulfill.responsePhrase must be a non-empty string (<= 128 chars, no CR/LF/NUL)')
            if 'headers' in f:
                h = f['headers']
                if not isinstance(h, dict) or not 1 <= len(h) <= 32:
                    raise ValueError(f'{prefix}.fulfill.headers must be a dict of 1-32 headers')
                seen = set()
                for name, value in h.items():
                    if not isinstance(name, str) or not TOKEN.fullmatch(name) or len(name) > 128:
                        raise ValueError(f'{prefix}.fulfill.headers contains an invalid header name (must be an HTTP token of 1-128 chars)')
                    lower = name.lower()
                    if lower in seen:
                        raise ValueError(f'{prefix}.fulfill.headers has duplicate header name {lower!r} (case-insensitive)')
                    if lower in FORBIDDEN_HEADERS:
                        raise ValueError(f'{prefix}.fulfill.headers forbids header {lower!r}')
                    if not text(value, 8192, empty=True):
                        raise ValueError(f'{prefix}.fulfill.headers[{name!r}] value must be a string (<= 8192 chars, no CR/LF/NUL)')
                    seen.add(lower)
                if 'contentType' in f and 'content-type' in seen:
                    raise ValueError(f'{prefix}.fulfill cannot specify both contentType and a Content-Type header')
        else:
            a = rule['abort']
            if a is True:
                pass
            elif isinstance(a, dict):
                unknown_abort = set(a) - {'errorReason'}
                if unknown_abort:
                    bad = sorted(unknown_abort, key=str)[0]
                    raise ValueError(f'{prefix}.abort has unknown key {str(bad)[:64]!r}; allowed keys: errorReason')
                if 'errorReason' in a and (not isinstance(a['errorReason'], str) or a['errorReason'] not in ABORT_REASONS):
                    raise ValueError(f'{prefix}.abort.errorReason must be a valid CDP Network.ErrorReason; one of: {ABORT_REASONS_LIST}')
            else:
                raise ValueError(f'{prefix}.abort must be True or a dict with optional errorReason')


def origin(url):
    u = urlsplit(url)
    return u.scheme, u.hostname, u.port or (443 if u.scheme == 'https' else 80)


def safe_url(url):
    u = urlsplit(url)
    # Paths can also contain identifiers: this is metadata, not a privacy boundary for arbitrary URLs.
    return urlunsplit((u.scheme, u.netloc.split('@')[-1], u.path, '', ''))[:2048]


def cdp_url_pattern(pattern):
    out = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == '[':
            j = i + 1
            if j < n and pattern[j] == '!':
                j += 1
            if j < n and pattern[j] == ']':
                j += 1
            while j < n and pattern[j] != ']':
                j += 1
            if j < n:
                out.append('*')
                i = j + 1
                continue
            out.append('[')
        elif ch == '\\':
            out.append('\\\\')
        else:
            out.append(ch)
        i += 1
    return ''.join(out)


class RuleSet:
    def __init__(self, rules):
        validate_rules(rules)
        normalized = []
        warnings = []
        for index, rule in enumerate(rules):
            m = rule['match']
            if 'resourceType' in m:
                canonical = CDP_RESOURCE_TYPES_BY_LOWER.get(m['resourceType'].lower())
                if canonical is not None:
                    rule = {**rule, 'match': {**m, 'resourceType': canonical}}
                else:
                    warnings.append(
                        f'rules[{index}].match.resourceType is not a recognized CDP resourceType; using untyped Fetch.enable fallback'
                    )
            normalized.append(rule)
        self.rules = normalized
        self.counts = [0] * len(normalized)
        self.max_matches = [rule.get('maxMatches', 1) for rule in normalized]
        self.warnings = warnings

    def cdp_patterns(self):
        grouped = {}
        for rule in self.rules:
            url_pattern = cdp_url_pattern(rule['match']['urlPattern'])
            if url_pattern not in grouped:
                grouped[url_pattern] = []
            if grouped[url_pattern] is None:
                continue
            resource_type = rule['match'].get('resourceType')
            if resource_type not in CDP_RESOURCE_TYPES:
                grouped[url_pattern] = None
                continue
            expanded = ('Fetch', 'XHR') if resource_type == 'Fetch' else (resource_type,)
            for rtype in expanded:
                if rtype not in grouped[url_pattern]:
                    grouped[url_pattern].append(rtype)
        patterns = []
        for url_pattern, resource_types in grouped.items():
            if resource_types is None:
                patterns.append({'urlPattern': url_pattern, 'requestStage': 'Request'})
            else:
                for rtype in resource_types:
                    patterns.append({'urlPattern': url_pattern, 'requestStage': 'Request', 'resourceType': rtype})
        return patterns

    def exhausted(self):
        return all(count >= rule.get('maxMatches', 1) for count, rule in zip(self.counts, self.rules))

    def apply(self, event):
        req = event['request']
        patch = {'requestId': event['requestId']}
        for index, rule in enumerate(self.rules):
            m = rule['match']
            if (self.counts[index] >= rule.get('maxMatches', 1)
                    or not fnmatchcase(req['url'], m['urlPattern'])
                    or ('urlContains' in m and m['urlContains'] not in req['url'])
                    or ('method' in m and m['method'].upper() != req['method'].upper())
                    or ('resourceType' in m and m['resourceType'] != event.get('resourceType'))):
                continue
            self.counts[index] += 1
            if 'edit' in rule:
                e = rule['edit']
                record = {'rule': index, 'action': 'edit', 'method': req['method'], 'url': safe_url(req['url']), 'fields': sorted(e), 'outcome': 'pending'}
                if 'url' in e and origin(e['url']) != origin(req['url']):
                    record['outcome'] = 'skipped_cross_origin'
                    return 'Fetch.continueRequest', patch, record
                for key in ('url', 'method'):
                    if key in e:
                        patch[key] = e[key]
                if 'postData' in e:
                    patch['postData'] = base64.b64encode(e['postData'].encode('utf-8')).decode('ascii')
                if 'headers' in e or 'postData' in e:
                    headers = {k.lower(): (k, v) for k, v in req.get('headers', {}).items()}
                    for name, value in e.get('headers', {}).items():
                        headers.pop(name.lower(), None)
                        if value is not None:
                            headers[name.lower()] = (name, value)
                    # Chromium computes the byte length after a body change; preserving the old length truncates requests.
                    if 'postData' in e:
                        headers.pop('content-length', None)
                    patch['headers'] = [{'name': k, 'value': str(v)} for k, v in headers.values()]
                return 'Fetch.continueRequest', patch, record
            if 'fulfill' in rule:
                f = rule['fulfill']
                record = {'rule': index, 'action': 'fulfill', 'method': req['method'], 'url': safe_url(req['url']),
                          'fields': sorted(f), 'status': f['status'], 'outcome': 'pending'}
                params = {'requestId': event['requestId'], 'responseCode': f['status']}
                response_headers = [{'name': name, 'value': value} for name, value in f.get('headers', {}).items()]
                if 'contentType' in f:
                    response_headers.append({'name': 'Content-Type', 'value': f['contentType']})
                if response_headers:
                    params['responseHeaders'] = response_headers
                if 'body' in f:
                    params['body'] = base64.b64encode(f['body'].encode('utf-8')).decode('ascii')
                if 'responsePhrase' in f:
                    params['responsePhrase'] = f['responsePhrase']
                return 'Fetch.fulfillRequest', params, record
            a = rule['abort']
            reason = 'Failed' if a is True else a.get('errorReason', 'Failed')
            record = {'rule': index, 'action': 'abort', 'method': req['method'], 'url': safe_url(req['url']),
                      'errorReason': reason, 'outcome': 'pending'}
            params = {'requestId': event['requestId'], 'errorReason': reason}
            return 'Fetch.failRequest', params, record
        return 'Fetch.continueRequest', patch, None


class Interceptor:
    def __init__(self, ws_url, target, rules):
        from websockets.sync.client import connect
        self.rules = RuleSet(rules)
        self.lock = threading.RLock()
        self.pending = {}
        self.journal = deque(maxlen=100)
        self.sequence = 0
        self.session = None
        self.fetch_enabled = False
        self.error = None
        self.observed = 0
        self.last_type = None
        self.ws = connect(ws_url, open_timeout=3, close_timeout=2, max_size=8 * 1024 * 1024, proxy=None)
        self.thread = threading.Thread(target=self.receive, daemon=True)
        self.thread.start()
        step = 'Target.attachToTarget'
        try:
            self.session = self.send(step, {'targetId': target, 'flatten': True}).result(timeout=SETUP_TIMEOUT)['sessionId']
            step = 'Fetch.enable'
            with self.lock:
                self.fetch_enabled = True
            self.send(step, {'patterns': self.rules.cdp_patterns()}).result(timeout=SETUP_TIMEOUT)
        except Exception as exc:
            with self.lock:
                self.fetch_enabled = False
            self.close()
            if isinstance(exc, TimeoutError):
                reason = 'timed out'
            elif isinstance(exc, KeyError):
                reason = 'missing sessionId'
            else:
                reason = getattr(exc, '_safe_reason', 'transport error')
            raise RuntimeError(f'Could not enable tab interception during {step} ({reason}); connection released') from None

    def send(self, method, params):
        future = Future()
        with self.lock:
            if len(self.pending) >= 256:
                raise RuntimeError('Interception backlog exceeded; disconnect instead of holding requests')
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
                            code = _cdp_error_code(message['error'])
                            reason = f'CDP error code {code}' if code is not None else 'CDP error'
                            detail = f' (code {code})' if code is not None else ''
                            future.set_exception(_cdp_error(f'CDP {method} refused{detail}; inspect server state before retrying', reason))
                        else:
                            future.set_result(message.get('result', {}))
                elif message.get('method') == 'Fetch.requestPaused' and message.get('sessionId') == self.session:
                    self.paused(message['params'])
                elif ((message.get('method') == 'Target.detachedFromTarget' and message.get('params', {}).get('sessionId') == self.session)
                      or (message.get('method') == 'Inspector.detached' and message.get('sessionId') == self.session)):
                    self.error = 'Owned target detached; interception released'
                    break
        except Exception:
            self.error = 'Interception transport lost; connection released, no requests replayed'
        finally:
            # Disconnecting this dedicated session also releases Fetch pauses after crash/EOF.
            self.ws.close()
            with self.lock:
                self.fetch_enabled = False
                waiting = list(self.pending.values())
                self.pending.clear()
            for method, future in waiting:
                future.set_exception(_cdp_error(f'CDP {method} failed: interception connection closed; outcome uncertain', 'connection closed'))

    def _disable_fetch(self):
        with self.lock:
            if not self.fetch_enabled or not self.session:
                return
            self.fetch_enabled = False
            try:
                self.send('Fetch.disable', {})
            except Exception:
                pass

    def paused(self, event):
        self.observed += 1
        self.last_type = event.get('resourceType')
        method, params, record = self.rules.apply(event)
        exhausted = bool(record) and self.rules.exhausted()
        if record:
            with self.lock:
                self.journal.append(record)
        future = self.send(method, params)
        success_outcome = {
            'Fetch.continueRequest': 'continued',
            'Fetch.fulfillRequest': 'fulfilled',
            'Fetch.failRequest': 'aborted',
        }.get(method, 'continued')
        def acknowledged(done):
            try:
                done.result()
                if record and record['outcome'] == 'pending':
                    with self.lock:
                        record['outcome'] = success_outcome
            except Exception as exc:
                # Never retry a possibly dispatched action. Closing releases any request still paused.
                reason = getattr(exc, '_safe_reason', 'transport error')
                with self.lock:
                    self.error = f'{method} failed ({reason}); disconnected, inspect server state before retrying'
                    if record:
                        record['outcome'] = 'uncertain'
                self.ws.close()
                return
            if exhausted:
                self._disable_fetch()
        future.add_done_callback(acknowledged)

    def status(self):
        with self.lock:
            return {'active': self.thread.is_alive() and self.error is None, 'fetchEnabled': self.fetch_enabled,
                    'exhausted': self.rules.exhausted(), 'matches': list(self.rules.counts),
                    'maxMatches': list(self.rules.max_matches), 'warnings': list(self.rules.warnings),
                    'events': [dict(item) for item in self.journal], 'error': self.error, 'observed': self.observed, 'lastResourceType': self.last_type,
                    'verification': 'CDP Fetch dispatch only; verify the page behavior, server response, and resulting state separately.'}

    def close(self):
        try:
            future = None
            with self.lock:
                if self.thread.is_alive() and self.session and self.fetch_enabled:
                    self.fetch_enabled = False
                    future = self.send('Fetch.disable', {})
            if future is not None:
                future.result(timeout=3)
        finally:
            self.ws.close()
            self.thread.join(timeout=3)
