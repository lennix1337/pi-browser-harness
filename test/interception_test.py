import base64
import sys
from pathlib import Path
import unittest
import json
import queue
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import interception
from interception import RuleSet, Interceptor, cdp_url_pattern, validate_rules


def event(url='http://localhost:1234/api/save?token=private', method='POST', kind='Fetch'):
    return {'requestId': 'r1', 'resourceType': kind, 'request': {
        'url': url, 'method': method, 'headers': {'Authorization': 'private', 'X-Remove': 'old', 'Content-Length': '3'}, 'postData': 'old'}}


class Rules(unittest.TestCase):
    def test_matches_and_edits_only_bounded_requests_without_logging_values(self):
        rules = RuleSet([{'match': {'urlPattern': 'http://localhost:1234/api/*', 'urlContains': '/save', 'method': 'post', 'resourceType': 'Fetch'},
                          'edit': {'method': 'PUT', 'headers': {'x-remove': None, 'X-Test': 'new'}, 'postData': 'á changed'}}])
        patch, record = rules.apply(event())
        self.assertEqual(patch['requestId'], 'r1')
        self.assertEqual(patch['method'], 'PUT')
        self.assertEqual(base64.b64decode(patch['postData']).decode(), 'á changed')
        self.assertEqual(patch['headers'], [{'name': 'Authorization', 'value': 'private'}, {'name': 'X-Test', 'value': 'new'}])
        self.assertEqual(record['url'], 'http://localhost:1234/api/save')
        self.assertNotIn('private', str(record))
        self.assertNotIn('changed', str(record))
        self.assertEqual(rules.apply(event())[0], {'requestId': 'r1'}, 'default limit is one')

    def test_all_filters_and_rule_precedence(self):
        config = {'match': {'urlPattern': 'http://localhost:1234/api/*', 'urlContains': '/save', 'method': 'POST', 'resourceType': 'Fetch'}, 'edit': {'postData': 'edited'}, 'maxMatches': 2}
        rules = RuleSet([config, {**config, 'edit': {'postData': 'second'}}])
        for ev in [event(url='http://localhost:1234/other'), event(method='GET'), event(kind='Document'), event(url='http://localhost:1234/api/items')]:
            self.assertEqual(rules.apply(ev)[0], {'requestId': 'r1'})
        self.assertEqual(rules.apply(event())[1]['rule'], 0)
        self.assertEqual(rules.apply(event())[1]['rule'], 0)
        self.assertEqual(rules.apply(event())[1]['rule'], 1)

    def test_cross_origin_edit_is_skipped_and_original_continues(self):
        rules = RuleSet([{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'url': 'http://localhost:9876/steal'}}])
        patch, record = rules.apply(event())
        self.assertEqual(patch, {'requestId': 'r1'})
        self.assertEqual(record['outcome'], 'skipped_cross_origin')
        self.assertNotIn('steal', str(record))

    def test_same_origin_url_and_empty_body_are_valid(self):
        rules = RuleSet([{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'url': 'http://localhost:1234/new', 'postData': ''}}])
        patch, _ = rules.apply(event())
        self.assertEqual(patch['url'], 'http://localhost:1234/new')
        self.assertEqual(patch['postData'], '')

    def test_validation_before_cdp_and_no_unbounded_or_unsafe_rules(self):
        valid = {'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}
        invalid = [[], [valid] * 17, [{**valid, 'maxMatches': True}], [{**valid, 'maxMatches': 0}], [{**valid, 'maxMatches': 101}],
                   [{**valid, 'edit': {}}], [{**valid, 'edit': {'headers': {'Host': 'bad'}}}],
                   [{**valid, 'edit': {'headers': {'X-Test': 'bad\nvalue'}}}], [{**valid, 'edit': {'postData': 'x' * 65537}}],
                   [{**valid, 'match': {'urlPattern': '*'}}], [{**valid, 'extra': 1}]]
        for config in invalid:
            with self.subTest(config=str(config)[:120]), self.assertRaises(ValueError):
                RuleSet(config)

    def test_validation_errors_report_rule_index_field_path_and_constraint_without_leaking_values(self):
        valid = {'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}
        cases = [
            ('not a list', {}, ('rules', '1-16'), ()),
            ('empty list', [], ('rules', '1-16'), ()),
            ('too many rules', [valid] * 17, ('rules', '1-16'), ()),
            ('non-json-serializable', [{**valid, 'edit': {'postData': object()}}], ('rules', 'JSON-serializable'), ()),
            ('serialized size', [{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'postData': 'a' * 60000}}] * 5, ('rules', '262144'), ()),
            ('rule not dict', [valid, 'not-a-dict'], ('rules[1]', 'dict'), ()),
            ('rule unknown key', [valid, {**valid, 'extra': 1}], ('rules[1]', 'extra'), ()),
            ('match not dict', [valid, {**valid, 'match': 'bad'}], ('rules[1].match', 'dict'), ()),
            ('match unknown key', [valid, {**valid, 'match': {'urlPattern': 'http://localhost:1234/*', 'bogus': 1}}], ('rules[1].match', 'bogus'), ()),
            ('urlPattern missing slash', [valid, {**valid, 'match': {'urlPattern': 'http://localhost:1234?token=secret-pat'}}], ('rules[1].match.urlPattern', 'http(s)://host/'), ('secret-pat',)),
            ('urlContains invalid', [valid, {**valid, 'match': {'urlPattern': 'http://localhost:1234/*', 'urlContains': 'secret\nval'}}], ('rules[1].match.urlContains', '2048'), ('secret',)),
            ('resourceType invalid', [valid, {**valid, 'match': {'urlPattern': 'http://localhost:1234/*', 'resourceType': ''}}], ('rules[1].match.resourceType', '2048'), ()),
            ('match method invalid', [valid, {**valid, 'match': {'urlPattern': 'http://localhost:1234/*', 'method': 'GET POST'}}], ('rules[1].match.method', '1-32'), ()),
            ('maxMatches bool', [valid, {**valid, 'maxMatches': True}], ('rules[1].maxMatches', '1', '100'), ()),
            ('maxMatches low', [valid, {**valid, 'maxMatches': 0}], ('rules[1].maxMatches', '1', '100'), ()),
            ('maxMatches high', [valid, {**valid, 'maxMatches': 101}], ('rules[1].maxMatches', '1', '100'), ()),
            ('edit empty', [valid, {**valid, 'edit': {}}], ('rules[1].edit', 'non-empty dict'), ()),
            ('edit unknown key', [valid, {**valid, 'edit': {'bogus': 1}}], ('rules[1].edit', 'bogus'), ()),
            ('edit url invalid', [valid, {**valid, 'edit': {'url': 'https://user:secret-pass@example.com/path?q=secret-q'}}], ('rules[1].edit.url', '8192'), ('secret-pass', 'secret-q')),
            ('edit method invalid', [valid, {**valid, 'edit': {'method': 'BAD METHOD'}}], ('rules[1].edit.method', '1-32'), ()),
            ('edit postData too long', [valid, {**valid, 'edit': {'postData': 'secret-body' + 'x' * 65536}}], ('rules[1].edit.postData', '65536'), ('secret-body',)),
            ('edit headers empty', [valid, {**valid, 'edit': {'headers': {}}}], ('rules[1].edit.headers', '1-32'), ()),
            ('edit headers too many', [valid, {**valid, 'edit': {'headers': {f'X-H-{i}': 'v' for i in range(33)}}}], ('rules[1].edit.headers', '1-32'), ()),
            ('edit header invalid name', [valid, {**valid, 'edit': {'headers': {'Bad Header': 'secret-val'}}}], ('rules[1].edit.headers', '1-128'), ('secret-val',)),
            ('edit header non-str name', [valid, {**valid, 'edit': {'headers': {1: 'v'}}}], ('rules[1].edit.headers', '1-128'), ()),
            ('edit header duplicate', [valid, {**valid, 'edit': {'headers': {'X-Test': 'a', 'x-test': 'b'}}}], ('rules[1].edit.headers', 'duplicate', 'x-test'), ()),
            ('edit header forbidden', [valid, {**valid, 'edit': {'headers': {'Host': 'evil-secret.example'}}}], ('rules[1].edit.headers', 'host'), ('evil-secret',)),
            ('edit header value newline', [valid, {**valid, 'edit': {'headers': {'X-Test': 'secret\nval'}}}], ("rules[1].edit.headers['X-Test']", '8192'), ('secret',)),
        ]
        for label, config, expected_parts, forbidden_parts in cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError) as ctx:
                    validate_rules(config)
                message = str(ctx.exception)
                self.assertLess(len(message), 250)
                for part in expected_parts:
                    self.assertIn(part, message)
                for secret in forbidden_parts:
                    self.assertNotIn(secret, message)

    def test_cdp_url_pattern_translates_fnmatch_brackets_and_backslashes_safely(self):
        self.assertEqual(cdp_url_pattern('http://localhost:1234/api/v[12]/save'), 'http://localhost:1234/api/v*/save')
        self.assertEqual(cdp_url_pattern('http://localhost:1234/api/[!0-9]/save'), 'http://localhost:1234/api/*/save')
        self.assertEqual(cdp_url_pattern('http://localhost:1234/api/[]a]/save'), 'http://localhost:1234/api/*/save')
        self.assertEqual(cdp_url_pattern('http://localhost:1234/api/[!]a]/save'), 'http://localhost:1234/api/*/save')
        self.assertEqual(cdp_url_pattern('http://localhost:1234/api/unclosed[abc'), 'http://localhost:1234/api/unclosed[abc')
        self.assertEqual(cdp_url_pattern('http://localhost:1234/api/a\\b*'), 'http://localhost:1234/api/a\\\\b*')
        self.assertEqual(cdp_url_pattern('http://localhost:1234/api/item?'), 'http://localhost:1234/api/item?')

        rules = RuleSet([{'match': {'urlPattern': 'http://localhost:1234/api/v[12]/save'}, 'edit': {'method': 'PUT'}}])
        self.assertEqual(rules.cdp_patterns(), [{'urlPattern': 'http://localhost:1234/api/v*/save', 'requestStage': 'Request'}])
        # RuleSet.apply still enforces the exact fnmatchcase character class even though CDP uses wildcard *.
        self.assertEqual(rules.apply(event(url='http://localhost:1234/api/v3/save'))[0], {'requestId': 'r1'})
        self.assertEqual(rules.apply(event(url='http://localhost:1234/api/v2/save'))[0]['method'], 'PUT')

    def test_cdp_patterns_deduplicates_and_omits_resource_type(self):
        rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'resourceType': 'Fetch'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'method': 'POST'}, 'edit': {'method': 'PATCH'}},
            {'match': {'urlPattern': 'http://localhost:1234/v[1]/x'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/v[2]/x'}, 'edit': {'method': 'PUT'}},
        ])
        self.assertEqual(rules.cdp_patterns(), [
            {'urlPattern': 'http://localhost:1234/api/*', 'requestStage': 'Request'},
            {'urlPattern': 'http://localhost:1234/v*/x', 'requestStage': 'Request'},
        ])

    def test_exhausted_tracks_all_rules_and_max_matches(self):
        rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/api/a*'}, 'edit': {'method': 'PUT'}, 'maxMatches': 2},
            {'match': {'urlPattern': 'http://localhost:1234/api/b*'}, 'edit': {'method': 'PUT'}, 'maxMatches': 1},
        ])
        self.assertFalse(rules.exhausted())
        rules.apply(event(url='http://localhost:1234/api/a1'))
        self.assertFalse(rules.exhausted())
        rules.apply(event(url='http://localhost:1234/api/a2'))
        self.assertFalse(rules.exhausted())
        rules.apply(event(url='http://localhost:1234/api/b1'))
        self.assertTrue(rules.exhausted())


class Socket:
    def __init__(self, refuse_continue=False, refuse_enable=False, refuse_attach=False,
                 error_code=None, error_data=None, drop_methods=None, close_on_methods=None):
        self.incoming = queue.Queue()
        self.sent = []
        self.closed = False
        self.refuse_continue = refuse_continue
        self.refuse_enable = refuse_enable
        self.refuse_attach = refuse_attach
        self.error_code = error_code
        self.error_data = error_data
        self.drop_methods = set(drop_methods or ())
        self.close_on_methods = set(close_on_methods or ())
        self.continued = threading.Event()
        self.disabled = threading.Event()

    def _error_payload(self, message):
        err = {'message': message}
        if self.error_code is not None:
            err['code'] = self.error_code
        if self.error_data is not None:
            err['data'] = self.error_data
        return err

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        method = msg['method']
        if method in self.close_on_methods:
            self.close()
            return
        if method in self.drop_methods:
            return
        result = {'sessionId': 'owned-session'} if method == 'Target.attachToTarget' else {}
        reply = {'id': msg['id'], 'result': result}
        if method == 'Target.attachToTarget' and self.refuse_attach:
            reply = {'id': msg['id'], 'error': self._error_payload('sensitive attach error')}
        elif method == 'Fetch.continueRequest' and self.refuse_continue:
            reply = {'id': msg['id'], 'error': self._error_payload('sensitive untrusted error')}
        elif method == 'Fetch.enable' and self.refuse_enable:
            reply = {'id': msg['id'], 'error': self._error_payload('cannot enable fetch')}
        self.incoming.put(json.dumps(reply))
        if method == 'Fetch.continueRequest':
            self.continued.set()
        elif method == 'Fetch.disable':
            self.disabled.set()

    def __iter__(self):
        while True:
            value = self.incoming.get()
            if value is None:
                return
            yield value

    def close(self):
        self.closed = True
        self.incoming.put(None)

    def paused(self, session='owned-session', ev=None):
        self.incoming.put(json.dumps({'method': 'Fetch.requestPaused', 'sessionId': session, 'params': ev or event()}))


class Transport(unittest.TestCase):
    def make(self, socket, rules=None):
        rules = rules or [{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'postData': 'private-body'}}]
        with patch('websockets.sync.client.connect', return_value=socket):
            return Interceptor('ws://127.0.0.1:9333/devtools/browser/id', 'owned-target', rules)

    def test_attaches_exact_target_ignores_foreign_events_and_disables_on_close(self):
        socket = Socket()
        editor = self.make(socket)
        try:
            socket.paused('foreign-session')
            socket.paused()
            self.assertTrue(socket.continued.wait(2))
        finally:
            editor.close()
        self.assertFalse(editor.status()['active'])
        self.assertEqual(socket.sent[0]['params'], {'targetId': 'owned-target', 'flatten': True})
        self.assertTrue(all(m['sessionId'] == 'owned-session' for m in socket.sent[1:]))
        self.assertEqual([m['method'] for m in socket.sent], ['Target.attachToTarget', 'Fetch.enable', 'Fetch.continueRequest', 'Fetch.disable'])
        self.assertTrue(socket.closed)
        self.assertEqual(editor.status()['events'][0]['outcome'], 'continued')
        self.assertNotIn('private', str(editor.status()))

    def test_failed_continuation_disconnects_without_retry_or_secret_error(self):
        socket = Socket(refuse_continue=True)
        editor = self.make(socket)
        socket.paused()
        editor.thread.join(2)
        self.assertFalse(editor.thread.is_alive())
        self.assertTrue(socket.closed)
        self.assertEqual(editor.status()['events'][0]['outcome'], 'uncertain')
        self.assertNotIn('sensitive', str(editor.status()))
        self.assertEqual(sum(m['method'] == 'Fetch.continueRequest' for m in socket.sent), 1)

    def test_detached_target_is_not_reported_active(self):
        socket = Socket()
        editor = self.make(socket)
        socket.incoming.put(json.dumps({'method': 'Target.detachedFromTarget', 'params': {'sessionId': 'owned-session'}}))
        editor.thread.join(2)
        self.assertFalse(editor.status()['active'])
        self.assertTrue(socket.closed)

    def test_fetch_enable_uses_deduplicated_rule_patterns_and_preserves_last_resource_type_diagnostic(self):
        socket = Socket()
        rules = [
            {'match': {'urlPattern': 'http://localhost:1234/api/save*', 'resourceType': 'Fetch'}, 'edit': {'postData': 'edited'}},
            {'match': {'urlPattern': 'http://localhost:1234/api/save*', 'method': 'PUT'}, 'edit': {'postData': 'edited2'}},
        ]
        editor = self.make(socket, rules)
        try:
            enable = socket.sent[1]
            self.assertEqual(enable['method'], 'Fetch.enable')
            self.assertEqual(enable['params'], {'patterns': [{'urlPattern': 'http://localhost:1234/api/save*', 'requestStage': 'Request'}]})
            self.assertNotIn('resourceType', enable['params']['patterns'][0])
            # Unrelated subresources are excluded from Fetch.enable patterns, while an XHR mismatch on the target URL is still observed.
            socket.paused(ev=event(url='http://localhost:1234/api/save', method='POST', kind='XHR'))
            self.assertTrue(socket.continued.wait(2))
            status = editor.status()
            self.assertEqual(status['observed'], 1)
            self.assertEqual(status['lastResourceType'], 'XHR')
            self.assertEqual(status['matches'], [0, 0])
            self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)
        finally:
            editor.close()
        self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 1)

    def test_exhaustion_disables_fetch_once_before_close_and_keeps_journal_readable(self):
        socket = Socket()
        rules = [{'match': {'urlPattern': 'http://localhost:1234/api/save*'}, 'edit': {'postData': 'edited'}, 'maxMatches': 2}]
        editor = self.make(socket, rules)
        try:
            socket.paused(ev=event(url='http://localhost:1234/api/save'))
            self.assertTrue(socket.continued.wait(2))
            self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)
            socket.continued.clear()
            socket.paused(ev=event(url='http://localhost:1234/api/save'))
            self.assertTrue(socket.disabled.wait(2))
            status = editor.status()
            self.assertTrue(status['active'])
            self.assertEqual(status['matches'], [2])
            self.assertEqual([item['outcome'] for item in status['events']], ['continued', 'continued'])
            self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 1)
        finally:
            editor.close()
        self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 1)
        self.assertEqual([m['method'] for m in socket.sent], [
            'Target.attachToTarget', 'Fetch.enable', 'Fetch.continueRequest', 'Fetch.continueRequest', 'Fetch.disable'
        ])

    def test_failed_final_continuation_disconnects_without_fetch_disable(self):
        socket = Socket(refuse_continue=True)
        editor = self.make(socket)
        socket.paused()
        editor.thread.join(2)
        self.assertFalse(editor.thread.is_alive())
        self.assertTrue(socket.closed)
        self.assertEqual(editor.status()['events'][0]['outcome'], 'uncertain')
        self.assertEqual(sum(m['method'] == 'Fetch.continueRequest' for m in socket.sent), 1)
        self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)

    def test_failed_fetch_enable_closes_without_fetch_disable(self):
        socket = Socket(refuse_enable=True)
        with self.assertRaises(RuntimeError):
            self.make(socket)
        self.assertTrue(socket.closed)
        self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)

    def test_failed_setup_reports_cdp_method_and_safe_reason_without_leaking_text(self):
        cases = [
            ('attach cdp code', Socket(refuse_attach=True, error_code=-32000, error_data='secret attach data'),
             ('Target.attachToTarget', '-32000'), ('sensitive', 'secret')),
            ('enable cdp code', Socket(refuse_enable=True, error_code=-32602, error_data='secret enable data'),
             ('Fetch.enable', '-32602'), ('cannot enable', 'secret')),
            ('enable bool code ignored', Socket(refuse_enable=True, error_code=True, error_data='secret bool data'),
             ('Fetch.enable', 'CDP error'), ('True', 'cannot enable', 'secret')),
            ('attach closed', Socket(close_on_methods={'Target.attachToTarget'}),
             ('Target.attachToTarget', 'connection closed'), ()),
            ('enable closed', Socket(close_on_methods={'Fetch.enable'}),
             ('Fetch.enable', 'connection closed'), ()),
        ]
        for label, socket, expected, forbidden in cases:
            with self.subTest(case=label):
                with self.assertRaises(RuntimeError) as ctx:
                    self.make(socket)
                message = str(ctx.exception)
                for part in expected:
                    self.assertIn(part, message)
                for secret in forbidden:
                    self.assertNotIn(secret, message)
                self.assertTrue(socket.closed)
                self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)

        for method in ('Target.attachToTarget', 'Fetch.enable'):
            with self.subTest(timeout=method), patch.object(interception, 'SETUP_TIMEOUT', 0.05):
                socket = Socket(drop_methods={method})
                with self.assertRaises(RuntimeError) as ctx:
                    self.make(socket)
                message = str(ctx.exception)
                self.assertIn(method, message)
                self.assertIn('timed out', message)
                self.assertTrue(socket.closed)
                self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)

    def test_failed_continuation_reports_safe_code_or_closed_without_leaking_text(self):
        socket = Socket(refuse_continue=True, error_code=-32000, error_data='secret continue data')
        editor = self.make(socket)
        socket.paused()
        editor.thread.join(2)
        self.assertFalse(editor.thread.is_alive())
        self.assertTrue(socket.closed)
        status = editor.status()
        self.assertEqual(status['events'][0]['outcome'], 'uncertain')
        self.assertIn('Fetch.continueRequest', status['error'])
        self.assertIn('-32000', status['error'])
        self.assertNotIn('sensitive', str(status))
        self.assertNotIn('secret', str(status))
        self.assertEqual(sum(m['method'] == 'Fetch.continueRequest' for m in socket.sent), 1)

        closed_socket = Socket(close_on_methods={'Fetch.continueRequest'})
        editor2 = self.make(closed_socket)
        closed_socket.paused()
        editor2.thread.join(2)
        self.assertFalse(editor2.thread.is_alive())
        self.assertTrue(closed_socket.closed)
        status2 = editor2.status()
        self.assertEqual(status2['events'][0]['outcome'], 'uncertain')
        self.assertIn('Fetch.continueRequest', status2['error'])
        self.assertIn('connection closed', status2['error'])
        self.assertEqual(sum(m['method'] == 'Fetch.continueRequest' for m in closed_socket.sent), 1)


if __name__ == '__main__':
    unittest.main()
