import io
import json
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import server


def lead(**changes):
    return {'requestId': str(uuid.uuid4()), 'name': 'Тестовый гость', 'phone': '0000000000',
            'interest': 'Сувениры', 'message': 'Тест', **changes}


class MemoryYonote(server.Yonote):
    def __init__(self):
        super().__init__({'YONOTE_API_KEY': 'FAKE_TEST_KEY'})
        self.document = {'id': 'doc-1', 'title': 'База клиентов', 'collectionId': 'c-1',
                         'text': 'Вводный текст.\n', 'revision': 4, 'type': 'document'}
        self.calls = []
        self.fail = False
        self.ambiguous = False
        self.lost_response = False

    def call(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        if self.fail:
            raise server.Problem('network', 'Сервис недоступен.')
        if endpoint == 'collections.list':
            return {'data': [{'id': 'other', 'name': 'Клиенты — Тихий свет'}, {'id': 'c-1', 'name': 'Мастерская'}]}
        if endpoint == 'documents.list':
            assert payload['collectionId'] == 'c-1'
            docs = [dict(self.document)]
            if self.ambiguous:
                docs.append({**self.document, 'id': 'doc-2'})
            return {'data': docs}
        if endpoint == 'documents.info':
            return {'data': {'documents': [dict(self.document)]}}
        if endpoint == 'v2/documents/doc-1':
            assert payload['lastRevision'] == self.document['revision']
            assert payload['type'] == 'document'
            assert 'publish' not in payload
            self.document['text'] = payload['text']
            self.document['revision'] += 1
            if self.lost_response:
                self.lost_response = False
                raise server.Problem('network', 'Ответ потерян.')
            return {'ok': True}
        raise AssertionError(endpoint)


class TableTests(unittest.TestCase):
    def test_append_preserves_text_and_existing_rows(self):
        client = MemoryYonote()
        a, b = lead(), lead()
        client.save(a)
        client.document['text'] += '\nЗаметки после таблицы.\n'
        client.save(b)
        content = client.document['text']
        self.assertTrue(content.startswith('Вводный текст.'))
        self.assertTrue(content.endswith('Заметки после таблицы.\n'))
        self.assertEqual(content.count(server.HEADER), 1)
        self.assertIn(a['requestId'], content)
        self.assertIn(b['requestId'], content)

    def test_timeout_retry_is_idempotent(self):
        client = MemoryYonote()
        data = lead()
        client.lost_response = True
        with self.assertRaises(server.Problem):
            client.save(data)
        client.save(data)
        self.assertEqual(client.document['text'].count(data['requestId']), 1)
        self.assertEqual(client.document['revision'], 5)

    def test_changed_payload_same_id_is_refused(self):
        client = MemoryYonote()
        data = lead()
        client.save(data)
        with self.assertRaises(server.Problem):
            client.save({**data, 'name': 'Другое имя'})

    def test_markup_cannot_create_columns_or_html(self):
        data = lead(message='<script>alert(1)</script> | [x](https://bad.test)\nНовая строка')
        content, _ = server.add_row('', data)
        row = content.splitlines()[-1]
        self.assertEqual(row.count('|'), 7)
        self.assertNotIn('<script>', row)
        self.assertNotIn('[x]', row)
        self.assertEqual(len(content.splitlines()), 3)

    def test_wrong_schema_and_native_database_are_not_overwritten(self):
        client = MemoryYonote()
        for changes in [{'type': 'database'}, {'text': '| Другой столбец |\n| --- |\n'}, {'revision': None}]:
            before = dict(client.document)
            client.document.update(changes)
            with self.assertRaises(server.Problem):
                client.save(lead())
            self.assertFalse(any(x[0].startswith('v2/') for x in client.calls))
            client.document = before

    def test_ambiguity_fails_closed(self):
        client = MemoryYonote()
        client.ambiguous = True
        with self.assertRaises(server.Problem):
            client.save(lead())

    def test_validation(self):
        for changes in [{'phone': 'abc'}, {'phone': '1'}, {'name': ''}, {'name': 'x' * 101},
                        {'message': 'x' * 2001}, {'interest': 'wrong'}, {'requestId': '../secret'}]:
            with self.subTest(changes=changes), self.assertRaises(server.Problem):
                server.validate(lead(**changes))

    def test_transport_headers_payload_and_error_redaction(self):
        client = server.Yonote({'YONOTE_API_KEY': 'FAKE_TEST_KEY'})
        observed = []
        def fake_open(request, timeout):
            observed.append(request)
            return io.BytesIO(b'{"ok":true,"data":[]}')
        with patch.object(client.opener, 'open', side_effect=fake_open):
            client.call('collections.list', {'limit': 100})
        request = observed[0]
        self.assertEqual(request.full_url, 'https://app.yonote.ru/api/collections.list')
        self.assertEqual(request.get_header('Authorization'), 'Bearer FAKE_TEST_KEY')
        self.assertEqual(json.loads(request.data), {'limit': 100})
        with patch.object(client.opener, 'open', side_effect=HTTPError(request.full_url, 401, 'FAKE_TEST_KEY', {}, None)):
            with self.assertRaises(server.Problem) as failure:
                client.call('collections.list', {})
        self.assertNotIn('FAKE_TEST_KEY', str(failure.exception))
        self.assertIsNone(server.NoRedirect().redirect_request(None, None, None, None, None, 'https://bad.test'))

    def test_key_required_and_https_only(self):
        for settings in [{}, {'YONOTE_API_KEY': 'test', 'YONOTE_API_URL': 'http://example.test/api'},
                         {'YONOTE_API_KEY': 'test', 'YONOTE_API_URL': 'https://user:pass@example.test/api'}]:
            with self.assertRaises(server.Problem):
                server.Yonote(settings)


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = MemoryYonote()
        cls.http = server.AppServer(('127.0.0.1', 0), lambda: cls.client)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = 'http://127.0.0.1:' + str(cls.http.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()

    def setUp(self):
        self.client.fail = False
        self.http.attempts.clear()

    def request(self, path, data=None, origin=None):
        headers = {}
        if data is not None:
            data = json.dumps(data).encode()
            headers = {'Content-Type': 'application/json', 'Origin': origin or self.base}
        try:
            with urlopen(Request(self.base + path, data, headers), timeout=10) as response:
                return response.status, response.read()
        except HTTPError as exc:
            return exc.code, exc.read()

    def test_secret_and_arbitrary_files_never_served(self):
        for path in ['/.private/yonote.env', '/%2eprivate/yonote.env', '/server.py', '/yonote.env.example', '/%2e%2e/Forest/AGENTS.md']:
            self.assertEqual(self.request(path)[0], 404)

    def test_success_and_failure(self):
        status, raw = self.request('/api/leads', lead())
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)['ok'])
        self.client.fail = True
        status, raw = self.request('/api/leads', lead())
        self.assertEqual(status, 503)
        self.assertFalse(json.loads(raw)['ok'])

    def test_cross_origin_and_invalid_input(self):
        self.assertEqual(self.request('/api/leads', lead(), 'https://bad.test')[0], 403)
        self.assertEqual(self.request('/api/leads', lead(phone='abc'))[0], 400)

    def test_concurrent_requests_both_recorded(self):
        a, b = lead(), lead()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda data: self.request('/api/leads', data), [a, b]))
        self.assertEqual([x[0] for x in results], [200, 200])
        self.assertIn(a['requestId'], self.client.document['text'])
        self.assertIn(b['requestId'], self.client.document['text'])

    def test_rate_limit(self):
        self.http.attempts[:] = [server.time.monotonic()] * 10
        self.assertEqual(self.request('/api/leads', lead())[0], 429)


if __name__ == '__main__':
    unittest.main()
