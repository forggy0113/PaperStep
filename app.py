"""Run locally with uv run app.py. One endpoint and one active PDF at a time."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading

import httpx

from paperstep.issues import failure
from paperstep.paper import document
from paperstep.reader import Reader, connect


class ConfigError(ValueError):
    """Safe to print: never include supplied values or exception details."""


def settings(source):
    names = ('API_BASE_URL', 'MODEL', 'API_KEY')
    values = {name: os.environ[name].strip() for name in names if name in os.environ}
    if len(values) < len(names):
        try:
            lines = source.read_text(encoding='utf-8-sig').splitlines()
        except FileNotFoundError:
            lines = []
        except (OSError, UnicodeError):
            raise ConfigError('無法讀取專案設定檔，請確認權限與 UTF-8 編碼。') from None
        # Literal single-line values only. Never run shell syntax or export file contents.
        for line in lines:
            name, sep, value = line.partition('=')
            name = name.strip().removeprefix('export ').strip()
            if not sep or name not in names or name in values:
                continue
            if value.lstrip().startswith(('"', "'")):
                value = value.strip()
                value, end, rest = value[1:].partition(value[0])
                if not end or (rest.strip() and not rest.strip().startswith('#')):
                    raise ConfigError(f'請檢查 {name} 的引號。')
            else:
                value = re.split(r'\s+#', value, maxsplit=1)[0]
            values[name] = value.strip()
    missing = [name for name in names if not values.get(name)]
    if missing:
        raise ConfigError('缺少設定：' + '、'.join(missing) + '。請檢查專案 .env 或環境變數。')
    base, model, key = (values[name] for name in names)
    try:
        url = httpx.URL(base)
        if not url.host or url.userinfo or any(c in base for c in '?#\\') or not base.isprintable():
            raise ValueError
        if url.scheme != 'https':
            if not re.match(r'http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?(?:/|$)', base, re.I | re.ASCII):
                raise ValueError
            if url.host == 'localhost':
                url = url.copy_with(host='127.0.0.1')
    except (ValueError, httpx.InvalidURL):
        raise ConfigError('API_BASE_URL 請用 HTTPS 或回環 HTTP，不含帳密、查詢或片段。') from None
    if not model.isprintable():
        raise ConfigError('請檢查 MODEL。')
    if not key.isascii() or not key.isprintable():
        raise ConfigError('請檢查 API_KEY。')
    return url, model, key


ASSETS = {'/': ('index.html', 'text/html; charset=utf-8'), '/ui.js': ('ui.js', 'text/javascript; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8')}


@asynccontextmanager
async def service(client, model, *, cache_dir=None):
    loop = asyncio.get_running_loop()
    token = secrets.token_urlsafe(32)
    reader = None
    lock = asyncio.Lock()

    async def dispatch(path, body, revision):
        nonlocal reader, stack
        # Reading an existing PNG is synchronous and cannot overlap an event-loop write.
        if path == '/image' and reader:
            args = json.loads(body)
            return reader.image(args['page'], args['revision'])
        # Only teaching can publish individual results while the batch still owns the lock.
        if path == '/state' and reader and reader.generating:
            return reader.state()
        # A reload may wait for the current result. Never queue another billable action.
        if path == '/purge' and reader and lock.locked() and reader.active_revision:
            # Revoke writes immediately. The in-flight action still owns the temporary PDF until it returns.
            return await reader.act('purge', **json.loads(body))
        if path in ('/route', '/clear', '/budget') and reader:
            return await reader.act(path[1:], **json.loads(body))
        if path != '/state' and lock.locked():
            raise ValueError
        async with lock:
            if path in ('/upload', '/replace'):
                if path == '/replace' and reader:
                    reader.check_revision(revision)
                elif path != '/upload' or reader:
                    raise ValueError
                # Only retire the previous PDF after the candidate opens successfully.
                async with AsyncExitStack() as candidate:
                    try:
                        doc = await candidate.enter_async_context(document(body))
                    except Exception as exc:
                        return {'error': failure(exc, '上傳')}
                    if reader:
                        reader.check_revision(revision)
                    reader = Reader(doc, client, model, cache_dir=cache_dir, content=body)
                    previous, stack = stack, candidate.pop_all()
                    try:
                        await previous.aclose()
                    except Exception:
                        # The new revision is already active. Never report a failed replacement or log PDF paths.
                        logging.getLogger(__name__).warning('換檔成功，但舊文件暫存清理失敗。請檢查系統暫存目錄。')
                return reader.state()
            if path == '/state':
                return reader.state() if reader else None
            if not reader or not path.startswith('/'):
                raise ValueError
            try:
                result = await reader.act(path[1:], **json.loads(body))
                return reader.state() if reader.purged else result
            finally:
                if reader.purged:
                    reader = None
                    try:
                        await stack.aclose()
                    except Exception:
                        # Purge has already cleared the cache. Never report a failed purge or log PDF paths.
                        logging.getLogger(__name__).warning('快取已清除，但文件暫存清理失敗。請檢查系統暫存目錄。')

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, *args):
            pass  # Never log request paths, inputs or responses.

        def send(self, code, data=b'', mime='application/json'):
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src blob:; frame-ancestors 'none'; "
                                                       "base-uri 'none'; form-action 'none'; object-src 'none'")
            try:
                self.end_headers()
                self.wfile.write(data)
            except ConnectionError:
                # Reloads can close the previous socket while analysis finishes.
                self.close_connection = True

        def do_GET(self):
            if (self.headers.get_all('Host') != [host] or self.headers.get_all('Origin') not in (None, [base])
                    or self.headers.get('Sec-Fetch-Site') not in (None, 'none', 'same-origin')):
                return self.send(403)
            if self.path not in ASSETS:
                return self.send(404)
            file, mime = ASSETS[self.path]
            data = (Path(__file__).with_name('static') / file).read_bytes()
            if self.path == '/':
                data = data.replace(b'{{csrf}}', token.encode())
            self.send(200, data, mime)

        def do_POST(self):
            if (self.headers.get_all('Host') != [host] or self.headers.get_all('Origin') != [base]
                    or not secrets.compare_digest(self.headers.get('X-Reader', '').encode(), token.encode())):
                return self.send(403)
            try:
                size = int(self.headers['Content-Length'])
                if not 0 <= size <= (64 << 20 if self.path in ('/upload', '/replace') else 16384):
                    return self.send(413)
                body = self.rfile.read(size)
                if len(body) != size:
                    raise ValueError
                action = dispatch(self.path, body, self.headers.get('X-Revision'))
                result = asyncio.run_coroutine_threadsafe(action, loop).result()
                if isinstance(result, bytes):
                    return self.send(200, result, 'image/png')
                status = 400 if result and 'error' in result else 200
                self.send(status, json.dumps(result).encode())
            except Exception:
                self.send(400)

    stack = AsyncExitStack()
    try:
        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            host = f'localhost:{server.server_port}'
            base = 'http://' + host
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield base + '/'
            finally:
                await asyncio.to_thread(server.shutdown)
    finally:
        async with lock:
            await stack.aclose()  # Finish in-flight work before deleting the active PDF.


async def main():
    url, model, key = settings(Path(__file__).with_name('.env'))
    async with connect(url, key) as api, service(api, model, cache_dir=Path(__file__).with_name('.paperstep-cache')) as link:
        print('在本機瀏覽器開啟下列網址。Ctrl+C 關閉並清理暫存。\n' + link, flush=True)
        await asyncio.Event().wait()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print('已停止。')
    except ConfigError as exc:
        print(exc)
        raise SystemExit(1)
    except Exception:
        print('啟動或清理失敗。請確認本機連接埠及暫存目錄可用。')
        raise SystemExit(1)
