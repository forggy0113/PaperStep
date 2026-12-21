"""Single-document PDF-MCP stdio client. No model-controlled tools, paths or arguments."""
import asyncio
import base64
from contextlib import asynccontextmanager
from io import BytesIO
import json
from pathlib import Path
import tempfile

from PIL import Image

from .issues import Issue


def page_png(parts):
    part, = (b for b in parts if b['type'] == 'image')
    raw = base64.b64decode(part['data'], validate=True)
    fmt = {'image/png': 'PNG', 'image/jpeg': 'JPEG'}[part['mimeType']]
    with Image.open(BytesIO(raw), formats=[fmt]) as frame:
        frame.load()
        if fmt == 'JPEG':
            # PDF-MCP may recompress dense pages; keep the same whole-page PNG for UI and model.
            output = BytesIO()
            frame.convert('RGB').save(output, 'PNG')
            return output.getvalue()
    return raw


class Paper:
    def __init__(self, folder):
        self.folder = folder
        self.path = folder / 'paper.pdf'
        self.process = None
        self.serial = 0
        self.layers = {}

    async def start(self):
        env = {k: str(self.folder) for k in ('USERPROFILE', 'HOME', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP')}
        env.update(SystemRoot=r'C:\Windows', PATH=r'C:\Windows\System32', PYTHONDONTWRITEBYTECODE='1',
                   PYTHONUTF8='1', PYTHONNOUSERSITE='1', PDF_MCP_CACHE_DIR=str(self.folder / 'cache'),
                   PDF_MCP_UPDATE_CHECK='0', HF_HUB_OFFLINE='1', UV_OFFLINE='1')
        self.process = await asyncio.create_subprocess_exec(
            Path.home() / '.local/bin/pdf-mcp.exe', cwd=self.folder, env=env, limit=32 << 20,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        init = await self.rpc('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                            'clientInfo': {'name': 'paper-step', 'version': '1'}})
        if init['protocolVersion'] not in ('2025-11-25', '2025-06-18'):
            raise ValueError
        await self.rpc('notifications/initialized', {}, notify=True)
        info, _ = await self.call('pdf_info')
        self.count = info['page_count']
        if type(self.count) is not int or self.count < 1:
            raise ValueError

    async def close(self):
        proc, self.process = self.process, None
        if proc:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                proc.kill()
                await proc.communicate()

    async def rpc(self, method, params, notify=False):
        msg = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if not notify:
            self.serial += 1
            msg['id'] = self.serial
        self.process.stdin.write(json.dumps(msg).encode() + b'\n')
        await self.process.stdin.drain()
        while not notify:
            reply = json.loads(await self.process.stdout.readline())
            if 'id' not in reply and 'method' in reply:
                continue
            if reply.get('id') != self.serial or reply.get('jsonrpc') != '2.0' or 'error' in reply:
                raise ValueError
            return reply['result']

    async def call(self, name, **params):
        if name not in ('pdf_info', 'pdf_read_pages', 'pdf_render_pages'):
            raise ValueError
        data = await self.rpc('tools/call', {'name': name, 'arguments': {'path': str(self.path), **params}})
        parts = data['content']
        info = data.get('structuredContent') or json.loads(next(b['text'] for b in parts if b['type'] == 'text'))
        if data.get('isError') or 'error' in info:
            raise ValueError
        return info, parts

    async def pair(self, page):
        if not 1 <= page <= self.count:
            raise ValueError
        stage = 'PDF 工具啟動'
        try:
            async with asyncio.timeout(120):
                if page in self.layers:
                    stage = '圖片暫存'
                    raw = self.image(page)
                    return self.layers[page], base64.b64encode(raw).decode('ascii')
                if self.process is None:
                    await self.start()
                stage = '抽文'
                doc, _ = await self.call('pdf_read_pages', pages=str(page))
                item, = doc['pages']
                if item['page'] != page:
                    raise Issue('PDF_TEXT_PAGE', '文字頁序不符，未送出', '請核對 PDF 頁序及工具版本')
                if not item['text'].strip():
                    raise Issue('PDF_NO_TEXT', '無可用文字，未送出', '請改用有文字層的文件或略過本頁', retryable=False)
                stage = '整頁渲染'
                meta, parts = await self.call('pdf_render_pages', pages=str(page))
                if meta['pages_rendered'] != [page]:
                    raise Issue('PDF_IMAGE_PAGE', '圖片頁序不符，未送出', '請核對 PDF 頁序及工具版本')
                stage = '整頁圖片'
                raw = await asyncio.to_thread(page_png, parts)
                stage = '圖片暫存'
                (self.folder / f'{page}.png').write_bytes(raw)
                self.layers[page] = item['text']
                return item['text'], base64.b64encode(raw).decode('ascii')
        except Issue:
            raise
        except Exception as exc:
            # Do not let a late response become the next page's evidence.
            await self.close()
            if isinstance(exc, TimeoutError):
                raise Issue('PDF_TIMEOUT', stage + '逾時，未送出', '請稍後重試本頁', transient=True) from None
            code = {'PDF 工具啟動': 'PDF_START', '抽文': 'PDF_TEXT', '整頁渲染': 'PDF_RENDER',
                    '整頁圖片': 'PDF_IMAGE', '圖片暫存': 'PDF_STORAGE'}[stage]
            reason = '無效' if stage == '整頁圖片' else '失敗'
            raise Issue(code, stage + reason + '，未送出', '請檢查 PDF、工具版本與暫存空間') from None

    def image(self, page):
        if type(page) is not int or not 1 <= page <= self.count:
            raise ValueError
        return (self.folder / f'{page}.png').read_bytes()


@asynccontextmanager
async def document(data):
    if not data.startswith(b'%PDF-'):
        raise Issue('PDF_HEADER', '檔頭不符合 PDF，未送出', '請選擇有效的 PDF 檔案', retryable=False)
    with tempfile.TemporaryDirectory(prefix='paper-step-') as directory:
        doc = Paper(Path(directory).resolve())
        config = doc.folder / '.config/pdf-mcp/config.toml'
        config.parent.mkdir(parents=True)
        config.write_text(f'[paths]\nallow = {json.dumps([str(doc.path)], ensure_ascii=False)}\n'
                          '[ocr]\nauto_install = false\n[updates]\ncheck = false\n', encoding='utf8')
        doc.path.write_bytes(data)
        doc.path.chmod(0o400)
        try:
            try:
                async with asyncio.timeout(120):
                    await doc.start()
            except TimeoutError:
                raise
            except Exception:
                raise Issue('PDF_START', 'PDF 工具啟動或讀取頁數失敗，未送出',
                            '請檢查 PDF-MCP 安裝、檔案完整性及是否加密') from None
            yield doc
        finally:
            await doc.close()
            doc.path.chmod(0o600)
