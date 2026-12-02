"""Local landing server. Python 3.11+, standard library only.

API contract: https://yonote.ru/developers?v=1 and ?v=2 (2026-12-02).
Serves an explicit HTML allowlist; never serves configuration or directories.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

ROOT = Path(__file__).resolve().parent
HTML = 'Лесная_мастерская_ЖЛ.html'
SECRET = ROOT / '.private' / 'yonote.env'
INTERESTS = {'Детские игрушки', 'Интерьерный декор', 'Наборы для творчества',
             'Садовый декор', 'Сувениры', 'Предметы быта', 'Вопрос об активностях'}
COLUMNS = ['ID заявки', 'Дата (МСК)', 'Имя', 'Телефон', 'Интерес', 'Комментарий']
HEADER = '| ' + ' | '.join(COLUMNS) + ' |'
SEPARATOR = '| ' + ' | '.join(['---'] * len(COLUMNS)) + ' |'


class Problem(Exception):
    def __init__(self, code, message, status=503):
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


def config():
    result = {}
    if SECRET.exists():
        for line in SECRET.read_text(encoding='utf-8-sig').splitlines():
            if line.strip() and not line.lstrip().startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                result[key.strip()] = value.strip().strip('\"').strip("'")
    for key in ('YONOTE_API_KEY', 'YONOTE_API_URL', 'YONOTE_DOCUMENT_ID'):
        if key in os.environ:
            result[key] = os.environ[key]
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Never forward Authorization to another host.


class Yonote:
    def __init__(self, settings):
        self.key = settings.get('YONOTE_API_KEY', '')
        self.base = settings.get('YONOTE_API_URL', 'https://app.yonote.ru/api').rstrip('/')
        self.document_id = settings.get('YONOTE_DOCUMENT_ID', '')
        parsed = urlsplit(self.base)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or
                parsed.password or parsed.query or parsed.fragment or parsed.path != '/api'):
            raise Problem('configuration', 'Проверьте HTTPS-адрес API в yonote.env.')
        if not self.key or '\n' in self.key or '\r' in self.key:
            raise Problem('configuration', 'Приём заявок ещё не подключён. Попробуйте позже.')
        self.opener = build_opener(NoRedirect())

    def call(self, endpoint, payload):
        request = Request(self.base + '/' + endpoint,
                          json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                          {'Authorization': 'Bearer ' + self.key,
                           'Content-Type': 'application/json', 'Accept': 'application/json'},
                          method='POST')
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise Problem('upstream_size', 'Не удалось обработать ответ сервиса.')
                result = json.loads(raw)
            if not isinstance(result, dict) or result.get('ok') is False:
                raise Problem('upstream', 'Сервис не подтвердил запись заявки. Попробуйте позже.')
            return result
        except HTTPError as exc:
            # Do not log response bodies: they may contain a token or customer data.
            code = 'conflict' if exc.code in (409, 412) else 'upstream_http_' + str(exc.code)
            raise Problem(code, 'Не удалось записать заявку. Данные сохранены в форме; попробуйте ещё раз.') from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise Problem('network', 'Нет подтверждения записи. Повторите отправку без изменения данных — номер заявки сохранится.') from None

    def listing(self, endpoint, **filters):
        result = []
        for offset in range(0, 10000, 100):
            response = self.call(endpoint, {**filters, 'offset': offset, 'limit': 100})
            batch = response.get('data')
            if not isinstance(batch, list):
                raise Problem('api_format', 'Формат ответа Yonote требует проверки настройки.')
            result.extend(batch)
            if not batch or (len(batch) < 100 and not response.get('pagination', {}).get('nextPath')):
                return result
        raise Problem('pagination', 'Не удалось однозначно определить страницу для заявок.')

    def destination(self):
        collections = [x for x in self.listing('collections.list') if x.get('name') == 'Мастерская']
        if len(collections) != 1:
            raise Problem('collection', 'Приём заявок временно недоступен: проверьте коллекцию «Мастерская».')
        collection_id = collections[0]['id']
        if self.document_id:
            document_id = self.document_id
        else:
            docs = [x for x in self.listing('documents.list', collectionId=collection_id)
                    if x.get('title') == 'База клиентов' and x.get('collectionId') == collection_id]
            if len(docs) != 1:
                raise Problem('document', 'Приём заявок временно недоступен: проверьте страницу «База клиентов».')
            document_id = docs[0]['id']
        response = self.call('documents.info', {'id': document_id})
        data = response.get('data', {})
        if isinstance(data, dict) and 'documents' in data:
            candidates = [x for x in data['documents'] if x.get('id') == document_id or x.get('urlId') == document_id]
            data = candidates[0] if len(candidates) == 1 else {}
        if (not isinstance(data, dict) or data.get('collectionId') != collection_id or
                data.get('title') != 'База клиентов' or data.get('archivedAt') or data.get('deletedAt')):
            raise Problem('destination', 'Страница для заявок не соответствует настройке.')
        if data.get('type', 'document') != 'document':
            raise Problem('table_type', 'Нужна настройка формата таблицы Yonote. Заявка пока не отправлена.')
        if not isinstance(data.get('text'), str) or type(data.get('revision')) is not int:
            raise Problem('revision', 'Не удалось прочитать страницу и её версию. Запись остановлена.')
        return data

    def save(self, lead):
        document = self.destination()
        updated, duplicate = add_row(document['text'], lead)
        if duplicate:
            return
        # Revision is supplied to avoid silently replacing a concurrent edit.
        response = self.call('v2/documents/' + document['id'], {
            'type': 'document', 'text': updated, 'lastRevision': document['revision']})
        if response.get('ok') is not True:
            raise Problem('unconfirmed', 'Сервис не подтвердил запись. Повторите отправку без изменения данных.')


def validate(payload):
    if not isinstance(payload, dict):
        raise Problem('validation', 'Проверьте данные формы.', 400)
    lead = {}
    for field, minimum, maximum in [('name', 1, 100), ('phone', 7, 40),
                                    ('interest', 1, 80), ('message', 0, 2000)]:
        value = payload.get(field, '')
        if not isinstance(value, str):
            raise Problem('validation', 'Проверьте данные формы.', 400)
        value = value.strip()
        if not minimum <= len(value) <= maximum or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', value):
            raise Problem('validation', 'Проверьте длину и заполнение полей.', 400)
        lead[field] = value
    if not re.fullmatch(r'\+?[0-9 ()-]+', lead['phone']) or not 7 <= len(re.sub(r'\D', '', lead['phone'])) <= 15:
        raise Problem('validation', 'Введите телефон: от 7 до 15 цифр.', 400)
    if lead['interest'] not in INTERESTS:
        raise Problem('validation', 'Выберите направление из списка.', 400)
    try:
        lead['requestId'] = str(uuid.UUID(payload.get('requestId', '')))
    except (ValueError, TypeError, AttributeError):
        raise Problem('validation', 'Обновите страницу и повторите отправку.', 400) from None
    return lead


def cell(value):
    # Encode Markdown/HTML syntax; never interpret customer text as links or markup.
    value = ' '.join(value.split())
    return ''.join('&#' + str(ord(c)) + ';' if c in '&<>|\\`*_[]!{}~' else c for c in value) or '—'


def add_row(text, lead):
    lines = text.splitlines()
    def cells(line):
        return [x.strip() for x in line.strip().strip('|').split('|')]
    headers = [i for i, line in enumerate(lines) if cells(line) == COLUMNS]
    if len(headers) > 1:
        raise Problem('tables', 'На странице несколько таблиц заявок. Проверьте настройку.')
    if headers:
        start = headers[0]
        if start + 1 >= len(lines) or not re.fullmatch(r'[|\s:-]+', lines[start + 1]):
            raise Problem('table_format', 'Проверьте заголовок таблицы заявок в Yonote.')
        end = start + 2
        while end < len(lines) and lines[end].lstrip().startswith('|'):
            if cells(lines[end])[0] == lead['requestId']:
                old = cells(lines[end])
                expected = [cell(lead[key]) for key in ('name', 'phone', 'interest', 'message')]
                if old[2:] != expected:
                    raise Problem('request_conflict', 'Номер заявки уже использован для других данных. Обновите страницу.', 409)
                return text, True
            end += 1
    else:
        # Do not silently add a second table beside an existing unknown schema.
        if any(re.match(r'^\s*\|?.*\|.*', line) for line in lines):
            raise Problem('table_schema', 'Столбцы существующей таблицы требуют настройки.')
        if text.strip():
            lines += ['', '## Заявки с сайта', '']
        lines += [HEADER, SEPARATOR]
        end = len(lines)
    stamp = datetime.now(timezone(timedelta(hours=3))).strftime('%d.%m.%Y %H:%M:%S')
    values = [lead['requestId'], stamp] + [lead[k] for k in ('name', 'phone', 'interest', 'message')]
    lines.insert(end, '| ' + ' | '.join(cell(v) for v in values) + ' |')
    return '\n'.join(lines) + '\n', False


class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address, client_factory=None):
        super().__init__(address, Handler)
        self.client_factory = client_factory or (lambda: Yonote(config()))
        self.write_lock = threading.Lock()
        self.rate_lock = threading.Lock()
        self.attempts = []


class Handler(BaseHTTPRequestHandler):
    server_version = 'Workshop'
    def log_message(self, *args):
        pass  # No customer data, URL/query strings or keys in access logs.

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def reply(self, status, data, mime='application/json; charset=utf-8'):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def host_allowed(self):
        return self.headers.get('Host') in {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}

    def do_GET(self):
        if not self.host_allowed():
            return self.reply(403, {'ok': False})
        if unquote(urlsplit(self.path).path) in ('/', '/' + HTML):
            return self.reply(200, (ROOT / HTML).read_bytes(), 'text/html; charset=utf-8')
        self.reply(404, {'ok': False})

    def do_POST(self):
        if self.path != '/api/leads':
            return self.reply(404, {'ok': False})
        if (not self.host_allowed() or
                self.headers.get('Origin') != 'http://' + self.headers.get('Host', '') or
                self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json'):
            return self.reply(403, {'ok': False, 'message': 'Отправляйте заявку через форму сайта.'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 16384 or self.headers.get('Transfer-Encoding'):
                raise Problem('size', 'Слишком большой запрос.', 413)
            try:
                payload = json.loads(self.rfile.read(length))
            except (ValueError, UnicodeError):
                raise Problem('json', 'Не удалось прочитать форму.', 400) from None
            lead = validate(payload)
            with self.server.rate_lock:
                now = time.monotonic()
                self.server.attempts = [x for x in self.server.attempts if now - x < 60]
                if len(self.server.attempts) >= 10:
                    raise Problem('rate', 'Слишком много попыток. Подождите минуту.', 429)
                self.server.attempts.append(now)
            if not self.server.write_lock.acquire(timeout=1):
                raise Problem('busy', 'Сервис занят. Повторите отправку через несколько секунд.')
            try:
                self.server.client_factory().save(lead)
            finally:
                self.server.write_lock.release()
            self.reply(200, {'ok': True, 'requestId': lead['requestId'], 'message': 'Заявка отправлена. Спасибо! Менеджер свяжется с вами.'})
        except Problem as exc:
            print('Заявка: ' + exc.code, flush=True)  # Only an internal error code.
            self.reply(exc.status, {'ok': False, 'message': exc.message})
        except Exception:
            print('Заявка: internal_error', flush=True)
            self.reply(500, {'ok': False, 'message': 'Не удалось подтвердить отправку. Попробуйте позже.'})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true', help='Read-only destination check')
    parser.add_argument('--port', type=int, default=8767)
    args = parser.parse_args()
    if args.check:
        try:
            doc = Yonote(config()).destination()
            # Validate schema without saving any data.
            add_row(doc['text'], {'requestId': str(uuid.uuid4()), 'name': 'Проверка',
                                 'phone': '0000000', 'interest': 'Сувениры', 'message': ''})
            print('Страница и формат таблицы найдены. Запись не выполнялась.')
        except Problem as exc:
            print('Проверка: ' + exc.code + '. ' + exc.message)
            raise SystemExit(1)
        return
    server = AppServer(('127.0.0.1', args.port))
    print(f'Сайт: http://127.0.0.1:{args.port}/', flush=True)
    print('Остановка: Ctrl+C. Ключ читается из .private/yonote.env.', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
