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
        method, patch, record = rules.apply(event())
        self.assertEqual(method, 'Fetch.continueRequest')
        self.assertEqual(patch['requestId'], 'r1')
        self.assertEqual(patch['method'], 'PUT')
        self.assertEqual(base64.b64decode(patch['postData']).decode(), 'á changed')
        self.assertEqual(patch['headers'], [{'name': 'Authorization', 'value': 'private'}, {'name': 'X-Test', 'value': 'new'}])
        self.assertEqual(record['url'], 'http://localhost:1234/api/save')
        self.assertEqual(record['action'], 'edit')
        self.assertNotIn('private', str(record))
        self.assertNotIn('changed', str(record))
        self.assertEqual(rules.apply(event())[1], {'requestId': 'r1'}, 'default limit is one')

    def test_all_filters_and_rule_precedence(self):
        config = {'match': {'urlPattern': 'http://localhost:1234/api/*', 'urlContains': '/save', 'method': 'POST', 'resourceType': 'Fetch'}, 'edit': {'postData': 'edited'}, 'maxMatches': 2}
        rules = RuleSet([config, {**config, 'edit': {'postData': 'second'}}])
        for ev in [event(url='http://localhost:1234/other'), event(method='GET'), event(kind='Document'), event(url='http://localhost:1234/api/items')]:
            self.assertEqual(rules.apply(ev)[1], {'requestId': 'r1'})
        self.assertEqual(rules.apply(event())[2]['rule'], 0)
        self.assertEqual(rules.apply(event())[2]['rule'], 0)
        self.assertEqual(rules.apply(event())[2]['rule'], 1)

    def test_cross_origin_edit_is_skipped_and_original_continues(self):
        rules = RuleSet([{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'url': 'http://localhost:9876/steal'}}])
        method, patch, record = rules.apply(event())
        self.assertEqual(method, 'Fetch.continueRequest')
        self.assertEqual(patch, {'requestId': 'r1'})
        self.assertEqual(record['outcome'], 'skipped_cross_origin')
        self.assertNotIn('steal', str(record))

    def test_same_origin_url_and_empty_body_are_valid(self):
        rules = RuleSet([{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'url': 'http://localhost:1234/new', 'postData': ''}}])
        method, patch, _ = rules.apply(event())
        self.assertEqual(method, 'Fetch.continueRequest')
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
        self.assertEqual(rules.apply(event(url='http://localhost:1234/api/v3/save'))[1], {'requestId': 'r1'})
        self.assertEqual(rules.apply(event(url='http://localhost:1234/api/v2/save'))[1]['method'], 'PUT')

    def test_cdp_patterns_deduplicates_and_subsumes_when_untyped(self):
        rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'resourceType': 'Fetch'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'method': 'POST'}, 'edit': {'method': 'PATCH'}},
            {'match': {'urlPattern': 'http://localhost:1234/rev/*'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/rev/*', 'resourceType': 'Image'}, 'edit': {'method': 'PATCH'}},
            {'match': {'urlPattern': 'http://localhost:1234/v[1]/x', 'resourceType': 'XHR'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/v[2]/x'}, 'edit': {'method': 'PUT'}},
        ])
        self.assertEqual(rules.cdp_patterns(), [
            {'urlPattern': 'http://localhost:1234/api/*', 'requestStage': 'Request'},
            {'urlPattern': 'http://localhost:1234/rev/*', 'requestStage': 'Request'},
            {'urlPattern': 'http://localhost:1234/v*/x', 'requestStage': 'Request'},
        ])

    def test_cdp_patterns_includes_recognized_resource_type_and_expands_fetch(self):
        xhr_rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'resourceType': 'XHR'}, 'edit': {'method': 'PUT'}},
        ])
        self.assertEqual(xhr_rules.cdp_patterns(), [
            {'urlPattern': 'http://localhost:1234/api/*', 'requestStage': 'Request', 'resourceType': 'XHR'},
        ])

        fetch_rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'resourceType': 'Fetch'}, 'edit': {'method': 'PUT'}},
        ])
        self.assertEqual(fetch_rules.cdp_patterns(), [
            {'urlPattern': 'http://localhost:1234/api/*', 'requestStage': 'Request', 'resourceType': 'Fetch'},
            {'urlPattern': 'http://localhost:1234/api/*', 'requestStage': 'Request', 'resourceType': 'XHR'},
        ])

    def test_cdp_patterns_deduplicates_resource_types_across_rules(self):
        rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'resourceType': 'Fetch'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'resourceType': 'XHR'}, 'edit': {'method': 'PATCH'}},
            {'match': {'urlPattern': 'http://localhost:1234/static/*', 'resourceType': 'Script'}, 'edit': {'method': 'GET'}},
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'resourceType': 'Image'}, 'edit': {'method': 'GET'}},
            {'match': {'urlPattern': 'http://localhost:1234/api/*', 'resourceType': 'Image'}, 'edit': {'method': 'HEAD'}},
            {'match': {'urlPattern': 'http://localhost:1234/v[1]/x', 'resourceType': 'XHR'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/v[2]/x', 'resourceType': 'Fetch'}, 'edit': {'method': 'PUT'}},
        ])
        self.assertEqual(rules.cdp_patterns(), [
            {'urlPattern': 'http://localhost:1234/api/*', 'requestStage': 'Request', 'resourceType': 'Fetch'},
            {'urlPattern': 'http://localhost:1234/api/*', 'requestStage': 'Request', 'resourceType': 'XHR'},
            {'urlPattern': 'http://localhost:1234/api/*', 'requestStage': 'Request', 'resourceType': 'Image'},
            {'urlPattern': 'http://localhost:1234/static/*', 'requestStage': 'Request', 'resourceType': 'Script'},
            {'urlPattern': 'http://localhost:1234/v*/x', 'requestStage': 'Request', 'resourceType': 'XHR'},
            {'urlPattern': 'http://localhost:1234/v*/x', 'requestStage': 'Request', 'resourceType': 'Fetch'},
        ])

    def test_cdp_patterns_normalizes_case_insensitive_resource_types(self):
        caller_rules = [
            {'match': {'urlPattern': 'http://localhost:1234/xhr/*', 'resourceType': 'xhr'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/fetch/*', 'resourceType': 'fetch'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/csp/*', 'resourceType': 'cspviolationreport'}, 'edit': {'method': 'PUT'}},
        ]
        rules = RuleSet(caller_rules)
        self.assertEqual(caller_rules[0]['match']['resourceType'], 'xhr')
        self.assertEqual(caller_rules[1]['match']['resourceType'], 'fetch')
        self.assertEqual(rules.warnings, [])
        self.assertEqual(rules.cdp_patterns(), [
            {'urlPattern': 'http://localhost:1234/xhr/*', 'requestStage': 'Request', 'resourceType': 'XHR'},
            {'urlPattern': 'http://localhost:1234/fetch/*', 'requestStage': 'Request', 'resourceType': 'Fetch'},
            {'urlPattern': 'http://localhost:1234/fetch/*', 'requestStage': 'Request', 'resourceType': 'XHR'},
            {'urlPattern': 'http://localhost:1234/csp/*', 'requestStage': 'Request', 'resourceType': 'CSPViolationReport'},
        ])
        self.assertEqual(rules.apply(event(url='http://localhost:1234/xhr/a', kind='XHR'))[1]['method'], 'PUT')
        self.assertEqual(rules.apply(event(url='http://localhost:1234/fetch/a', kind='Fetch'))[1]['method'], 'PUT')
        self.assertEqual(rules.apply(event(url='http://localhost:1234/csp/a', kind='CSPViolationReport'))[1]['method'], 'PUT')
        self.assertEqual(rules.apply(event(url='http://localhost:1234/xhr/b', kind='Document'))[1], {'requestId': 'r1'})

    def test_cdp_patterns_falls_back_to_untyped_for_unrecognized_resource_type(self):
        rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/custom/*', 'resourceType': 'SecretCustomType'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/mixed/*', 'resourceType': 'Image'}, 'edit': {'method': 'GET'}},
            {'match': {'urlPattern': 'http://localhost:1234/mixed/*', 'resourceType': 'CustomType'}, 'edit': {'method': 'GET'}},
        ])
        self.assertEqual(rules.cdp_patterns(), [
            {'urlPattern': 'http://localhost:1234/custom/*', 'requestStage': 'Request'},
            {'urlPattern': 'http://localhost:1234/mixed/*', 'requestStage': 'Request'},
        ])
        # RuleSet.apply still enforces exact matching for unrecognized resourceType values.
        self.assertEqual(rules.apply(event(url='http://localhost:1234/custom/a', kind='Fetch'))[1], {'requestId': 'r1'})
        self.assertEqual(rules.apply(event(url='http://localhost:1234/custom/a', kind='SecretCustomType'))[1]['method'], 'PUT')
        self.assertEqual(len(rules.warnings), 2)
        self.assertIn('rules[0]', rules.warnings[0])
        self.assertIn('untyped', rules.warnings[0])
        self.assertIn('rules[2]', rules.warnings[1])
        self.assertNotIn('SecretCustomType', str(rules.warnings))
        self.assertNotIn('CustomType', str(rules.warnings))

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

    def test_fulfill_and_abort_validation_errors_without_leaking_values(self):
        m = {'urlPattern': 'http://localhost:1234/*'}
        valid = {'match': m, 'edit': {'method': 'PUT'}}
        cases = [
            ('missing action', [valid, {'match': m}], ('rules[1]', 'exactly one'), ()),
            ('edit and fulfill', [valid, {'match': m, 'edit': {'method': 'PUT'}, 'fulfill': {'status': 200}}], ('rules[1]', 'exactly one'), ()),
            ('edit and abort', [valid, {'match': m, 'edit': {'method': 'PUT'}, 'abort': True}], ('rules[1]', 'exactly one'), ()),
            ('fulfill and abort', [valid, {'match': m, 'fulfill': {'status': 200}, 'abort': True}], ('rules[1]', 'exactly one'), ()),
            ('all three actions', [valid, {'match': m, 'edit': {'method': 'PUT'}, 'fulfill': {'status': 200}, 'abort': True}], ('rules[1]', 'exactly one'), ()),
            ('fulfill not dict', [valid, {'match': m, 'fulfill': 'secret-str'}], ('rules[1].fulfill', 'dict'), ('secret-str',)),
            ('fulfill unknown key', [valid, {'match': m, 'fulfill': {'status': 200, 'bogus': 1}}], ('rules[1].fulfill', 'bogus'), ()),
            ('fulfill status missing', [valid, {'match': m, 'fulfill': {}}], ('rules[1].fulfill.status', '100', '599'), ()),
            ('fulfill status bool', [valid, {'match': m, 'fulfill': {'status': True}}], ('rules[1].fulfill.status', '100', '599'), ()),
            ('fulfill status low', [valid, {'match': m, 'fulfill': {'status': 99}}], ('rules[1].fulfill.status', '100', '599'), ()),
            ('fulfill status high', [valid, {'match': m, 'fulfill': {'status': 600}}], ('rules[1].fulfill.status', '100', '599'), ()),
            ('fulfill contentType empty', [valid, {'match': m, 'fulfill': {'status': 200, 'contentType': ''}}], ('rules[1].fulfill.contentType', '8192'), ()),
            ('fulfill contentType newline', [valid, {'match': m, 'fulfill': {'status': 200, 'contentType': 'text/plain\nsecret-ct'}}], ('rules[1].fulfill.contentType', '8192'), ('secret-ct',)),
            ('fulfill body non-str', [valid, {'match': m, 'fulfill': {'status': 200, 'body': 123}}], ('rules[1].fulfill.body', '65536'), ()),
            ('fulfill body too long', [valid, {'match': m, 'fulfill': {'status': 200, 'body': 'secret-body' + 'x' * 65536}}], ('rules[1].fulfill.body', '65536'), ('secret-body',)),
            ('fulfill responsePhrase newline', [valid, {'match': m, 'fulfill': {'status': 500, 'responsePhrase': 'secret\nphrase'}}], ('rules[1].fulfill.responsePhrase', '128'), ('secret',)),
            ('fulfill responsePhrase too long', [valid, {'match': m, 'fulfill': {'status': 500, 'responsePhrase': 'secret-' + 'a' * 129}}], ('rules[1].fulfill.responsePhrase', '128'), ('secret-',)),
            ('fulfill headers empty', [valid, {'match': m, 'fulfill': {'status': 200, 'headers': {}}}], ('rules[1].fulfill.headers', '1-32'), ()),
            ('fulfill headers too many', [valid, {'match': m, 'fulfill': {'status': 200, 'headers': {f'X-H-{i}': 'v' for i in range(33)}}}], ('rules[1].fulfill.headers', '1-32'), ()),
            ('fulfill header invalid name', [valid, {'match': m, 'fulfill': {'status': 200, 'headers': {'Bad Header': 'secret-hv'}}}], ('rules[1].fulfill.headers', '1-128'), ('secret-hv',)),
            ('fulfill header duplicate', [valid, {'match': m, 'fulfill': {'status': 200, 'headers': {'X-A': '1', 'x-a': '2'}}}], ('rules[1].fulfill.headers', 'duplicate', 'x-a'), ()),
            ('fulfill header forbidden', [valid, {'match': m, 'fulfill': {'status': 200, 'headers': {'Transfer-Encoding': 'secret-chunked'}}}], ('rules[1].fulfill.headers', 'transfer-encoding'), ('secret-chunked',)),
            ('fulfill header none value', [valid, {'match': m, 'fulfill': {'status': 200, 'headers': {'X-Test': None}}}], ("rules[1].fulfill.headers['X-Test']", '8192'), ()),
            ('fulfill header newline value', [valid, {'match': m, 'fulfill': {'status': 200, 'headers': {'X-Test': 'secret\r\nval'}}}], ("rules[1].fulfill.headers['X-Test']", '8192'), ('secret',)),
            ('fulfill duplicate contentType', [valid, {'match': m, 'fulfill': {'status': 200, 'contentType': 'application/json', 'headers': {'content-type': 'secret/type'}}}], ('rules[1].fulfill', 'contentType', 'Content-Type'), ('secret/type',)),
            ('abort false', [valid, {'match': m, 'abort': False}], ('rules[1].abort', 'True'), ()),
            ('abort int 1', [valid, {'match': m, 'abort': 1}], ('rules[1].abort', 'True'), ()),
            ('abort string', [valid, {'match': m, 'abort': 'secret-reason'}], ('rules[1].abort', 'True'), ('secret-reason',)),
            ('abort unknown key', [valid, {'match': m, 'abort': {'bogus': 1}}], ('rules[1].abort', 'bogus'), ()),
            ('abort unknown errorReason', [valid, {'match': m, 'abort': {'errorReason': 'SecretCustomReason'}}], ('rules[1].abort.errorReason', 'ErrorReason', *sorted(interception.ABORT_REASONS)), ('SecretCustomReason',)),
            ('abort non-str errorReason', [valid, {'match': m, 'abort': {'errorReason': 42}}], ('rules[1].abort.errorReason', 'ErrorReason', *sorted(interception.ABORT_REASONS)), ()),
        ]
        for label, config, expected_parts, forbidden_parts in cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError) as ctx:
                    validate_rules(config)
                message = str(ctx.exception)
                self.assertLess(len(message), 320)
                for part in expected_parts:
                    self.assertIn(part, message)
                for secret in forbidden_parts:
                    self.assertNotIn(secret, message)

    def test_fulfill_apply_builds_base64_body_headers_and_redacted_record(self):
        rules = RuleSet([{'match': {'urlPattern': 'http://localhost:1234/api/*'},
                          'fulfill': {'status': 500, 'contentType': 'application/json', 'headers': {'X-Mock': 'secret-hdr'},
                                      'body': '{"error":"down á"}', 'responsePhrase': 'Internal Stub Error'}}])
        method, params, record = rules.apply(event())
        self.assertEqual(method, 'Fetch.fulfillRequest')
        self.assertEqual(params['requestId'], 'r1')
        self.assertEqual(params['responseCode'], 500)
        self.assertEqual(params['responsePhrase'], 'Internal Stub Error')
        self.assertEqual(params['responseHeaders'], [
            {'name': 'X-Mock', 'value': 'secret-hdr'},
            {'name': 'Content-Type', 'value': 'application/json'},
        ])
        self.assertEqual(base64.b64decode(params['body']).decode('utf-8'), '{"error":"down á"}')
        self.assertEqual(record['action'], 'fulfill')
        self.assertEqual(record['status'], 500)
        self.assertEqual(record['outcome'], 'pending')
        self.assertEqual(record['url'], 'http://localhost:1234/api/save')
        self.assertNotIn('secret-hdr', str(record))
        self.assertNotIn('down', str(record))
        self.assertNotIn('private', str(record))

    def test_fulfill_minimal_and_empty_body(self):
        rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/api/empty'}, 'fulfill': {'status': 204, 'body': ''}},
            {'match': {'urlPattern': 'http://localhost:1234/api/plain'}, 'fulfill': {'status': 200}},
        ])
        m1, p1, r1 = rules.apply(event(url='http://localhost:1234/api/empty'))
        self.assertEqual(m1, 'Fetch.fulfillRequest')
        self.assertEqual(p1, {'requestId': 'r1', 'responseCode': 204, 'body': ''})
        self.assertEqual(r1['status'], 204)

        m2, p2, r2 = rules.apply(event(url='http://localhost:1234/api/plain'))
        self.assertEqual(m2, 'Fetch.fulfillRequest')
        self.assertEqual(p2, {'requestId': 'r1', 'responseCode': 200})
        self.assertNotIn('responseHeaders', p2)
        self.assertNotIn('body', p2)

    def test_abort_apply_defaults_and_custom_reason_and_combined_rules(self):
        rules = RuleSet([
            {'match': {'urlPattern': 'http://localhost:1234/telemetry*'}, 'abort': True},
            {'match': {'urlPattern': 'http://localhost:1234/offline*'}, 'abort': {'errorReason': 'InternetDisconnected'}},
            {'match': {'urlPattern': 'http://localhost:1234/default-dict*'}, 'abort': {}},
            {'match': {'urlPattern': 'http://localhost:1234/api/*'}, 'fulfill': {'status': 503, 'body': 'busy'}},
        ])
        m0, p0, r0 = rules.apply(event(url='http://localhost:1234/telemetry?secret=1'))
        self.assertEqual((m0, p0), ('Fetch.failRequest', {'requestId': 'r1', 'errorReason': 'Failed'}))
        self.assertEqual(r0['action'], 'abort')
        self.assertEqual(r0['errorReason'], 'Failed')
        self.assertNotIn('secret', str(r0))

        m1, p1, r1 = rules.apply(event(url='http://localhost:1234/offline'))
        self.assertEqual((m1, p1), ('Fetch.failRequest', {'requestId': 'r1', 'errorReason': 'InternetDisconnected'}))
        self.assertEqual(r1['errorReason'], 'InternetDisconnected')

        m2, p2, r2 = rules.apply(event(url='http://localhost:1234/default-dict'))
        self.assertEqual((m2, p2), ('Fetch.failRequest', {'requestId': 'r1', 'errorReason': 'Failed'}))
        self.assertEqual(r2['errorReason'], 'Failed')

        m3, p3, r3 = rules.apply(event(url='http://localhost:1234/api/items'))
        self.assertEqual(m3, 'Fetch.fulfillRequest')
        self.assertEqual(p3['responseCode'], 503)
        self.assertTrue(rules.exhausted())


class Socket:
    def __init__(self, refuse_continue=False, refuse_enable=False, refuse_attach=False,
                 error_code=None, error_data=None, drop_methods=None, close_on_methods=None, refuse_methods=None):
        self.incoming = queue.Queue()
        self.sent = []
        self.closed = False
        self.refuse_continue = refuse_continue
        self.refuse_enable = refuse_enable
        self.refuse_attach = refuse_attach
        self.refuse_methods = set(refuse_methods or ())
        self.error_code = error_code
        self.error_data = error_data
        self.drop_methods = set(drop_methods or ())
        self.close_on_methods = set(close_on_methods or ())
        self.continued = threading.Event()
        self.fulfilled = threading.Event()
        self.failed = threading.Event()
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
        elif method in self.refuse_methods:
            reply = {'id': msg['id'], 'error': self._error_payload('sensitive method error')}
        self.incoming.put(json.dumps(reply))
        if method == 'Fetch.continueRequest':
            self.continued.set()
        elif method == 'Fetch.fulfillRequest':
            self.fulfilled.set()
        elif method == 'Fetch.failRequest':
            self.failed.set()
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
        self.assertFalse(editor.status()['fetchEnabled'])
        self.assertTrue(editor.status()['exhausted'])
        self.assertEqual(editor.status()['maxMatches'], [1])
        self.assertEqual(editor.status()['warnings'], [])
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
        self.assertFalse(editor.status()['fetchEnabled'])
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

    def test_fetch_enable_expands_fetch_resource_type_and_reports_xhr_last_resource_type(self):
        socket = Socket()
        rules = [
            {'match': {'urlPattern': 'http://localhost:1234/api/save*', 'resourceType': 'Fetch'}, 'edit': {'postData': 'edited'}},
        ]
        editor = self.make(socket, rules)
        try:
            enable = socket.sent[1]
            self.assertEqual(enable['method'], 'Fetch.enable')
            self.assertEqual(enable['params'], {'patterns': [
                {'urlPattern': 'http://localhost:1234/api/save*', 'requestStage': 'Request', 'resourceType': 'Fetch'},
                {'urlPattern': 'http://localhost:1234/api/save*', 'requestStage': 'Request', 'resourceType': 'XHR'},
            ]})
            socket.paused(ev=event(url='http://localhost:1234/api/save', method='POST', kind='XHR'))
            self.assertTrue(socket.continued.wait(2))
            status = editor.status()
            self.assertEqual(status['observed'], 1)
            self.assertEqual(status['lastResourceType'], 'XHR')
            self.assertEqual(status['matches'], [0])
        finally:
            editor.close()

    def test_exhaustion_disables_fetch_once_before_close_and_keeps_journal_readable(self):
        socket = Socket()
        rules = [{'match': {'urlPattern': 'http://localhost:1234/api/save*'}, 'edit': {'postData': 'edited'}, 'maxMatches': 2}]
        editor = self.make(socket, rules)
        try:
            armed = editor.status()
            self.assertTrue(armed['active'])
            self.assertTrue(armed['fetchEnabled'])
            self.assertFalse(armed['exhausted'])
            self.assertEqual(armed['matches'], [0])
            self.assertEqual(armed['maxMatches'], [2])
            self.assertEqual(armed['warnings'], [])
            socket.paused(ev=event(url='http://localhost:1234/api/save'))
            self.assertTrue(socket.continued.wait(2))
            partial = editor.status()
            self.assertTrue(partial['active'])
            self.assertTrue(partial['fetchEnabled'])
            self.assertFalse(partial['exhausted'])
            self.assertEqual(partial['matches'], [1])
            self.assertEqual(partial['maxMatches'], [2])
            self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)
            socket.continued.clear()
            socket.paused(ev=event(url='http://localhost:1234/api/save'))
            self.assertTrue(socket.disabled.wait(2))
            status = editor.status()
            self.assertTrue(status['active'])
            self.assertFalse(status['fetchEnabled'])
            self.assertTrue(status['exhausted'])
            self.assertEqual(status['matches'], [2])
            self.assertEqual(status['maxMatches'], [2])
            self.assertEqual(status['warnings'], [])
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

    def test_fulfill_and_abort_dispatch_exhaust_and_redact(self):
        socket = Socket()
        rules = [
            {'match': {'urlPattern': 'http://localhost:1234/api/checkout*'},
             'fulfill': {'status': 500, 'contentType': 'application/json', 'headers': {'X-Stub': 'secret-hdr'}, 'body': '{"error":"down á"}'}},
            {'match': {'urlPattern': 'http://localhost:1234/api/items*'},
             'abort': {'errorReason': 'InternetDisconnected'}},
        ]
        editor = self.make(socket, rules)
        try:
            socket.paused(ev=event(url='http://localhost:1234/api/checkout?token=secret-q'))
            self.assertTrue(socket.fulfilled.wait(2))
            self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)

            socket.paused(ev=event(url='http://localhost:1234/api/items?token=secret-q2'))
            self.assertTrue(socket.disabled.wait(2))

            status = editor.status()
            self.assertTrue(status['active'])
            self.assertFalse(status['fetchEnabled'])
            self.assertTrue(status['exhausted'])
            self.assertEqual(status['matches'], [1, 1])
            self.assertEqual(status['maxMatches'], [1, 1])
            self.assertEqual(status['warnings'], [])
            self.assertIn('CDP Fetch dispatch', status['verification'])
            self.assertEqual(len(status['events']), 2)
            self.assertEqual(status['events'][0]['outcome'], 'fulfilled')
            self.assertEqual(status['events'][0]['action'], 'fulfill')
            self.assertEqual(status['events'][0]['status'], 500)
            self.assertEqual(status['events'][1]['outcome'], 'aborted')
            self.assertEqual(status['events'][1]['action'], 'abort')
            self.assertEqual(status['events'][1]['errorReason'], 'InternetDisconnected')
            for secret in ('secret-hdr', 'secret-q', 'down'):
                self.assertNotIn(secret, str(status))
        finally:
            editor.close()

        methods = [m['method'] for m in socket.sent]
        self.assertEqual(methods, ['Target.attachToTarget', 'Fetch.enable', 'Fetch.fulfillRequest', 'Fetch.failRequest', 'Fetch.disable'])
        fulfill_msg = socket.sent[2]
        self.assertEqual(fulfill_msg['params']['responseCode'], 500)
        self.assertEqual(base64.b64decode(fulfill_msg['params']['body']).decode('utf-8'), '{"error":"down á"}')
        self.assertEqual(fulfill_msg['params']['responseHeaders'], [
            {'name': 'X-Stub', 'value': 'secret-hdr'},
            {'name': 'Content-Type', 'value': 'application/json'},
        ])
        fail_msg = socket.sent[3]
        self.assertEqual(fail_msg['params'], {'requestId': 'r1', 'errorReason': 'InternetDisconnected'})

    def test_failed_fulfill_and_abort_disconnect_uncertain_without_retry_or_disable(self):
        for method, rule in (
            ('Fetch.fulfillRequest', {'match': {'urlPattern': 'http://localhost:1234/*'}, 'fulfill': {'status': 500, 'body': 'secret-body'}}),
            ('Fetch.failRequest', {'match': {'urlPattern': 'http://localhost:1234/*'}, 'abort': {'errorReason': 'TimedOut'}}),
        ):
            with self.subTest(method=method):
                socket = Socket(refuse_methods={method}, error_code=-32000, error_data='secret error data')
                editor = self.make(socket, [rule])
                socket.paused()
                editor.thread.join(2)
                self.assertFalse(editor.thread.is_alive())
                self.assertTrue(socket.closed)
                status = editor.status()
                self.assertEqual(status['events'][0]['outcome'], 'uncertain')
                self.assertIn(method, status['error'])
                self.assertIn('-32000', status['error'])
                self.assertNotIn('sensitive', str(status))
                self.assertNotIn('secret', str(status))
                self.assertEqual(sum(m['method'] == method for m in socket.sent), 1)
                self.assertEqual(sum(m['method'] == 'Fetch.disable' for m in socket.sent), 0)

    def test_status_surfaces_unrecognized_resource_type_warnings_without_leaking_value(self):
        socket = Socket()
        rules = [
            {'match': {'urlPattern': 'http://localhost:1234/a/*', 'resourceType': 'xhr'}, 'edit': {'method': 'PUT'}},
            {'match': {'urlPattern': 'http://localhost:1234/b/*', 'resourceType': 'SecretCustomKind'}, 'edit': {'method': 'PUT'}},
        ]
        editor = self.make(socket, rules)
        try:
            enable = socket.sent[1]
            self.assertEqual(enable['method'], 'Fetch.enable')
            self.assertEqual(enable['params'], {'patterns': [
                {'urlPattern': 'http://localhost:1234/a/*', 'requestStage': 'Request', 'resourceType': 'XHR'},
                {'urlPattern': 'http://localhost:1234/b/*', 'requestStage': 'Request'},
            ]})
            status = editor.status()
            self.assertTrue(status['active'])
            self.assertTrue(status['fetchEnabled'])
            self.assertFalse(status['exhausted'])
            self.assertEqual(status['maxMatches'], [1, 1])
            self.assertEqual(len(status['warnings']), 1)
            self.assertIn('rules[1]', status['warnings'][0])
            self.assertNotIn('SecretCustomKind', str(status))
        finally:
            editor.close()


if __name__ == '__main__':
    unittest.main()
