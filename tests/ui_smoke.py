"""Optional offline Windows browser-use smoke test. Only the disposable browser sees the test URL."""
import asyncio
import json
from pathlib import Path
import tempfile
import time

import httpx

from app import service
from paperstep.cache import Cache, digest
from paperstep.paper import document
from tests.synthetic import label, make_pdf, p1, p2, p3, pdf
from tests.test_check_api import reply
from tests.test_reader import chapter_response, evidence, lesson, merged, mocked, paths, respond, whole, wire


STEPS = r"""
import json
import sys
import time
from pathlib import Path

started = time.monotonic()
checkpoint_file = Path(fixture).with_suffix('.progress')
sdk_calls = Path(fixture).with_suffix('.calls')
def wait(condition):
    # Keep only numeric checkpoints, never page contents, URLs or credentials.
    caller = sys._getframe(1)
    while caller.f_code.co_name != '<module>':
        caller = caller.f_back
    with checkpoint_file.open('a', encoding='ascii') as log:
        print(caller.f_lineno, round(time.monotonic() - started, 2), file=log)
    # Poll in Chrome in short chunks.
    probe = '''(async () => {
      const end = performance.now() + 1000;
      while (!(''' + condition + ''')) {
        if (performance.now() >= end) return false;
        await new Promise(resolve => setTimeout(resolve, 50));
      }
      return true;
    })()'''
    end = time.monotonic() + 30
    while time.monotonic() < end:
        if js(probe):
            return
    state = js('[window.calls, innerWidth, matchMedia("(max-width:760px)").matches, document.querySelector("#outline").open, document.activeElement.id, ...["notice", "progress", "usage", "folio", "lessonStatus"].map(id=>document.getElementById(id)?.textContent)]')
    count = sdk_calls.stat().st_size if sdk_calls.exists() else 0
    raise AssertionError(f'UI timeout: {condition}; state={state}, retryHit={js("!!window.retryHit")}, SDK calls={count}')

def reload_page(trigger=None):
    # readyState can still be "complete" on the previous document.
    def loader():
        return cdp('Page.getFrameTree')['frameTree']['frame']['loaderId']
    old = loader()
    if trigger:
        trigger()
    else:
        cdp('Page.reload')
    end = time.monotonic() + 15
    while loader() == old:
        assert time.monotonic() < end, 'Reload never committed'
        time.sleep(0.05)
    assert wait_for_load(), 'Reload never finished'

# Reuse one connection to the isolated page instead of a Windows IPC socket per command.
command_id = 0
def cdp(method, **params):
    global command_id
    command_id += 1
    page_socket.send(json.dumps(dict(id=command_id, method=method, params=params)))
    while True:
        reply = json.loads(page_socket.recv(timeout=10))
        if 'id' not in reply:  # unsolicited CDP event
            continue
        assert reply['id'] == command_id and 'error' not in reply, (method, reply.get('error'))
        return reply['result']

def js(expression):
    reply = cdp('Runtime.evaluate', expression=expression, awaitPromise=True, returnByValue=True)
    assert 'exceptionDetails' not in reply and reply['result'].get('subtype') != 'error', (expression, reply)
    return reply['result'].get('value')

def click(selector):
    wait(f'document.querySelector({selector!r})?.getClientRects().length')
    # Let pending close/resize events run before measuring the next native click.
    x, y, hit = js('''(async () => {
        await new Promise(requestAnimationFrame);
        const el = document.querySelector(''' + repr(selector) + ''');
        el.scrollIntoViewIfNeeded();
        const r = el.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;
        return [x, y, el.contains(document.elementFromPoint(x, y))];
    })()''')
    assert hit, ('Click target obscured', selector, x, y, sys._getframe(1).f_lineno)
    for event in ['mousePressed', 'mouseReleased']:
        cdp('Input.dispatchMouseEvent', type=event, x=x, y=y, button='left', clickCount=1)

def press(key):
    code = {'Tab': 9, 'Enter': 13, 'Escape': 27, 'End': 35, 'ArrowRight': 39}[key]
    for event in ['keyDown', 'keyUp']:
        cdp('Input.dispatchKeyEvent', type=event, key=key, code=key, windowsVirtualKeyCode=code,
            text='\r' if key == 'Enter' and event == 'keyDown' else '')


def tab_to(selector, limit=14):
    for _ in range(limit):
        if js(f'document.activeElement.matches({selector!r})'):
            assert js('''document.activeElement.matches(':focus-visible') &&
                      parseFloat(getComputedStyle(document.activeElement).outlineWidth) >= 2'''), selector
            return
        press('Tab')
    raise AssertionError(('Keyboard target unreachable', selector, js('document.activeElement.id')))


def choose(field, value):
    click('#' + field)
    assert js('document.activeElement.id') == field, (f'{field} not clickable', sys._getframe(1).f_lineno)
    for key, code in [('Escape', 27), ('Home', 36) if value in ('basic', 'method') else ('End', 35)]:
        for event in ['rawKeyDown', 'keyUp']:
            cdp('Input.dispatchKeyEvent', type=event, key=key, code=key, windowsVirtualKeyCode=code)
    assert js(f'document.getElementById("{field}").value') == value, (field, value)

wait('!document.querySelector("#file").disabled')
assert js('location.href') == link and link.startswith('http://localhost:') and link.endswith('/')
assert js('document.querySelector("#start").innerText.includes("本機預檢") && document.querySelector("#budget").hidden')

def check_bar(label, value=None, total=None):
    state = js('''[...document.querySelectorAll('progress')].filter(b => {
        const r = b.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth
          && document.elementFromPoint(r.left + r.width/2, r.top + r.height/2) === b;
      }).map(b => [document.getElementById(b.getAttribute('aria-labelledby')).innerText + ' ' +
                 (document.getElementById(b.getAttribute('aria-describedby'))?.innerText || ''),
                 b.hasAttribute('value') ? b.value : null, b.hasAttribute('value') ? b.max : null])''')
    caller = f'<ui_smoke.STEPS>:{sys._getframe(1).f_lineno}'
    assert len(state) == 1 and label in state[0][0] and state[0][1:] == [value, total], (caller, label, state)

    issues = js('''[...document.querySelectorAll('progress')].filter(b => b.getClientRects().length).flatMap(b => {
        const r = b.getBoundingClientRect(), text = document.getElementById(b.getAttribute('aria-labelledby'));
        const t = text.getBoundingClientRect(), status = document.getElementById(b.getAttribute('aria-describedby'));
        const guide = b.closest('#guide'), toolbar = document.querySelector('#controls').getBoundingClientRect();
        const box = guide?.getBoundingClientRect();
        const left = guide ? box.left + guide.clientLeft : 0, top = guide ? box.top + guide.clientTop : 0;
        const right = guide ? left + guide.clientWidth : innerWidth, bottom = guide ? top + guide.clientHeight : innerHeight;
        const visible = el => {
          const rect = el.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0 && rect.left >= Math.max(0,left) && rect.right <= Math.min(innerWidth,right)
            && rect.top >= Math.max(0,top,toolbar.bottom) && rect.bottom <= Math.min(innerHeight,bottom)
            && el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight
            && el.contains(document.elementFromPoint(rect.left + rect.width/2, rect.top + rect.height/2));
        };
        const valid = visible(b) && visible(text) && (b.id === 'opening' || (guide && status && visible(status)))
          && t.top >= 0 && t.bottom <= r.top && r.top - t.bottom <= 6 && t.left >= r.left && t.right <= r.right
          && (b.hasAttribute('value') || !text.innerText.includes('%'));
        return valid ? [] : [{bar:b.id, rect:r.toJSON(), label:t.toJSON(), width:[text.scrollWidth,text.clientWidth],
          status:status?.getBoundingClientRect().toJSON(), clip:[left,top,right,bottom], toolbarBottom:toolbar.bottom,
          viewport:[innerWidth,innerHeight], outline:document.querySelector('#outline').open,
          scroll:guide?.scrollTop, request:calls.at(-1)}];
    })''')
    assert not issues, ('Progress label detached, clipped or misleading', caller, label, state, issues)

def check_finished():
    assert js('!document.querySelector("#meter").getClientRects().length && !document.querySelector("#timing").textContent')
    assert js('!["progress", "route", "next"].some(id => document.getElementById(id).textContent.includes("可讀"))')
    assert js('''[...document.querySelectorAll('progress')].every(b =>
        b.hidden && getComputedStyle(b).display === 'none' && !b.getClientRects().length)'''), 'Progress still visible'
    assert js('!/%|剩餘|估算中/.test(document.querySelector("#progress").innerText) && document.querySelector("#resume").hidden')

# Hold actual responses at deterministic boundaries, not by sleeping or replacing their data.
instrument = '''{
  const send = window.fetch;
  window.calls = [];
  window.localCalls = [];
  window.confirm = () => { calls.push('unexpected-confirm'); return false; };
  window.hold = {};
  window.release = {};
  window.fetch = async (path, opts) => {
    const args = ['/upload', '/replace'].includes(path) ? {} : JSON.parse(opts.body);
    const key = (path === '/batch' ? (args.page ? '/pages' : '/steps') : path) + (args.page ?? args.step ?? '');
    if (['/preview', '/route', '/clear'].includes(path)) localCalls.push(key);
    else if (path !== '/image' && path !== '/state') calls.push(key);
    const response = await send(path, opts);
    if (hold[key]) {
      delete hold[key];
      if (path === '/image') {
        const blob = await response.blob();
        response.blob = async () => blob;
      }
      await new Promise(resolve => release[key] = resolve);
    }
    return response;
  };
}'''
js(instrument)
js('hold["/upload"] = hold["/prepare-2"] = true')
# Observe even the first application request after each reload.
cdp('Page.enable')
cdp('Page.addScriptToEvaluateOnNewDocument', source=instrument)
root = cdp('DOM.getDocument')['root']['nodeId']
upload = cdp('DOM.querySelector', nodeId=root, selector='#file')['nodeId']
# Replacements below represent different papers with the same visible page text.
def other_paper(path):
    copy = Path(path).with_suffix('.other.pdf')
    with copy.open('ab') as out:
        if not out.tell():
            out.write(Path(path).read_bytes())
        out.write(b'\n% new synthetic document\n')
    return str(copy)
cdp('DOM.setFileInputFiles', nodeId=upload, files=[fixture])

def wait_for_mock(stage):
    start = Path(fixture).with_suffix(f'.{stage}.started')
    end = time.monotonic() + 30
    while not start.exists():
        assert time.monotonic() < end, f'{stage} never reached the SDK mock'
        time.sleep(0.05)
    return start.with_suffix('.release')

def reload_while_pending(gate):
    reload_page()
    wait('document.querySelector("#notice").textContent.includes("正在讀取進度")')
    assert js('calls.length') == 0, 'Reload sent work while the SDK was busy'
    gate.touch()

wait('release["/upload"] !== undefined')
check_bar('正在本機讀取 PDF')
check_bar('估算中')
def approve(limit=100):
    wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
    assert js('''["純文字頁", "自行負擔費用", "追問", "3 / 3", "7–38", "每頁含首次最多 3 次", "重試另計費", "https://unit.invalid", "mock", "容量未知", "快取命中 0", "本機暫存", "逐頁分析 3 次", "每次只送一頁", "純文字整合"].every(s => document.querySelector("#budget").innerText.includes(s))''')
    click('#capacity summary')
    assert js('document.querySelector("#capacity").innerText.match(/輸出預留/g).length === 3')
    assert js('document.querySelector("#limit").valueAsNumber') == 100
    if limit != 100:
        js(f'document.querySelector("#limit").value = {limit}')
    click('#approve')

js('release["/upload"]()')
wait('!document.querySelector("#budget").hidden')
assert js('''['敏感原文', '用量', '本機保留'].every(t => document.querySelector('#budget').innerText.includes(t))''')
assert js('calls.join(",")') == '/upload,/preflight' and not sdk_calls.exists()
assert js('!document.querySelector("#unlimited").checked')
js('window.originalConfirm = confirm; window.confirm = msg => {window.warning = msg; return false;}')
click('#unlimited')
assert js('warning.includes("額外費用") && !document.querySelector("#unlimited").checked')
js('window.confirm = () => true')
click('#unlimited')
assert js('document.querySelector("#unlimited").checked') and not sdk_calls.exists()
js('window.confirm = originalConfirm')
js('document.querySelector("#limit").value="-1"')
click('#approve')
assert js('calls.join(",")') == '/upload,/preflight' and not sdk_calls.exists()
js('document.querySelector("#limit").value="50"')
tab_to('#decline')
press('Enter')
assert js('document.activeElement.id === "file"')
assert js('document.querySelector("#budget").hidden && !document.querySelector("#picker").hidden')
assert js('calls.join(",")') == '/upload,/preflight' and not sdk_calls.exists(), 'Decline sent work'
reload_page()
wait('!document.querySelector("#budget").hidden')
assert js('!calls.length') and not sdk_calls.exists()
js('hold["/prepare-2"] = true')
cdp('Emulation.setDeviceMetricsOverride', width=360, height=480, deviceScaleFactor=1, mobile=False)
wait('innerWidth === 360')
click('#limit')
for field, key in [('limit', 'Enter'), ('limit', 'Tab'), ('approve', 'Enter')]:
    assert js('document.activeElement.id') == field, (field, key)
    press(key)
    if field == 'limit':
        assert js('!calls.length && !document.querySelector("#budget").hidden') and not sdk_calls.exists(), 'Implicit paid consent'
wait('release["/prepare-2"] !== undefined')
assert js('document.querySelector("#guide").scrollTop') == 0, 'Initial progress moved the reader'
check_bar('逐頁分析階段 0%', 0, 3)
check_bar('估算中', 0, 3)
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#outline").open')
click('#resume')
js('release["/prepare-2"]()')
wait('document.querySelector("#progress").textContent.includes("已暫停 · 下一項：逐頁分析")')
assert not sdk_calls.exists(), 'Pause during local preparation sent a model request'
click('#resume')
# Reload while the first batch is outstanding. Never resend it or auto-advance.
gate = wait_for_mock('page')
check_bar('已處理 0/3 頁', 0, 3)
before = js('calls.join(",")')
assert before == '/consent,/prepare-2,/prepare-2,/pages-2'
reload_while_pending(gate)
wait('document.querySelector("#progress").textContent.includes("已暫停 · 下一項：逐頁分析") && !document.querySelector("#image").hidden')
assert js('document.querySelector("#usage").textContent.includes("1 /") && !document.querySelector("#notice").textContent')
assert js('calls.length') == 0, 'Reload started new work'
check_bar('已暫停', 1, 3)
page_calls = ','.join(f'/prepare{n},/pages{n}' for n in range(-2, -7, -1))
merges = page_calls.split('/pages-4,')[1]
js('hold["/pages-6"] = true')
click('#resume')
wait('!!release["/pages-6"]')
click('#resume')
js('release["/pages-6"]()')
wait('document.querySelector("#progress").textContent.includes("已暫停 · 下一項：建立地圖")')
assert js('calls.splice(0).join(",")') == page_calls.split('/pages-2,')[1]
assert sdk_calls.stat().st_size == 5
click('#report summary')
wait('document.querySelector("#items .error button:last-child") !== null')
assert js('document.querySelector("#items .error").innerText.includes("SOURCE_ID")')
assert js('document.querySelector("#report").innerText.includes("失敗 2 頁")')
check_bar('已暫停', 3, 3)
# The idle Ask button is already enabled before the click. Observe preparation before waiting for idle again.
assert js('!document.querySelector("#ask").disabled')
js('''hold['/prepare2'] = true; window.retryHit = false;
      document.querySelector('#items .error button:last-child').addEventListener('click', () => retryHit = true, {once:true})''')
click('#items .error button:last-child')
wait('release["/prepare2"] !== undefined')
actual, hit, busy = js('[calls.join(","), retryHit, document.querySelector("#ask").disabled]')
assert actual == '/prepare2' and hit and busy and sdk_calls.stat().st_size == 5, (
    f'Paused prepare actual={actual!r}, hit={hit}, busy={busy}, SDK calls={sdk_calls.stat().st_size}')
# Open the failed page during its retry. Its new notes must appear without another page turn.
click('#items [data-work="2"] button:first-child')
click('#closeSource')
assert js('document.querySelector("#folio").textContent === "PDF 2 / 3" && document.querySelector("#notes").hidden')
assert js('window.repairLink = document.activeElement; repairLink.matches("#items .row button:first-child")')
js('release["/prepare2"]()')
wait('!document.querySelector("#ask").disabled')
assert js('!document.querySelector("#notes").hidden && !!document.querySelector("#extract button")'), 'Repaired notes missing'
assert js('repairLink.isConnected && document.activeElement === repairLink'), 'Retry replaced the focused page link'
actual = js('calls.join(",")')
assert actual == '/prepare2,/retry2' and sdk_calls.stat().st_size == 6, (
    f'Paused retry expected /prepare2,/retry2; actual={actual!r}, SDK calls={sdk_calls.stat().st_size}')
assert js('document.querySelector("#usage").textContent.includes("6 /") && document.querySelector("#progress").textContent.includes("已暫停 · 下一項：第 1 層整合")')
click('#report summary')
js('hold["/next0"] = true')
click('#resume')
wait('release["/next0"] !== undefined')
check_bar('建立地圖')
choose('level', 'advanced')
choose('goal', 'result')
click('#report summary')
wait('document.querySelectorAll("#items button:first-child").length >= 2')
# Keep the failed-page regression separate from the successful-page answer test below.
click('#items .error button:first-child')
wait('document.querySelector("#source").matches(":modal") && document.querySelector("#folio").textContent === "PDF 3 / 3"')
assert js('document.querySelector("#notes").hidden')
js('release["/next0"]()')
wait('!document.querySelector("#replace").disabled && document.querySelector("#usage").textContent.includes("11 /")')
assert js('''document.querySelector('#ask').disabled && document.querySelector('#source').matches(':modal') &&
             document.querySelector('#folio').textContent === 'PDF 3 / 3' '''), 'Mapping replaced failed page'
click('#closeSource')
click('#report summary')
click('#route button:first-child')
wait('!document.querySelector("#ask").disabled && !document.querySelector("#image").hidden && !document.querySelector("#lesson").hidden')
first_map = f'/prepare2,/retry2,{merges},/next0,/steps1'
assert js('calls.join(",")') == first_map, 'Missing automatic lessons'
assert js('document.querySelector("#usage").textContent.includes("11 /") && document.querySelector("#progress").textContent.includes("部分成功")')
assert js('!document.querySelector("#teach") && document.querySelector("#retryLesson").hidden')
assert js('document.querySelector("#reading").getAttribute("aria-pressed") === "true" && !document.querySelector("#source").open')
click('#toggleOutline')
assert js('!document.querySelector("#outline").open')
click('#toggleOutline')
assert js('document.querySelector("#outline").open')
assert js('document.querySelector("#report summary").innerText.includes("1 項失敗")')
assert js('!document.querySelector("#overview").open && document.querySelector("#overview summary").innerText.includes("部分概覽")')
click('#overview summary')
assert js('document.querySelector("#overview").innerText.includes("部分頁面證據缺失")')
press('Enter')
assert js('document.querySelector("#reason").innerText.endsWith("先看差異，再查驗數據")')
choose('level', 'basic')
choose('goal', 'method')
check_finished()
# The previous report still has a page 3 button until the toggle handler rebuilds it.
js('document.querySelector("#report").addEventListener("toggle", () => window.reportReady = true, {once:true})')
click('#report summary')
wait('window.reportReady && document.querySelector("#items .error .retry")?.textContent.includes("第 3 頁")')
js('hold["/steps1"] = hold["/steps4"] = true')
click('#items .error .retry')
wait('release["/steps1"] !== undefined')
# Local layout changes cannot pause or restart an outstanding lesson batch.
click('#reading')
tab_to('#compare')
press('Enter')
tab_to('#immerse')
press('Enter')
press('Escape')
assert js('document.querySelector("#source").open && document.querySelector("#phase").innerText.includes("教學階段 0%")')
click('#reading')
cdp('Emulation.setDeviceMetricsOverride', width=360, height=480, deviceScaleFactor=1, mobile=False)
wait('innerWidth === 360 && !document.querySelector("#outline").open')
# Fit 0% on one row; the extra digit at 75% must wrap the ETA, regardless of scrollbar width.
width = js('''(() => {
    const timing = document.querySelector('#timing');
    const gap = timing.lastElementChild.getBoundingClientRect().left - timing.firstElementChild.getBoundingClientRect().right;
    return innerWidth - Math.floor(gap - parseFloat(getComputedStyle(timing).columnGap));
})()''')
cdp('Emulation.setDeviceMetricsOverride', width=width, height=480, deviceScaleFactor=1, mobile=False)
wait(f'innerWidth === {width}')
def check_batches(width, usage, *, wrap):
    def check_position(stage):
        assert js('[innerWidth, innerHeight]') == [width, 480], stage
        assert js('document.activeElement === heading'), f'{stage} batch stole focus'
        offset = js('headingOffset()')
        assert abs(offset - position) <= 2, (f'{stage} batch moved the passage', position, offset)

    assert js('[innerWidth, innerHeight]') == [width, 480]
    js('''window.heading = document.querySelector('#focus');
          heading.scrollIntoView({block:'center'});
          heading.focus({preventScroll:true});
          window.headingOffset = () => heading.getBoundingClientRect().top - document.querySelector('#guide').getBoundingClientRect().top;''')
    assert js('document.querySelector("#guide").scrollTop > 0 && document.activeElement === heading')
    position = js('headingOffset()')
    height = js('document.querySelector("#timing").offsetHeight')
    js('release["/steps1"]()')
    wait('release["/steps4"] !== undefined')
    check_position('Intermediate')
    if wrap:
        assert js('document.querySelector("#timing").offsetHeight') > height, 'ETA did not wrap'
    else:
        # Return to the meter only after checking the uninterrupted reading position.
        js('document.querySelector("#guide").scrollTop = 0')
        check_bar('教學階段 75%', 3, 4)
        check_bar('預計剩餘約', 3, 4)
        js('heading.scrollIntoView({block:"center"})')
        check_position('Restored')
    js('release["/steps4"]()')
    wait(f'document.querySelector("#usage").textContent.includes("{usage} /") && !document.querySelector("#ask").disabled && !document.querySelector("#lesson").hidden')
    check_position('Final')
    check_finished()

check_batches(width, 18, wrap=True)
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#outline").open')
assert js('document.querySelector("#workload").innerText.includes("預估 10 次") && document.querySelector("#counts").innerText.includes("教學 4/4")')
click('#report summary')
assert js('document.querySelector("#folio").textContent.includes("2 / 3")')
assert js('document.querySelector("#progress").textContent.includes("全部完成")')
check_finished()
paid = js('calls.join(",")')
assert sdk_calls.stat().st_size == 18
assert paid == first_map + ',/prepare3,/retry3,/prepare-6,/pages-6,/next0,/steps1,/steps4', paid

def check_first_screen():
    assert js('''(() => {
        const guide = document.querySelector('#guide');
        const box = guide.getBoundingClientRect();
        return !guide.scrollTop && guide.scrollWidth <= guide.clientWidth &&
          document.querySelector('#overview').matches('details:not([open])') && !document.querySelector('#report').open &&
          ['#usage','#focus','#intuition','#author'].every(s => {
            const el = document.querySelector(s), r = el.getBoundingClientRect();
            const lines = [...el.getClientRects()];
            return el.innerText.trim() && lines.length && r.top >= (s === '#usage' ? 0 : box.top) && r.bottom <= box.bottom &&
              lines.every(line => line.width > 0 && line.height > 0 && el.contains(document.elementFromPoint(
                line.left + line.width/2, line.top + line.height/2)));
          }) && !guide.innerText.includes('核對兩端引文');
    })()'''), js('''[innerWidth, innerHeight, guide.scrollTop, guide.scrollWidth, guide.clientWidth, ...['usage','focus','intuition','author'].map(id=>{
        const r = document.getElementById(id).getBoundingClientRect();
        return [id,r.top,r.bottom,document.elementFromPoint(r.left+r.width/2,r.top+r.height/2)?.id];})]''')

cdp('Emulation.setDeviceMetricsOverride', width=360, height=800, deviceScaleFactor=1, mobile=False)
wait('innerWidth === 360 && !document.querySelector("#outline").open')
click('#overview summary')
assert js('document.querySelector("#overview").open && document.querySelector("#overview").innerText.includes("核對兩端引文")')
press('Enter')
assert js('!document.querySelector("#overview").open && document.activeElement.matches("#overview summary")')
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#outline").open')
click('#compare')
click('#overview summary')
assert js('''["研究問題", "既有困難", "方法", "結果", "界線", "圖 1 橫軸 B 組", "縱軸為件數", "趨勢", "結果僅適用於合成組別。"].every(t => document.querySelector("#overview").innerText.includes(t))''')
assert js('''['#overviewPages', '#lesson'].every(id => {
    const box = document.querySelector(id);
    return box.querySelector('.sources') && !box.querySelector('.sources[open]') && !box.innerText.includes('核對 PDF') &&
           [...box.querySelectorAll('button, blockquote')].every(el => el.closest('.sources'));
})'''), 'Overview and lesson sources must be collapsed without hiding prose'
tab_to('#overviewPages .sources summary')
press('Enter')
assert js('''["Results apply only to synthetic groups.", "Cobalt counts"].every(t => document.querySelector("#overview").innerText.includes(t))''')
# In split view the notes grow above the active citation, with no modal to restore focus.
tab_to('#overview button[data-page="1"]')
js('window.citation = document.activeElement')
press('Enter')
wait('document.querySelector("#notes").open && document.querySelector("#folio").innerText.includes("1 / 3") && !document.querySelector("#image").hidden')
assert js('''(() => {
    const box = document.querySelector('#guide').getBoundingClientRect(), r = citation.getBoundingClientRect();
    return document.querySelector('#source').matches('[open]:not(:modal)') && citation.matches(':focus-visible') &&
      r.height > 0 && r.top - 6 >= box.top && r.bottom + 6 <= box.bottom &&
      citation === document.elementFromPoint(r.left + r.width/2, r.top + r.height/2);
})()'''), ('Overview citation focus', js('[citation.matches(":focus-visible"), citation.getBoundingClientRect().toJSON()]'))
click('#notes summary')
click('#reading')
# Compare the displayed blob with the PNG sent during that page's initial request.
js('''{
  const create = URL.createObjectURL;
  window.restoreImages = () => { URL.createObjectURL = create; originals.clear(); };
  window.originals = new Map();
  URL.createObjectURL = blob => {
    const url = create.call(URL, blob);
    originals.set(url, blob);
    return url;
  };
}''')
quotes = {1: 'Zircon calibration used exactly 27 synthetic records.',
          2: 'Amber counts rose from 2 to 6, then fell to 4.',
          3: 'Table 1. Cobalt counts by group.'}
for parent, pages in (('#overview', [1, 3]), ('#lesson', [2, 1])):
    section = parent + ' .critique'
    assert js(f'!document.querySelector("{section}").open')
    click(section + ' summary')
    review = js(f'document.querySelector("{section}").innerText')
    for phrase in ('真正問題', '成功判準', '必要條件', '作者主張', 'AI 推論', '隱含假設', '替代解釋', '驗證方法', '預期觀察', '推翻', '證據不足', '曝光量相同'):
        assert phrase in review, (review, phrase)
    assert ('比較兩端的計數' if parent == '#overview' else '回到圖中') in review
    assert '核對 PDF' not in review
    click(section + ' .sources summary')
    assert js(f'document.querySelectorAll("{section} button").length') == len(pages)
    for index, n in enumerate(pages, 1):
        button = f'{section} button:nth-of-type({index})'
        assert js(f'document.querySelector("{button}").innerText') == f'核對 PDF 第 {n} 頁'
        assert js(f'document.querySelector("{button} + blockquote").innerText') == quotes[n]
        click(button)
        wait('!document.querySelector("#image").hidden && document.querySelector("#image").naturalWidth > 0')
        assert js('document.querySelector("#folio").textContent') == f'PDF {n} / 3'
        assert quotes[n] in js('[...document.querySelectorAll("#extract blockquote")].map(q => q.textContent)')
        js('''window.png = new FileReader();
              png.readAsDataURL(originals.get(document.querySelector('#image').currentSrc))''')
        wait('png.readyState === 2')
        assert js('png.result') == Path(fixture).with_suffix(f'.{n}.url').read_text(), (parent, n, 'wrong PNG')
        click('#closeSource')
    click(section + ' summary')
js('restoreImages()')
assert js('calls.join(",")') == paid and sdk_calls.stat().st_size == 18
click('#overview button[data-page="2"]')
assert js('document.querySelector("#notes").open && document.querySelector("#extract").textContent.includes("Amber counts") && !document.querySelector("#extract .sources").open')
click('#closeSource')
# A citation inside page notes must not destroy the very trigger the dialog returns to.
click('#notes summary')
press('Enter')
tab_to('#extract .sources summary')
press('Enter')
tab_to('#extract button')
press('Enter')
wait('document.querySelector("#source").matches(":modal") && !document.querySelector("#zoom").disabled')
tab_to('#zoom')
original_width = js('document.querySelector("#image").offsetWidth')
press('Enter')
assert js('document.querySelector("#image").offsetWidth') > original_width
press('Enter')
press('Escape')
wait('!document.querySelector("#source").open')
assert js('document.activeElement.matches("#extract button") && document.querySelector("#notes").open'), 'Notes trigger disappeared'
# Turning the page replaces the citation. Return to the surviving notes heading.
press('Enter')
click('#prev')
wait('document.querySelector("#folio").textContent === "PDF 1 / 3"')
press('Escape')
wait('!document.querySelector("#source").open')
wait('document.activeElement.matches("#notes summary")')
click('#openSource')
click('#following')
click('#closeSource')
click('#notes summary')

def check_reading(advanced):
    assert js('document.querySelector("#focus").innerText.includes("範例 1")')
    prose = js('document.querySelector("#lesson").innerText')
    for phrase in ('先把每組的記錄排成一列', 'Count 就是', '因此只能說哪組件數多', '長條就多一格'):
        assert (phrase in prose) == (not advanced), phrase
    for phrase in ('先檢查分母', '不能用件數判定', '母體規模也能造成差異', '若要排除規模效應'):
        assert (phrase in prose) == advanced, phrase
    assert '方法上，按組累計' in prose and '結果只比較' not in prose
    assert prose.index('先檢查分母' if advanced else 'Count 就是') < prose.index('回到圖中') < prose.index('因為每多一筆')
    assert 'Amber counts rose from 2 to 6' not in prose and '依組別計數後' not in prose
    assert js('document.querySelector("#anchor").textContent.includes("Amber counts rose from 2 to 6")')
    assert js('''!document.querySelector('#technicalBox').open && !document.querySelector('#exampleBox').open &&
              document.querySelector('#technicalBox + #exampleBox') !== null''')

check_reading(False)
assert js('document.querySelector("#next").innerText.includes("範例 2")')
for field, value, first, reason in [('level', 'advanced', 3, '先看對照設計，再查前提'),
                                    ('goal', 'result', 3, '先看差異，再查驗數據'),
                                    ('level', 'basic', 3, '先讀圖例，再比較結果'),
                                    ('goal', 'method', 3, '先熟悉名詞，再拆解方法')]:
    choose(field, value)
    if field == 'level' and value == 'advanced':
        check_reading(True)
        assert js('document.querySelector("#step").innerText.includes("步驟 2 / 2")')
        assert js('calls.join(",")') == paid and sdk_calls.stat().st_size == 18
        click('#route button:first-child')
    if field == 'level' and value == 'basic':
        assert js('''document.querySelector('#focus').innerText.includes('範例 4') &&
                    document.querySelector('#step').innerText.includes('不在這條推薦路線') &&
                    document.querySelector('#lesson').innerText.includes('Count 就是') &&
                    document.querySelector('#next').innerText.includes('範例 3')''')
        assert js('calls.join(",")') == paid and sdk_calls.stat().st_size == 18
        click('#next')
    wait(f'document.querySelector("#folio").textContent.includes("{first} / 3") && !document.querySelector("#image").hidden')
    assert js('document.querySelector("#reason").innerText').endswith(reason)
    assert js('!document.querySelector("#lesson").hidden && !document.querySelector("#lessonStatus").textContent')
    if field == 'goal' and value == 'result':
        assert js('document.querySelector("#lesson").innerText.includes("結果只比較")')
        assert js('document.querySelector("#focus").innerText.includes("範例 3")')
        click('#route button:first-child')
        click('#next')
        wait('document.querySelector("#focus").innerText.includes("範例 4") && !document.querySelector("#lesson").hidden')
assert js('calls.join(",")') == paid
assert js('!document.querySelector("#lesson").hidden && !document.querySelector("#ask").disabled && document.querySelector("#retryLesson").hidden')
click('#route button:first-child')
assert js('!document.querySelector("#next").innerText.includes("1 次") && !document.querySelector("#route").innerText.includes("1 次")')
check_reading(False)
click('#technicalBox summary')
assert js('document.querySelector("#lesson").innerText.includes("依組別計數後") && !document.querySelector("#exampleBox").open')
click('#exampleBox summary')
assert js('document.querySelector("#change").getClientRects().length')
assert js('document.querySelector("#change").innerText') == '只讓 B 組多一筆，其他條件不變；計數從 6 變 7，長條就多一格。'
assert js('document.querySelector("#example").innerText') == '假設 B 組原有 6 筆記錄，每筆在長條上佔一格，共 6 格。'
assert js('document.querySelector("#exampleBox").innerText.includes("長條類比就失效")')
click('#evidenceBox summary')
assert js('document.querySelectorAll("#anchor blockquote").length') == 2
cdp('Emulation.setEmulatedMedia', features=[{'name':'prefers-reduced-motion', 'value':'no-preference'}])
click('#openQuestions')
assert js('getComputedStyle(document.querySelector("#questions")).transitionTimingFunction.startsWith("cubic-bezier")')
click('#question')
cdp('Input.insertText', text='切版草稿')
click('#closeQuestions')
assert js('getComputedStyle(document.querySelector("#questions")).transitionTimingFunction.startsWith("ease-in")')
cdp('Emulation.setEmulatedMedia', features=[{'name':'prefers-reduced-motion', 'value':'reduce'}])
wait('matchMedia("(prefers-reduced-motion: reduce)").matches')
click('#openQuestions')
assert js('''['questions', 'guide', 'reading', 'card'].every(id =>
              getComputedStyle(document.getElementById(id)).transitionDuration === '0s')''')
click('#closeQuestions')
cdp('Emulation.setEmulatedMedia', features=[])
js('''window.topOfGuide = () => document.querySelector('#guide').getBoundingClientRect().top;
      window.passage = [...document.querySelectorAll('#card h2, #card p, #card summary, #card blockquote')]
        .find(el => !el.matches('details:not([open]) > :not(summary), details:not([open]) > :not(summary) *') &&
                    el.getBoundingClientRect().bottom > topOfGuide());
      window.readingOffset = () => passage.getBoundingClientRect().top - topOfGuide();''')
position = js('readingOffset()')
assert js('document.querySelector("#guide").scrollTop > 0 && readingOffset() < 100'), position
click('#compare')
assert abs(js('readingOffset()') - position) <= 2, 'Comparison lost the reading position'
assert js('document.querySelector("#source").getBoundingClientRect().right <= document.querySelector("#guide").getBoundingClientRect().left')
width = js('document.querySelector("#source").offsetWidth')
tab_to('#splitWidth')
press('ArrowRight')
assert js('document.querySelector("#widthValue").value') == '47%'
press('End')
assert js('document.querySelector("#source").offsetWidth') > width
assert abs(js('readingOffset()') - position) <= 2, 'Split resize moved the passage'
assert js('document.activeElement.id') == 'splitWidth'
desktop = js('[innerWidth, innerHeight]')
print('Layout viewports:', desktop, '-> 360x800 ->', desktop)
for w, h in [(360, 800), desktop]:
    cdp('Emulation.setDeviceMetricsOverride', width=w, height=h, deviceScaleFactor=1, mobile=False)
    wait(f'innerWidth === {w} && innerHeight === {h} && document.querySelector("#source").open === (innerWidth > 760)')
    assert abs(js('readingOffset()') - position) <= 2, ('Viewport moved the passage', w, position, js('[readingOffset(), passage.outerHTML.slice(0,100), savedEdge?.anchor.outerHTML.slice(0,100)]'))
    assert js('document.activeElement.id === "reading" && document.querySelector("#guide").scrollWidth <= document.querySelector("#guide").clientWidth')
    if w == 360:
        assert js('!document.querySelector("#compare").getClientRects().length && !document.querySelector("#outline").open')
    else:
        assert js('document.querySelector("#compare").getAttribute("aria-pressed") === "true" && document.querySelector("#splitWidth").value === "60"')
# Keep the comparison preference, first close the modal, then let its opener disappear.
cdp('Emulation.setDeviceMetricsOverride', width=360, height=800, deviceScaleFactor=1, mobile=False)
wait('!document.querySelector("#source").open')
click('#openSource')
press('Escape')
wait('!document.querySelector("#source").open')
assert js('document.activeElement.id') == 'openSource', 'Narrow source lost its opener'
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#source").open')
assert js('document.activeElement.id') == 'compare', 'Hidden source opener lost focus on widening'
# The opener may also disappear while the source is still modal.
cdp('Emulation.setDeviceMetricsOverride', width=360, height=800, deviceScaleFactor=1, mobile=False)
wait('!document.querySelector("#source").open')
click('#openSource')
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#source").matches(":modal") && !document.querySelector("#openSource").getClientRects().length')
press('Escape')
wait('document.querySelector("#source").open && !document.querySelector("#source").matches(":modal")')
assert js('document.activeElement.id') == 'compare', 'Widening a modal lost its return control'
# An off-screen report link still owns focus after scrolling down into the lesson.
click('#report summary')
click('#items button')
js('''window.item = document.activeElement;
      document.querySelector('#guide').addEventListener('scroll', () => window.scrolled = true, {once: true});
      passage.scrollIntoView({block:'start'});
      window.scrolledAt = readingOffset()''')
wait('window.scrolled && item.matches("#items button") && item.getBoundingClientRect().bottom < topOfGuide() && Math.abs(readingOffset()) <= 2')
for w, h in [(360, 800), desktop]:
    cdp('Emulation.setDeviceMetricsOverride', width=w, height=h, deviceScaleFactor=1, mobile=False)
    wait(f'innerWidth === {w} && document.querySelector("#source").open === (innerWidth > 760)')
    assert js('document.activeElement === item && Math.abs(readingOffset() - scrolledAt) <= 2'), (
        'Offscreen focus displaced the passage', w, js('[scrolledAt, readingOffset()]'))
cdp('Emulation.clearDeviceMetricsOverride')
click('#report summary')
js('document.querySelector("#guide").scrollTop += readingOffset() - ' + str(position))
click('#immerse')
assert abs(js('readingOffset()') - position) <= 2, 'Immersive mode moved the passage'
assert js('''document.activeElement.id === 'leaveFocus' && !document.querySelector('#source').open &&
          !document.querySelector('#controls').getClientRects().length && document.querySelector('#lesson').getClientRects().length''')
press('Escape')
assert js('document.activeElement.id === "immerse" && document.querySelector("#source").open')
click('#reading')
assert abs(js('readingOffset()') - position) <= 2, 'Leaving immersive mode moved the passage'
assert js('''document.querySelectorAll('#lesson').length === 1 && document.querySelector('#technicalBox').open &&
          document.querySelector('#exampleBox').open && document.querySelector('#evidenceBox').open &&
          document.querySelector('#question').value === '切版草稿' && document.querySelector('#focus').innerText.includes('範例 1')''')
assert js('calls.join(",")') == paid and sdk_calls.stat().st_size == 18
click('#anchor summary')
assert js('document.querySelector("#anchor").innerText.includes("Amber counts rose from 2 to 6")')
click('#anchor button:last-of-type')
wait('document.querySelector("#folio").textContent.includes("1 / 3")')
assert js('document.querySelector("#source").matches(":modal")')
click('#closeSource')
assert js('document.querySelector("#focus").innerText.includes("範例 1")')
click('#next')
assert js('''document.querySelector('#focus').innerText.includes('範例 2') && !document.querySelector('#technicalBox').open &&
          !document.querySelector('#exampleBox').open && !document.querySelector('#evidenceBox').open''')
click('#route button:first-child')
wait('document.querySelector("#folio").textContent.includes("2 / 3") && !document.querySelector("#image").hidden')
assert js('calls.join(",")') == paid
assert js('document.querySelector("#usage").textContent.includes("18 /") && !document.querySelector("#lesson").hidden')
cdp('Emulation.setDeviceMetricsOverride', width=360, height=800, deviceScaleFactor=1, mobile=False)
wait('innerWidth === 360 && !document.querySelector("#outline").open')
# Traverse the entire mobile reading path with real keyboard input and reduced motion.
cdp('Emulation.setEmulatedMedia', features=[{'name':'prefers-reduced-motion', 'value':'reduce'}])
click('#toggleOutline')
tab_to('#route button:nth-child(2)')
press('Enter')
assert js('document.activeElement.id === "focus" && document.activeElement.innerText.includes("範例 2")')
tab_to('#technicalBox summary')
press('Enter')
tab_to('#exampleBox summary')
press('Enter')
assert js('document.querySelector("#technicalBox").open && document.querySelector("#exampleBox").open')
click('#toggleOutline')
tab_to('#route button')
press('Enter')
wait('document.querySelector("#focus").innerText.includes("範例 1") && !document.querySelector("#image").hidden')
click('#reading')
tab_to('#immerse')
press('Enter')
tab_to('#anchor summary', 24)
press('Enter')
tab_to('#anchor button')
press('Enter')
wait('document.querySelector("#source").matches(":modal")')
press('Escape')
wait('!document.querySelector("#source").open')
assert js('document.activeElement.matches("#anchor button") && !document.querySelector("#leaveFocus").hidden')
press('Escape')
assert js('document.activeElement.id === "immerse"')
tab_to('#openSource')
press('Enter')
assert js('document.activeElement.id === "prev"')
press('Enter')
wait('document.querySelector("#folio").textContent === "PDF 1 / 3"')
tab_to('#following')
press('Enter')
wait('document.querySelector("#folio").textContent === "PDF 2 / 3"')
press('Escape')
tab_to('#openQuestions')
press('Enter')
assert js('document.activeElement.id === "question" && document.querySelector("#question").value === "切版草稿"')
tab_to('#ask')
press('Enter')
wait('document.querySelector("#ask").innerText.includes("確認送出") && !document.querySelector("#ask").disabled')
assert js('document.activeElement.id === "ask"'), 'Keyboard focus lost after local preview'
press('Escape')
assert js('document.activeElement.id === "openQuestions"')
cdp('Emulation.setEmulatedMedia', features=[])
for opener, panel, closer in [('toggleOutline', 'outline', 'closeOutline'), ('openQuestions', 'questions', 'closeQuestions'), ('openSource', 'source', 'closeSource')]:
    click('#' + opener)
    assert js(f'''(()=>{{const p=document.getElementById('{panel}');
             return p.matches(':modal') && p.offsetWidth===innerWidth && p.offsetHeight===innerHeight && p.contains(document.activeElement)}})()''')
    click('#' + closer)
    assert js('document.activeElement.id') == opener
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#outline").open')
click('#compare')
js('hold["/image3"] = hold["/image1"] = hold["/ask1"] = true')
click('#following')
wait('release["/image3"] !== undefined')
click('#prev')
wait('!document.querySelector("#image").hidden && document.querySelector("#image").alt.includes("第 2 頁")')
js('release["/image3"]()')
assert js('document.querySelector("#image").alt.includes("第 2 頁")'), 'Stale image overwrote current page'
click('#next')
wait('release["/image1"] !== undefined && !document.querySelector("#ask").disabled && document.querySelector("#usage").textContent.includes("18 /")')
assert js('calls.join(",")') == paid, 'Reading sent work before asking'
assert sdk_calls.stat().st_size == 18, 'Reading triggered a model request'
click('#openQuestions')
def preview_question(turns=0, *, keyboard=False):
    before = sdk_calls.stat().st_size
    if keyboard:
        tab_to('#ask')
        press('Enter')
    else:
        click('#ask')
    wait('!document.querySelector("#ask").disabled && document.querySelector("#ask").textContent.includes("確認送出")')
    preview = js('document.querySelector("#questionPreview").innerText')
    assert js('document.querySelector("#question").value.trim()') in preview
    assert '整頁圖' in preview and f'近期對話 {turns} 輪' in preview, preview
    assert sdk_calls.stat().st_size == before
    return preview


def send_question():
    preview_question()
    click('#ask')


click('#question')
cdp('Input.insertText', text='比較第1、3頁的方法？')
preview_question(keyboard=True)
assert js('document.activeElement.id === "ask"')
press('Enter')
wait('release["/ask1"] !== undefined')
js('release["/image1"]()')
wait('!document.querySelector("#image").hidden && document.querySelector("#image").naturalWidth > 0')
assert js('document.querySelector("#image").alt.includes("第 1 頁") && document.querySelector("#ask").disabled')
js('release["/ask1"]()')
wait('document.querySelector("#answer blockquote") !== null')
cdp('Emulation.setDeviceMetricsOverride', width=360, height=800, deviceScaleFactor=1, mobile=False)
wait('innerWidth === 360 && !document.querySelector("#source").open')
assert js('!document.querySelector("#answer .sources").open && document.querySelector("#answer").innerText.includes("作者明說")')
click('#answer .sources summary')
js('window.answerLink = document.querySelector("#answer button")')
click('#answer button')
wait('document.querySelector("#folio").textContent.includes("3 / 3") && document.querySelector("#image").naturalWidth > 0')
assert js('document.querySelector("#source").matches(":modal") && document.querySelector("#questions").matches(":modal")')
press('Escape')
wait('!document.querySelector("#source").open')
assert js('answerLink.isConnected && document.activeElement === answerLink'), 'Esc lost the answer citation'
press('Escape')
wait('!document.querySelector("#questions").open')
assert js('document.activeElement.id === "openQuestions" && document.querySelector("#question").value.includes("比較第1、3頁")')
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#source").open')
assert sdk_calls.stat().st_size == 19
click('#openQuestions')
assert js('!answerLink.isConnected && !document.querySelector("#answer").textContent'), 'Stale answer before new preview'
paired = preview_question(1)
assert '學習說明' in paired and '前次對照：PDF 第 1、3 頁' in paired, paired
click('#ask')
wait('document.querySelector("#answer").textContent.includes("不足")')
assert js('document.querySelector("#usage").textContent.includes("20 /")')
assert js('calls.join(",")') == paid + ',/ask1,/ask3'
assert sdk_calls.stat().st_size == 20
assert '學習說明' in preview_question(1), 'A missing answer replaced verified history'
click('#clearChat')
wait('document.querySelector("#questionPreview").textContent.includes("已清除")')
assert js('document.querySelector("#ask").innerText.includes("預覽")')
cleared = preview_question(0)
assert '學習說明' not in cleared and '前次對照' not in cleared
assert js('document.querySelector("#step").innerText.includes("步驟 2 / 3") && !document.querySelector("#lesson").hidden')
paid = js('calls.join(",")')
click('#question')
cdp('Input.insertText', text='補充疑問')
draft = js('document.querySelector("#question").value')
assert '補充疑問' in draft
click('#closeQuestions')
click('#reading')
choose('goal', 'result')
assert js('document.querySelector("#question").value') == draft
assert js('!document.querySelector("#answer").textContent && document.querySelector("#focus").innerText.includes("範例 2")')
choose('goal', 'method')
click('#route button:first-child')
wait('document.querySelector("#step").innerText.includes("步驟 1 / 3") && document.querySelector("#folio").textContent.includes("2 / 3") && !document.querySelector("#image").hidden')
assert js('!document.querySelector("#lesson").hidden && document.querySelectorAll("#anchor blockquote").length === 2 && document.querySelector("#usage").textContent.includes("20 /")')
assert js('calls.join(",")') == paid, 'Returning from step 2 reissued paid work'
reload_page()
wait('!document.querySelector("#lesson").hidden && document.querySelector("#usage").textContent.includes("20 /")')
check_reading(False)
assert js('document.querySelector("#mechanism").textContent.includes("長條")')
assert js('calls.length') == 0, 'Reload reissued a cached lesson'
wait('innerWidth > 760 && document.querySelector("#outline").open')
check_first_screen()
cdp('Emulation.setDeviceMetricsOverride', width=360, height=800, deviceScaleFactor=1, mobile=False)
reload_page()
wait('innerWidth === 360 && !document.querySelector("#lesson").hidden && document.querySelector("#usage").textContent.includes("20 /")')
check_first_screen()
assert js('calls.length') == 0, 'Mobile reload reissued a cached lesson'
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#outline").open')
check_finished()
assert sdk_calls.stat().st_size == 20, 'Reload triggered a model request'
js('window.hold = {}')
click('#openQuestions')
click('#question')
cdp('Input.insertText', text='舊文件的草稿')
click('#closeQuestions')
click('#replace')
wait('!document.querySelector("#start").hidden && !document.querySelector("#switchNotice").hidden')
assert js('document.activeElement.id === "cancelReplace"'), 'No focus on replacement decision'
press('Enter')
assert js('document.activeElement.id === "replace" && document.querySelector("#question").value === "舊文件的草稿"')
press('Enter')
tab_to('#file')
root = cdp('DOM.getDocument')['root']['nodeId']
upload = cdp('DOM.querySelector', nodeId=root, selector='#file')['nodeId']
cdp('DOM.setFileInputFiles', nodeId=upload, files=[str(Path(fixture).with_suffix('.bad.pdf'))])
wait('document.querySelector("#notice").textContent.includes("PDF_HEADER")')
assert js('document.activeElement.id === "cancelReplace"'), 'Open failure lost the return control'
click('#cancelReplace')
assert js('document.activeElement.id === "replace"'), 'Cancel did not return to the document'
assert js('document.querySelector("#question").value') == '舊文件的草稿'
assert js('!document.querySelector("#desk").hidden && !document.querySelector("#lesson").hidden && document.querySelector("#usage").textContent.includes("20 /")')
click('#replace')
root = cdp('DOM.getDocument')['root']['nodeId']
upload = cdp('DOM.querySelector', nodeId=root, selector='#file')['nodeId']
js('hold["/pages-2"] = true')
cdp('DOM.setFileInputFiles', nodeId=upload, files=[other_paper(fixture)])
approve()
wait('release["/pages-2"] !== undefined')
assert js('!document.querySelector("#question").value && !document.querySelector("#answer").textContent')
assert js('document.querySelector("#overview").hidden && !document.querySelector("#overviewText").textContent')
check_bar('逐頁分析階段 0%', 0, 3)
check_bar('估算中', 0, 3)
click('#resume')
js('release["/pages-2"]()')
wait('document.querySelector("#progress").textContent.includes("已暫停 · 下一項：逐頁分析")')
assert sdk_calls.stat().st_size == 21
click('#resume')
# Block the SDK itself, not a response already committed to the lesson cache.
gate = wait_for_mock('lesson')
check_bar('已處理教學 0/4', 0, 4)
replacement = js('calls.join(",")')
assert replacement == f'/replace,/replace,/preflight,/consent,{page_calls},/next0,/steps1'
check_bar('估算中', 0, 4)
assert js('document.querySelector("#usage").textContent.includes("6 /") && document.querySelector("#lesson").hidden && document.querySelector("#retryLesson").hidden && !document.querySelector("#mechanism").textContent && !document.querySelector("#design").textContent && !document.querySelector("#anchor").childElementCount')
reload_page()
wait('!document.querySelector("#desk").hidden && document.querySelector("#progress").textContent.includes("已處理教學 2/4")')
assert js('!calls.length && document.querySelector("#replace").disabled && document.querySelector("#ask").disabled'), 'Reload did not wait safely'
gate.touch()
wait('!document.querySelector("#desk").hidden && !document.querySelector("#replace").disabled && document.querySelector("#usage").textContent.includes("9 /") && !document.querySelector("#lesson").hidden')
assert js('calls.length') == 0, 'Reload reissued an in-flight lesson'
check_bar('已暫停', 3, 4)
check_bar('教學階段 75%', 3, 4)
check_bar('本階段已處理教學 3/4 步 · 全篇筆記成功 3/3 頁', 3, 4)
assert js('document.querySelector("#step").innerText.includes("步驟 1 / 3") && !document.querySelector("#notice").textContent')
assert js('!document.querySelector("#timing").innerText.includes("剩餘")')
js('for (const id of ["level", "goal"]) { const el=document.getElementById(id); el.selectedIndex=1; el.dispatchEvent(new Event("change")); }')
click('#next')
assert js('document.querySelector("#lesson").hidden && document.querySelector("#lessonStatus").textContent.includes("繼續分析") && !calls.length')
js('for (const id of ["level", "goal"]) { const el=document.getElementById(id); el.selectedIndex=0; el.dispatchEvent(new Event("change")); }')
click('#route button:first-child')
js('hold["/steps4"] = true')
click('#resume')
wait('release["/steps4"] !== undefined')
check_bar('預計剩餘約', 3, 4)
click('#openQuestions')
cdp('Input.insertText', text='背景草稿')
click('#closeQuestions')
click('#extras summary')
click('#optional button')
assert js('document.querySelector("#focus").innerText.includes("範例 4")')
click('#route button:nth-child(2)')
click('#manual summary')
assert '必要前置' in js('document.querySelector("#choices").innerText')
click('#choices label:nth-child(4) input')
click('#applySelection')
wait('document.querySelector("#routeNotice").innerText.includes("範例 4")')
assert js('document.activeElement.id === "applySelection" && document.querySelector("#route button").innerText.includes("必要前置")')
choose('level', 'advanced')
choose('goal', 'result')
wait('document.querySelector("#reason").innerText.includes("推論範圍")')
assert js('document.querySelector("#focus").innerText.includes("範例 4") && document.querySelector("#question").value === "背景草稿"')
assert js('calls.join(",") === "/steps4" && localCalls.every(c => c === "/route")') and sdk_calls.stat().st_size == 30
click('#core')
choose('level', 'basic')
choose('goal', 'method')
click('#route button:first-child')
click('#openQuestions')
js('document.querySelector("#question").select()')
cdp('Input.insertText', text='')
click('#closeQuestions')
js('document.querySelector("#guide").scrollTop = 0')
assert js('!document.querySelector("#lesson").hidden && !document.querySelector("#next").disabled && document.querySelector("#ask").disabled')
click('#technicalBox summary')
assert js('document.querySelector("#technicalBox").open && document.querySelector("#focus").innerText.includes("範例 1")')
js('document.querySelector("#guide").scrollTop = 0')
cdp('Emulation.setDeviceMetricsOverride', width=360, height=800, deviceScaleFactor=1, mobile=False)
wait('innerWidth === 360 && !document.querySelector("#outline").open')
check_bar('教學階段 75%', 3, 4)
check_bar('預計剩餘約', 3, 4)
cdp('Emulation.clearDeviceMetricsOverride')
assert js('/預計剩餘約 [1-9]\\d* (分|秒)/.test(document.querySelector("#eta").innerText)')
wait('innerWidth > 760 && document.querySelector("#outline").open')
click('#anchor summary')
js('''window.citation = document.querySelector('#anchor button');
      citation.scrollIntoView({block:'center'});
      citation.focus({preventScroll:true});
      window.offset = () => citation.getBoundingClientRect().top - document.querySelector('#guide').getBoundingClientRect().top;''')
position = js('offset()')
assert js('document.querySelector("#guide").scrollTop > 0 && document.activeElement === citation')
js('release["/steps4"]()')
wait('document.querySelector("#progress").textContent.includes("部分成功") && document.querySelector("#usage").textContent.includes("10 /")')
assert js('document.activeElement === citation'), 'Generation stole citation focus'
assert abs(js('offset()') - position) <= 2, ('Generation moved the passage', position, js('offset()'))
assert js('calls.join(",")') == '/steps4'
assert js('document.querySelector("#technicalBox").open && document.querySelector("#focus").innerText.includes("範例 1")')
check_finished()
assert js('document.querySelector("#counts").textContent.includes("完成教學 2/4") && document.querySelector("#counts").textContent.includes("缺證 1") && document.querySelector("#resume").hidden')
click('#route button:nth-child(3)')
status = js('document.querySelector("#lessonStatus").innerText')
assert '缺證' in status and '不足' in status and js('document.querySelector("#lesson").hidden && document.querySelector("#retryLesson").hidden'), status
click('#route button:nth-child(2)')
status = js('document.querySelector("#lessonStatus").innerText')
assert '失敗' in status and 'MODEL_FIELDS' in status and js('document.querySelector("#lesson").hidden'), status
click('#route button:nth-child(2)')
assert js('!document.querySelector("#retryLesson").hidden && calls.length===1')
js('hold["/lesson2"] = true')
click('#retryLesson')
wait('release["/lesson2"] !== undefined')
check_bar('重試教學中')
js('release["/lesson2"]()')
wait('!document.querySelector("#lesson").hidden && document.querySelector("#retryLesson").hidden && document.querySelector("#usage").textContent.includes("11 /")')
check_finished()
assert js('document.querySelector("#counts").textContent.includes("教學 3/4") && document.querySelector("#progress").textContent.includes("部分成功")')
assert js('calls.join(",")') == '/steps4,/lesson2'
click('#openQuestions')
click('#question')
cdp('Input.insertText', text='部分成功時的草稿')
click('#closeQuestions')
for field, value, topic in [('level', 'advanced', 3), ('goal', 'result', 3)]:
    choose(field, value)
    if field == 'level':
        assert js('''document.querySelector('#focus').innerText.includes('範例 2') &&
                     document.querySelector('#lesson').innerText.includes('先檢查分母') &&
                     document.querySelector('#question').value === '部分成功時的草稿' ''')
        click('#route button:first-child')
    assert js('document.querySelector("#focus").innerText').endswith(f'範例 {topic}？')
    assert js('document.querySelector("#question").value') == '部分成功時的草稿', f'{field} lost draft'
    assert js('calls.join(",")') == '/steps4,/lesson2' and sdk_calls.stat().st_size == 31
reload_page()
wait('document.querySelector("#progress").textContent.includes("部分成功") && document.querySelector("#usage").textContent.includes("11 /")')
check_finished()
assert js('!calls.length && document.querySelector("#counts").textContent.includes("缺證 1")')
assert sdk_calls.stat().st_size == 31

# Three pages, two merges, map and two lessons exhaust the chosen limit. Each authorization failure stops this pass.
js('calls.length = 0; window.release = {}; window.hold = {"/steps1":true}')
click('#replace')
root = cdp('DOM.getDocument')['root']['nodeId']
upload = cdp('DOM.querySelector', nodeId=root, selector='#file')['nodeId']
cdp('DOM.setFileInputFiles', nodeId=upload, files=[other_paper(fixture)])
approve(limit=8)
wait('!!release["/steps1"]')
click('#manual summary')
click('#choices label:nth-child(4) input')
click('#applySelection')
wait('document.querySelector("#mapTitle").innerText.includes("手選")')
choose('goal', 'result')
wait('document.querySelector("#reason").innerText.includes("推論範圍")')
assert js('document.querySelector("#route button").innerText.includes("必要前置") && !document.querySelector("#routeNotice").textContent')
click('#core')
choose('goal', 'method')
click('#manual summary')
click('#route button:first-child')
js('document.querySelector("#guide").scrollTop = 0; release["/steps1"]()')
expected = f'/replace,/preflight,/consent,{page_calls},/next0,/steps1'
for step, status in [(2, 401), (3, 403)]:
    if step == 3:
        assert js('document.querySelector("#usage").textContent.includes("8 / 8")')
        js('window.prompts = []; window.confirm = msg => { prompts.push(msg); return true; }')
        click('#resume')
        expected += ',/steps3'
    wait('!document.querySelector("#desk").hidden && !document.querySelector("#replace").disabled')
    assert js('calls.join(",")') == expected, ('Extra work after HTTP error', status, js('calls'))
    assert sdk_calls.stat().st_size == 37 + step
    check_bar('已暫停', step, 4)
    if step == 3:
        assert js('document.querySelector("#lessonStatus").textContent.includes("HTTP_401")'), 'Background work moved the reader'
        click('#route button:first-child')
    assert js('!document.querySelector("#lesson").hidden && !document.querySelector("#resume").hidden')
    click(f'#route button:nth-child({step})')
    assert js(f'document.querySelector("#lessonStatus").textContent.includes("HTTP_{status}")')
assert js('document.querySelector("#usage").textContent.includes("9 / 9") && prompts.length === 1 && prompts[0].includes("步驟 ID 3")')
js('window.prompts = []; window.confirm = msg => { prompts.push(msg); return false; }')
click('#resume')
assert js('prompts.length === 1 && prompts[0].includes("步驟 ID 4")')
assert js('calls.join(",")') == expected and sdk_calls.stat().st_size == 40, 'Declining extra cost sent work'
check_bar('已暫停', 3, 4)
assert js('document.querySelector("#lessonStatus").textContent.includes("HTTP_403")')
click('#route button:first-child')
assert js('!document.querySelector("#lesson").hidden && !document.querySelector("#resume").disabled')

# Responses still spend a call, but neither an old answer nor a late error belongs to a new prompt.
js('window.confirm = () => true; hold["/ask2"] = hold["/ask1"] = true')
click('#openQuestions')
cdp('Input.insertText', text='前一步的問題')
send_question()
wait('release["/ask2"] !== undefined')
click('#closeQuestions')
click('#compare')
click('#following')
wait('document.querySelector("#folio").textContent.includes("3 / 3")')
click('#reading')
click('#next')
wait('document.querySelector("#focus").textContent.includes("範例 2")')
js('release["/ask2"]()')
wait('document.querySelector("#usage").textContent.includes("10 / 10")')
click('#openQuestions')
assert js('!document.querySelector("#answer").textContent'), 'Stale answer followed the reader to another step'
send_question()
wait('release["/ask1"] !== undefined')
click('#question')
cdp('Input.insertText', text='新草稿')
draft = js('document.querySelector("#question").value')
js('release["/ask1"]()')
wait('document.querySelector("#askUsage").textContent.includes("11 / 11")')
assert '新草稿' in draft and js('document.querySelector("#question").value') == draft
assert js('!document.querySelector("#answer").textContent'), 'Stale error appeared under the draft'
assert sdk_calls.stat().st_size == 42
click('#closeQuestions')
js('window.confirm = msg => { prompts.push(msg); return false; }')

# A failed model map must leave verified page notes and local preferences usable.
js('calls.length = 0; hold["/next0"] = true')
click('#replace')
root = cdp('DOM.getDocument')['root']['nodeId']
upload = cdp('DOM.querySelector', nodeId=root, selector='#file')['nodeId']
cdp('DOM.setFileInputFiles', nodeId=upload, files=[other_paper(fixture)])
approve(limit=8)
wait('release["/next0"] !== undefined')
# Reading a verified page before the new map arrives must not revive the old lesson.
click('#report summary')
wait('document.querySelector("#items button") !== null')
click('#items button')
click('#closeSource')
assert js('!document.querySelector("#card").hidden && !document.querySelector("#notes").hidden')
assert js('document.querySelector("#topic").hidden'), 'Previous topic reappeared before mapping'
assert js('''['step','focus','requires','lessonStatus','retryLesson','next'].every(id =>
    !document.getElementById(id).textContent) && document.querySelector('#retryLesson').hidden &&
    document.querySelector('#next').hidden'''), 'Stale lesson controls'
click('#report summary')
click('#resume')  # A pause during a failed map prevents its automatic retry.
js('release["/next0"]()')
wait('document.querySelector("#progress").textContent.includes("已暫停 · 下一項：重試建立地圖") && !document.querySelector("#ask").disabled')
assert js('document.querySelector("#mapTitle").innerText.includes("模型建圖失敗")')
click('#openQuestions')
click('#question')
cdp('Input.insertText', text='保留草稿')
click('#closeQuestions')
choose('level', 'advanced')
choose('goal', 'result')
assert js('document.querySelector("#question").value === "保留草稿" && document.querySelector("#route").childElementCount === 0')
click('#extract .sources summary')
assert js('document.querySelector("#extract").innerText.includes("Zircon") && document.querySelectorAll("#extract blockquote").length === 1')
click('#report summary')
wait('document.querySelector("#items .error button") !== null')
assert js('document.querySelector("#items .error").innerText.includes("MODEL_FIELDS") && document.querySelector("#items .error button").innerText.includes("重建地圖")')
assert js('''document.querySelectorAll("#items .row > button").length === 4 && document.querySelectorAll("#items .row > details").length === 5''')
assert js('''!document.querySelector("#extract h3") && !/略過|引文不完整/.test(document.querySelector("#extract").textContent)''')
gap = js('''document.querySelector('#items .row[data-work="1"]').innerText''')
assert '僅保留原文引文' in gap and '略過' not in gap and '嘗試' not in gap, gap
assert js('calls.join(",")') == f'/replace,/preflight,/consent,{page_calls},/next0' and sdk_calls.stat().st_size == 48
click('#resume')
wait('document.querySelector("#usage").textContent.includes("8 / 8")')
assert js('document.querySelector("#notes").open && document.querySelector("#topic").hidden')
click('#route button:first-child')
wait('!document.querySelector("#lesson").hidden && document.querySelector("#usage").textContent.includes("8 / 8")')
assert js('document.querySelector("#reason").innerText.includes("重排") && document.querySelector("#routeWarning").innerText.includes("99")')
progress = js('document.querySelector("#progress").textContent + document.querySelector("#counts").textContent')
assert '部分成功' in progress and '筆記引文缺口 1 頁' in progress and '全部完成' not in progress, progress
assert '全篇筆記成功 2/3 頁' in progress, progress
assert js('calls.join(",")') == f'/replace,/preflight,/consent,{page_calls},/next0,/retry0,/steps1' and sdk_calls.stat().st_size == 50
click('#openQuestions')
js('window.prompts = []')
send_question()
assert js('prompts.length === 1 && prompts[0].includes("追問") && document.querySelector("#question").value === "保留草稿"')
assert sdk_calls.stat().st_size == 50 and js('!calls.some(s=>s.startsWith("/ask"))')
js('window.confirm = msg => { prompts.push(msg); return true; }')
click('#ask')
wait('document.querySelector("#answer").textContent.includes("SOURCE_PAGE") && document.querySelector("#usage").textContent.includes("9 / 9")')
assert js('document.querySelector("#question").value === "保留草稿" && prompts.length === 2')
send_question()
wait('document.querySelector("#answer blockquote") && document.querySelector("#usage").textContent.includes("10 / 10")')
assert sdk_calls.stat().st_size == 52 and js('prompts.length === 3 && calls.filter(s=>s.startsWith("/ask")).length === 2')
assert js('document.querySelector("#answer").innerText.includes("已隱藏") && !document.querySelector("#answer .sources").open')
click('#answer .sources summary')
response = js('document.querySelector("#answer").innerText')
assert '已隱藏' in response and 'Zircon calibration' in response and '作者明說' not in response and '實驗資料' not in response, response

# Exercise the fixed regression viewport independently of the font-dependent wrap boundary.
click('#closeQuestions')
click('#replace')
root = cdp('DOM.getDocument')['root']['nodeId']
upload = cdp('DOM.querySelector', nodeId=root, selector='#file')['nodeId']
js('calls.length = 0; window.release = {}; hold["/prepare-2"] = hold["/steps1"] = hold["/steps4"] = true')
cdp('DOM.setFileInputFiles', nodeId=upload, files=[str(Path(fixture).with_suffix('.rate.pdf'))])
wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
cdp('Emulation.setDeviceMetricsOverride', width=264, height=480, deviceScaleFactor=1, mobile=False)
wait('innerWidth === 264 && innerHeight === 480')
js('document.querySelector("#limit").value = 10')
click('#approve')
wait('release["/prepare-2"] !== undefined && !document.querySelector("#outline").open')
assert js('[innerWidth, innerHeight, document.querySelector("#guide").scrollTop]') == [264, 480, 0]
check_bar('逐頁分析階段 0%', 0, 3)
check_bar('估算中', 0, 3)
js('release["/prepare-2"]()')
gate = wait_for_mock('narrow')
assert js('document.querySelector("#guide").scrollTop') == 0
check_bar('教學階段 0%', 0, 4)
wait('document.querySelector("#progress").textContent.includes("已處理教學 2/4")')
assert js('''document.querySelector('#lessonStatus').textContent.includes('生成中') &&
             !document.querySelector('#lessonStatus').textContent.includes('繼續分析')'''), 'Unavailable resume during generation'
click('#toggleOutline')
click('#extras summary')
click('#optional button:first-child')
assert js('!document.querySelector("#lesson").hidden && document.querySelector("#lesson").innerText.includes("作者明說")')
assert not gate.exists() and sdk_calls.stat().st_size == 61, 'Fast lesson waited for slow lesson or resent work'
click('#toggleOutline')
click('#route button:first-child')
js('document.querySelector("#guide").scrollTop = 0')
gate.touch()
wait('release["/steps1"] !== undefined')
check_batches(264, 10, wrap=False)
assert js('calls.join(",")') == f'/replace,/preflight,/consent,{page_calls},/next0,/steps1,/steps4'
assert sdk_calls.stat().st_size == 62 and js('prompts.length === 3')
print('PASS: desktop + 360x800 reading first, 264x480 progress, intermediate and final batches, guide clipping, toolbar clearance, 62 mock calls;', js('navigator.userAgent'))
cdp('Emulation.clearDeviceMetricsOverride')
wait('innerWidth > 760 && document.querySelector("#outline").open')
progress = js('document.querySelector("#progress").textContent + document.querySelector("#counts").textContent')
assert '部分成功' in progress and '完成教學 3/4' in progress and '教學引文缺口 1 步' in progress, progress
click('#next')
assert js('document.querySelector("#lessonStatus").innerText.includes("已隱藏")')
click('#anchor summary')
prose = js('document.querySelector("#lesson").innerText')
assert 'Zircon calibration' in prose and '作者明說' not in prose and '帶讀解釋' not in prose, prose
rate_quotes = js('[...document.querySelectorAll("#anchor blockquote")].map(q => q.innerText)')
assert 'The rate was 1.5‰' in rate_quotes and 'The rate was 1.5' not in rate_quotes, rate_quotes
assert js('document.querySelector("#lessonStatus").innerText.includes("已略過 2 筆")')
click('#next')
assert js('document.querySelector("#lesson").innerText.includes("作者明說")')

def replace_with(path, *, identical=False):
    click('#replace')
    wait('!document.querySelector("#start").hidden && !document.querySelector("#switchNotice").hidden')
    js('calls.length = 0')
    root = cdp('DOM.getDocument')['root']['nodeId']
    upload = cdp('DOM.querySelector', nodeId=root, selector='#file')['nodeId']
    cdp('DOM.setFileInputFiles', nodeId=upload, files=[path if identical else other_paper(path)])
for expected, code in enumerate(('HTTP_413', 'MODEL_LENGTH') * 2, 63):
    missing = expected > 64
    limit = 1 if code == 'MODEL_LENGTH' else 50
    js('window.prompts = []; window.confirm = msg => {prompts.push(msg); return false;}')
    if missing:
        replace_with(str(Path(fixture).with_suffix('.missing.pdf')))
        wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
        assert js('document.querySelector("#volume").innerText.includes("2 / 3")')
        local = js('document.querySelector("#localErrors").innerText')
        assert '第 2 頁' in local and 'PDF_NO_TEXT' in local and '無可用文字' in local, local
        assert sdk_calls.stat().st_size == expected - 1
        js(f'document.querySelector("#limit").value = {limit}')
        click('#approve')
    else:
        replace_with(fixture)
        approve(limit)
    wait('!document.querySelector("#desk").hidden && !document.querySelector("#wholeError").hidden && !document.querySelector("#replace").disabled')
    error = js('document.querySelector("#wholeError").innerText')
    assert code in error and ('不自動重送' in error) == (code == 'HTTP_413') and 'private' not in error, error
    assert js('prompts.length') == int(code == 'MODEL_LENGTH')
    if limit == 1:
        assert js('prompts[0].includes("第 1 頁") && prompts[0].includes("再付費呼叫一次")')
    assert '單頁' in error and '第 1 頁' in error and not js('document.querySelector("#wholeError button") !== null'), error
    if missing:
        assert '第 2 頁' in error and '無可用文字' in error, error
    click('#report summary')
    wait(f'document.querySelector("#items").innerText.includes("{code}")')
    assert js('document.querySelectorAll("#items .row[data-work^=\\"-\\"]").length') == 1
    retries = js('[...document.querySelectorAll("#items .row[data-work=\\"-2\\"] .retry")].map(b => b.innerText)')
    assert not retries if code == 'HTTP_413' else len(retries) == 2 and '第 1 頁' in retries[0] and '只重試' in retries[1], retries
    assert js(f'document.querySelector("#overview").hidden && document.querySelector("#usage").innerText.includes("1 / {limit}")')
    assert js('calls.join(",")') == '/replace,/preflight,/consent,/prepare-2,/pages-2'
    assert sdk_calls.stat().st_size == expected
replace_with(str(Path(fixture).with_suffix('.long.pdf')))
wait('!document.querySelector("#budget").hidden && document.querySelector("#estimate").innerText.includes("逐頁分析 21 次")')
assert js('!document.querySelector("#approve").disabled && document.querySelector("#volume").innerText.includes("21 / 21")')
assert js('calls.join(",")') == '/replace' + ',/preflight' * 7 and sdk_calls.stat().st_size == 66
budget = js('document.querySelector("#budget").innerText')
assert all(x in budget for x in ['第 1 層整合 10 次', '第 5 層整合 1 次', '43–74', '整合輸入量未知']), budget
js('window.release = {}; hold["/prepare-2"] = hold["/prepare-3"] = true; document.querySelector("#limit").value = 41')
click('#approve')
wait('!!release["/prepare-2"]')
check_bar('逐頁分析階段 0%', 0, 21)
assert js('document.querySelector("#eta").innerText.includes("估算中")')
js('release["/prepare-2"]()')
wait('!!release["/prepare-3"]')
check_bar('逐頁分析階段 4%', 1, 21)
check_bar('本階段已處理 1/21 頁 · 全篇筆記成功 1/21 頁', 1, 21)
eta = js('document.querySelector("#eta").innerText')
assert '預計剩餘' in eta, eta
click('#resume')
js('release["/prepare-3"]()')
wait('document.querySelector("#progress").innerText.includes("已暫停")')
assert sdk_calls.stat().st_size == 67
reload_page()
wait('document.querySelector("#progress").innerText.includes("已暫停")')
assert js('!calls.length && document.querySelector("#counts").textContent.includes("已取得筆記 1/21 頁")')
js('hold["/prepare-23"] = true')
click('#resume')
wait('!!release["/prepare-23"]')
check_bar('第 1 層整合階段 0%', 0, 10)
check_bar('本階段已處理 0/10 組 · 全篇筆記成功 21/21 頁', 0, 10)
js('window.prompts = []; window.confirm = msg => { prompts.push(msg); return false; }; release["/prepare-23"]()')
wait('prompts.length && document.querySelector("#wholeError").innerText.includes("MODEL_LENGTH")')
assert js('document.querySelector("#overview").hidden && document.querySelector("#progress").innerText.includes("已暫停 · 下一項：重試第 5 層整合")')
assert js('prompts.length === 1 && prompts[0].includes("第 5 層整合")')
assert sdk_calls.stat().st_size == 107
click('#report summary')
wait('document.querySelector("#items").innerText.includes("重試並繼續分析 · 第 5 層整合")')
assert js('document.querySelectorAll("#items .row > details").length') == 40
report = js('document.querySelector("#report").innerText')
assert '已取得筆記 21/21 頁' in report and '重試整合只重送該對分組的整合資料，不重送圖片' in report, report
assert '概覽不完整' not in report and '嘗試' not in report, report
first = js('document.querySelector("#items .row > details").textContent')
assert '如何看出各組差異？' in first and '核對 PDF 第 1 頁' in first, first
assert not any(s in first for s in ('缺證', '無法判定', '略過', '缺少', '整合', '既有困難', '方法', '結果', '界線', '無效主張')), first
js('window.prompts = []; window.confirm = msg => { prompts.push(msg); return prompts.length === 1; }; hold["/retry-42"] = true')
click('#items .error button')
wait('!!release["/retry-42"]')
assert js('!document.querySelector("#resume").hidden && !document.querySelector("#resume").disabled')
click('#items .row > details > summary')
click('#items .row > details[open] .sources summary')
js('''window.firstGroup = document.querySelector('#items details[open] button');
      firstGroup.scrollIntoView({block:'center'}); firstGroup.focus({preventScroll:true});
      window.beforeMerge = firstGroup.getBoundingClientRect().top; release['/retry-42']()''')
wait('document.querySelector("#progress").innerText.includes("已暫停 · 下一項：建立地圖")')
assert js('document.querySelectorAll("#items .row > details").length === 41')
report = js('document.querySelector("#report").innerText')
assert '費用' in report and not any(s in report for s in ('嘗試', '整合', '略過', '重試逐頁', '失敗 1 組')), report
assert not js('document.querySelector("#items .retry")')
assert js('''document.activeElement === firstGroup && firstGroup.closest('details').open &&
             Math.abs(firstGroup.getBoundingClientRect().top - beforeMerge) <= 2'''), 'Merge rebuilt an open group'
assert js('!document.querySelector("#overview").hidden && document.querySelector("#usage").innerText.includes("42 / 42")')
assert sdk_calls.stat().st_size == 108 and js('prompts.length === 2 && prompts[1].includes("建立地圖")')
click('#resume')
wait('prompts.length === 3 && document.querySelector("#progress").innerText.includes("已暫停 · 下一項：建立地圖")')
assert sdk_calls.stat().st_size == 108
assert js('calls.join(",")') == ','.join(f'/prepare-{i},/pages-{i}' for i in range(3, 43)) + ',/prepare-42,/retry-42'
pair = str(Path(fixture).with_suffix('.pair.pdf'))
replace_with(pair)
wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
js('window.prompts = []; window.confirm = msg => { prompts.push(msg); return false; }; document.querySelector("#limit").value = 3')
js('delete release["/pages-3"]; hold["/pages-3"] = true')
click('#approve')
wait('!!release["/pages-3"]')
click('#resume')
js('release["/pages-3"]()')
wait('document.querySelector("#usage").innerText.includes("2 / 3") && !document.querySelector("#ask").disabled')
js('document.querySelector("#liveLimit").value = 2')
click('#applyLimit')
wait('document.querySelector("#usage").innerText.includes("2 / 2") && !document.querySelector("#resume").disabled')
click('#resume')
wait('prompts.length || document.querySelector("#wholeError").innerText.includes("MERGE_STALLED")')
assert js('prompts') == [], js('prompts')
assert js('document.querySelector("#usage").innerText.includes("2 / 2") && document.querySelector("#resume").hidden')
assert sdk_calls.stat().st_size == 110
# A paused merge can become local-only when QA consumes the last paid request.
for expected, marker in [(113, '作者明說'), (116, 'SOURCE_PAGE')]:
    replace_with(pair)
    wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
    js('prompts.length = 0; delete release["/pages-3"]; hold["/pages-3"] = true; document.querySelector("#limit").value = 3')
    click('#approve')
    wait('!!release["/pages-3"]')
    click('#resume')
    js('release["/pages-3"]()')
    wait('document.querySelector("#usage").innerText.includes("2 / 3") && !document.querySelector("#ask").disabled')
    click('#openQuestions')
    cdp('Input.insertText', text='研究方法？')
    send_question()
    wait('document.querySelector("#askUsage").innerText.includes("3 / 3")')
    assert marker in js('document.querySelector("#answer").innerText'), js('document.querySelector("#answer").innerText')
    click('#closeQuestions')
    click('#resume')
    wait('prompts.length || document.querySelector("#notice").textContent || document.querySelector("#wholeError").innerText.includes("MERGE_STALLED")')
    assert js('prompts') == [], js('prompts')
    assert js('calls.slice(-2).join(",") === "/ask1,/next-4" && document.querySelector("#wholeError").innerText.includes("MERGE_STALLED")'), js('calls')
    assert js('document.querySelector("#usage").innerText.includes("3 / 3") && document.querySelector("#resume").hidden')
    assert sdk_calls.stat().st_size == expected
replace_with(pair)
wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
js('prompts.length = 0; document.querySelector("#limit").value = 3')
click('#approve')
wait('prompts.length && !document.querySelector("#replace").disabled')
if not js('document.querySelector("#report").open'):
    click('#report summary')
wait('document.querySelectorAll("#items .row > details > summary").length === 3')
labels = js('[...document.querySelectorAll("#items .row > details > summary")].map(s => s.innerText)')
assert js('!document.querySelector("#overview").open && document.querySelector("#overview summary").innerText.includes("部分概覽")')
click('#overview summary')
overview = js('document.querySelector("#overview").innerText')
assert '模型筆記缺證：PDF 第 2 頁' in overview and '預檢缺頁' not in overview, (labels, overview)
click('#overview summary')
assert all('概覽不完整' not in label and '嘗試' not in label for label in labels), labels
assert js('document.querySelector("#counts").innerText.includes("失敗 1 頁") && !!document.querySelector("#items .error .retry")')
assert sdk_calls.stat().st_size == 119
# A delayed answer cannot collapse a group or steal its focused PDF link.
click('#items .row > details > summary')
click('#items .row > details[open] .sources summary')
click('#openQuestions')
js('window.confirm = () => true; delete release["/ask1"]; hold["/ask1"] = true')
cdp('Input.insertText', text='這篇的條件？')
send_question()
wait('!!release["/ask1"]')
click('#clearChat')
click('#question')
cdp('Input.insertText', text='補充')
assert js('document.activeElement.id === "question" && document.querySelector("#question").value.includes("補充")')
click('#closeQuestions')
js('''window.groupLink = document.querySelector('#items details[open] button');
      groupLink.scrollIntoView({block:'center'}); groupLink.focus({preventScroll:true});
      window.linkAt = groupLink.getBoundingClientRect().top''')
js('release["/ask1"]()')
wait('!document.querySelector("#clearChat").disabled && document.querySelector("#askUsage").innerText.includes("4 / 4")')
assert js('''document.activeElement === groupLink && groupLink.closest('details').open &&
             Math.abs(groupLink.getBoundingClientRect().top - linkAt) <= 2'''), 'QA redraw lost group focus or location'
click('#openQuestions')
assert js('document.activeElement.id === "question" && !document.querySelector("#answer").textContent')
assert '補充' in preview_question(0)
assert sdk_calls.stat().st_size == 120
# A file picked while another answer is in transit must never inherit the outstanding approval or draft.
js('delete release["/ask1"]; hold["/ask1"] = true')
click('#ask')
wait('!!release["/ask1"]')
click('#closeQuestions')
replace_with(fixture)
wait('document.querySelector("#notice").textContent.includes("等候原篇")')
assert sdk_calls.stat().st_size == 121 and js('calls.length === 0')
js('release["/ask1"]()')
wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
assert js('!document.querySelector("#answer").textContent && !document.querySelector("#question").value && !document.querySelector("#questionPreview").textContent')
assert sdk_calls.stat().st_size == 121 and js('calls.join(",") === "/replace,/preflight"')
# A manually selected successful page survives both evidence repair and map construction, not its answer.
js('window.prompts = []; window.confirm = msg => {prompts.push(msg); return false;}')
approve(limit=5)
wait('!document.querySelector("#desk").hidden && !document.querySelector("#replace").disabled && document.querySelector("#progress").innerText.includes("已暫停 · 下一項：建立地圖")')
assert sdk_calls.stat().st_size == 126 and js('prompts.length === 1'), js('[calls, prompts]')
click('#report summary')
click('#items .row[data-work="1"] button')
click('#closeSource')
click('#openQuestions')
cdp('Input.insertText', text='原頁的問題？')
for work, count in [('#items .error button:last-child', 128), ('#resume', 132)]:
    if work == '#resume':
        click('#closeQuestions')
        click('#items .row[data-work="2"] button')
        click('#closeSource')
        wait('document.querySelector("#folio").textContent.includes("2 / 3") && !document.querySelector("#image").hidden')
        click('#openQuestions')
    assert js('document.activeElement.id === "question" && document.querySelector("#question").value === "原頁的問題？" && !document.querySelector("#ask").disabled'), js('[calls, prompts, document.activeElement.id]')
    js('window.confirm = msg => {prompts.push(msg); return true;}')
    send_question()
    wait('document.querySelector("#answer blockquote") !== null')
    click('#closeQuestions')
    paid = 3 if work == '#resume' else 1  # Two new text-only merges and a map after repair.
    js('window.prompts = []; window.confirm = msg => { prompts.push(msg); return prompts.length <= %d; }' % paid)
    if work == '#resume':
        js('delete release["/next0"]; hold["/next0"] = true')
    click(work)
    if work == '#resume':
        wait('!!release["/next0"]')
        assert js('document.querySelector("#answer blockquote") && document.querySelector("#folio").textContent === "PDF 2 / 3"')
        click('#extract .sources summary')
        js('''window.reading = document.querySelector('#extract button');
              reading.scrollIntoView({block:'center'}); reading.focus({preventScroll:true});
              window.readAt = reading.getBoundingClientRect().top''')
        assert js('document.querySelector("#guide").scrollTop > 0')
        js('release["/next0"]()')
    wait('!document.querySelector("#replace").disabled && document.querySelector("#progress").innerText.includes("已暫停")')
    if work == '#resume':
        assert js('''document.querySelector('#notes').open && document.querySelector('#folio').textContent.includes('2 / 3') &&
                     document.activeElement === reading && Math.abs(reading.getBoundingClientRect().top - readAt) <= 2'''), 'Mapping moved the reader'
    assert sdk_calls.stat().st_size == count, (count, js('calls'))
    click('#openQuestions')
    assert js('''!document.querySelector('#answer').textContent && !document.querySelector('#questionPreview').textContent &&
                 document.querySelector('#question').value === '原頁的問題？' '''), 'Stale answer after ' + work
assert '學習說明' not in preview_question(0)
click('#closeQuestions')
# Keep a scrollable reader even when the first group contains only one supported claim.
cdp('Emulation.setDeviceMetricsOverride', width=1100, height=480, deviceScaleFactor=1, mobile=False)
# No reload or selected page. The first group is already readable before merge or refusal.
movement = []
for limit, expected in [(3, 135), (2, 137)]:
    replace_with(pair)
    wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
    js(f'''window.confirm = () => false; delete release['/prepare-3']; hold['/prepare-3'] = true;
           document.querySelector('#limit').value = {limit}''')
    click('#approve')
    wait('!!release["/prepare-3"]')
    click('#report summary')
    click('#items .row > details > summary')
    click('#items .row > details[open] .sources summary')
    js('''window.linkBefore = document.querySelector('#items details[open] button');
          linkBefore.scrollIntoView({block:'center'}); linkBefore.focus({preventScroll:true});
          window.topBefore = linkBefore.getBoundingClientRect().top''')
    assert js('document.querySelector("#guide").scrollTop > 0')
    js('release["/prepare-3"]()')
    wait('!document.querySelector("#replace").disabled && !document.querySelector("#ask").disabled')
    assert sdk_calls.stat().st_size == expected
    if limit == 3:
        assert js('document.querySelector("#wholeError").innerText.includes("MODEL_LENGTH")')
    else:
        assert js('document.querySelector("#progress").innerText.includes("已暫停")')
    if not js('''linkBefore.closest('details').open && document.activeElement === linkBefore &&
                 Math.abs(linkBefore.getBoundingClientRect().top - topBefore) <= 2'''):
        movement.append(('first group', limit))
cdp('Emulation.clearDeviceMetricsOverride')
replace_with(fixture)
approve(limit=5)
wait('!document.querySelector("#desk").hidden && !document.querySelector("#replace").disabled && document.querySelector("#progress").innerText.includes("已暫停 · 下一項：建立地圖")')
click('#report summary')
click('#openQuestions')
cdp('Input.insertText', text='待確認的問題？')
preview_question()
click('#closeQuestions')
js('''window.prompts = []; window.confirm = msg => { prompts.push(msg); return prompts.length === 1; };
      delete release['/next0']; hold['/next0'] = true''')
click('#resume')
wait('!!release["/next0"]')
js('''window.sourceBefore = document.querySelector('#items .error button');
      sourceBefore.scrollIntoView({block:'center'}); sourceBefore.focus({preventScroll:true});
      window.topBefore = sourceBefore.getBoundingClientRect().top; release['/next0']()''')
wait('!document.querySelector("#replace").disabled && !document.querySelector("#topic").hidden')
if not js('document.activeElement === sourceBefore && Math.abs(sourceBefore.getBoundingClientRect().top - topBefore) <= 2'):
    movement.append('failed page link')
click('#openQuestions')
assert js('''!document.querySelector('#questionPreview').textContent && document.querySelector('#ask').innerText.includes('預覽') &&
             document.querySelector('#question').value === '待確認的問題？' '''), 'Stale preview after mapping'
assert sdk_calls.stat().st_size == 143
assert not movement, movement
click('#closeQuestions')
review = js('document.querySelector("#overview .critique").textContent')
assert all(text in review for text in ('甲篇只比較中段。', '甲篇的中段能否代表整體？', quotes[2])), review
renamed = Path(fixture).with_name('renamed.pdf')
renamed.write_bytes(Path(fixture).read_bytes())
replace_with(str(renamed), identical=True)
wait('!document.querySelector("#budget").hidden')
assert js('!document.querySelector("#readCache").hidden && !document.querySelector("#volume").innerText.includes("快取命中 0")')
estimate = js('document.querySelector("#estimate").innerText')
assert js('document.querySelector("#volume").innerText.includes("缺口")')
assert estimate.startswith('沿用已快取的多頁概覽。未完成工作預估'), estimate
click('#readCache')
wait('!document.querySelector("#desk").hidden && !document.querySelector("#topic").hidden')
assert js('document.querySelector("#ask").disabled && !document.querySelector("#authorize").hidden')
review = js('document.querySelector("#overview .critique").textContent')
assert '甲篇' not in review and quotes[2] not in review, review
assert all(text in review for text in ('比較兩端的計數。', '組別的事件率是否不同？', quotes[1], quotes[3])), review
click('#overview summary')
click('#overview .critique summary')
click('#overview .critique .sources summary')
assert js('document.querySelector("#overview .critique button:nth-of-type(2)").innerText') == '核對 PDF 第 3 頁'
click('#overview .critique button:nth-of-type(2)')
wait('document.querySelector("#folio").textContent === "PDF 3 / 3" && !document.querySelector("#image").hidden')
assert quotes[3] in js('document.querySelector("#extract").textContent')
click('#closeSource')
click('#openSource')
wait('!document.querySelector("#image").hidden')
click('#closeSource')
click('#authorize')
js('window.prompts = []; window.confirm = msg => { prompts.push(msg); return false; }')
click('#purge')
assert js("['教學', '已用次數', '重試紀錄', '再計費', '不能撤回'].every(t => prompts[0].includes(t)) && !calls.includes('/purge')")
js('''window.confirm = () => true; window.realFetch = window.fetch;
      window.fetch = (path, options) => path === '/purge' ? Promise.reject(Error()) : realFetch(path, options)''')
click('#purge')
wait('document.querySelector("#notice").textContent.includes("清除失敗")')
js('window.fetch = realFetch')
reload_page(lambda: click('#purge'))
wait('!document.querySelector("#file").disabled && document.querySelector("#budget").hidden')
root = cdp('DOM.getDocument')['root']['nodeId']
upload = cdp('DOM.querySelector', nodeId=root, selector='#file')['nodeId']
cdp('DOM.setFileInputFiles', nodeId=upload, files=[fixture])
wait('!document.querySelector("#budget").hidden')
assert js('document.querySelector("#volume").innerText.includes("快取命中 0") && !document.querySelector("#volume").innerText.includes("已用 0 次")')
assert sdk_calls.stat().st_size == 143
# Reopen the still-unfinished other paper. Reauthorization is not a blanket overage approval.
click('#decline')
cdp('DOM.setFileInputFiles', nodeId=upload, files=[str(Path(fixture).with_suffix('.other.pdf'))])
wait('!document.querySelector("#budget").hidden && !document.querySelector("#readCache").hidden')
assert js('document.querySelector("#volume").textContent.includes("已用 6 次")')
click('#readCache')
click('#authorize')
wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
js('''document.querySelector('#limit').value = 1;
      window.prompts = []; window.confirm = msg => {prompts.push(msg); return prompts.length === 1;}''')
assert sdk_calls.stat().st_size == 143
click('#approve')
wait('prompts.length === 2 && !document.querySelector("#resume").disabled')
assert js('prompts[0].includes("已用 6 次") && prompts[1].includes("已用 7 次") && prompts.every(p => p.includes("再付費呼叫一次"))')
assert sdk_calls.stat().st_size == 144
js('window.confirm = msg => {prompts.push(msg); return true;}')
click('#resume')
wait('document.querySelector("#usage").textContent.includes("8 / 8") && document.querySelector("#resume").hidden')
assert js('prompts.length === 3 && prompts[2] === prompts[1]') and sdk_calls.stat().st_size == 145
# Old whole-paper keys restore one overview without creating a group tree.
replace_with(str(Path(fixture).with_suffix('.legacy.pdf')), identical=True)
wait('!document.querySelector("#budget").hidden')
estimate = js('document.querySelector("#estimate").innerText')
assert estimate.startswith('沿用已快取的多頁概覽。未完成工作預估 2–33 次'), estimate
assert js('document.querySelector("#volume").innerText.includes("快取命中 1 項")')
click('#readCache')
wait('!document.querySelector("#desk").hidden && !document.querySelector("#replace").disabled')
assert js('document.querySelector("#progress").innerText.includes("全篇筆記成功 2/2 頁")')
click('#report summary')
wait('document.querySelectorAll("#items .row > button").length === 2')
assert not js('document.querySelectorAll("#items .row > details").length')
assert sdk_calls.stat().st_size == 145
# Reopening a failed group must not send the untouched tail on budget consent alone.
long_pdf = Path(fixture).with_suffix('.long.pdf')
replace_with(str(long_pdf))
wait('!document.querySelector("#budget").hidden')
click('#approve')
wait('document.querySelector("#wholeError").innerText.includes("HTTP_413") && !document.querySelector("#replace").disabled')
assert sdk_calls.stat().st_size == 146
replace_with(str(long_pdf.with_suffix('.other.pdf')), identical=True)
wait('!document.querySelector("#budget").hidden')
estimate = js('document.querySelector("#estimate").innerText')
assert ('逐頁分析 20 次＋第 1 層整合 9 次＋第 2 層整合 4 次＋第 3 層整合 2 次。未完成工作預估 35 次' in estimate
        and '第 4 層整合' not in estimate and '第 5 層整合' not in estimate), estimate
js('''document.querySelector('#limit').value = 1;
      window.prompts = []; window.confirm = msg => {prompts.push(msg); return prompts.length === 2;}''')
click('#approve')
wait('!document.querySelector("#desk").hidden && !document.querySelector("#replace").disabled')
assert js('!prompts.length && calls.at(-1) === "/consent" && document.querySelector("#wholeError").innerText.includes("HTTP_413")')
click('#resume')
assert js('prompts.length === 1 && prompts[0].includes("第 2 頁") && calls.at(-1) === "/consent"')
assert sdk_calls.stat().st_size == 146
click('#resume')
wait('prompts.length === 3 && !document.querySelector("#resume").disabled')
assert js('prompts[2].includes("再付費呼叫一次") && prompts[2].includes("第 3 頁") && document.querySelector("#counts").textContent.includes("已取得筆記 1/21 頁")')
assert js('calls.slice(-2).join(",") === "/prepare-3,/pages-3"') and sdk_calls.stat().st_size == 147
# Page one recovers on attempt three; page two retries without another click. Pause during its successful retry.
replace_with(fixture)
js('prompts.length = 0; delete release["/retry-3"]; hold["/retry-3"] = true')
approve()
wait('!!release["/retry-3"]')
assert js('calls.slice(-10).join(",")') == '/prepare-2,/pages-2,/prepare-2,/retry-2,/prepare-2,/retry-2,/prepare-3,/pages-3,/prepare-3,/retry-3'
assert js('document.querySelector("#wholeError").hidden && document.querySelector("#counts").textContent.includes("已取得筆記 1/3 頁")')
click('#report summary')
wait('document.querySelector("#items").innerText.includes("正在重試")')
assert js('document.querySelector("#progress").innerText.includes("第 2/3 次請求") && document.querySelector("#items").innerText.includes("MODEL_JSON")')
assert js('!document.querySelector("#items .retry") && !/private|可手動再試|受阻/.test(document.querySelector("#report").innerText)')
click('#resume')
js('release["/retry-3"]()')
wait('!document.querySelector("#replace").disabled && document.querySelector("#progress").innerText.includes("已暫停")')
assert js('!prompts.length && calls.at(-1) === "/retry-3" && document.querySelector("#counts").innerText.includes("已取得筆記 2/3 頁")')
assert sdk_calls.stat().st_size == 152
cdp('Emulation.setDeviceMetricsOverride', width=360, height=800, deviceScaleFactor=1, mobile=False)
wait('innerWidth === 360')
assert js('document.querySelector("#notePrev").disabled && document.querySelector("#notePage").innerText === "1 / 3"')
click('#noteNext')
wait('document.querySelector("#image").alt.includes("第 2 頁")')
assert js('document.querySelector("#notes").open && document.querySelector("#notes summary").innerText.includes("第 2 頁") && !!document.querySelector("#extract button")'), js('[document.querySelector("#notes").open, document.querySelector("#notes summary").innerText, document.querySelector("#extract").childElementCount]')
click('#noteNext')
assert js('document.querySelector("#noteNext").disabled && document.querySelector("#notes").hidden && document.querySelector("#noteState").innerText.includes("尚未完成")')
click('#notePrev')
assert js('document.querySelector("#folio").textContent.includes("2 / 3") && document.querySelector("#guide").scrollWidth <= document.querySelector("#guide").clientWidth')
assert sdk_calls.stat().st_size == 152
cdp('Emulation.clearDeviceMetricsOverride')
# Resume consumes the saved failure's remaining attempts, never skipping ahead or starting a fourth call.
replace_with(fixture)
js('delete release["/pages-2"]; hold["/pages-2"] = true')
approve()
wait('!!release["/pages-2"]')
assert js('document.querySelector("#liveLimit").valueAsNumber === 100 && !document.querySelector("#toggleUnlimited").disabled')
js('window.confirm = msg => {prompts.push(msg); return false;}')
click('#toggleUnlimited')
assert js('prompts.length === 1 && prompts[0].includes("額外費用") && calls.at(-1) === "/pages-2"')
js('prompts.length=0; window.confirm = msg => {prompts.push(msg); return true;}')
click('#toggleUnlimited')
wait('document.querySelector("#usage").innerText.includes("無限制模式")')
js('document.querySelector("#liveLimit").value=0')
click('#applyLimit')
wait('!document.querySelector("#toggleUnlimited").disabled && document.querySelector("#toggleUnlimited").innerText.includes("恢復 0")')
click('#toggleUnlimited')
wait('document.querySelector("#usage").innerText.includes("1 / 0")')
assert js('prompts.length === 1 && calls.slice(-3).join(",") === "/budget,/budget,/budget"')
js('release["/pages-2"]()')
wait('!document.querySelector("#replace").disabled && !document.querySelector("#retryCost").hidden')
assert js('document.querySelector("#retryCost").innerText.includes("每頁含首次最多 3 次")')
assert sdk_calls.stat().st_size == 153
assert js('document.querySelector("#usage").innerText.includes("1 / 0") && prompts.length === 1')
click('#toggleUnlimited')
wait('document.querySelector("#usage").innerText.includes("無限制模式")')
js('calls.length = prompts.length = 0')
click('#resume')
wait('!document.querySelector("#replace").disabled && document.querySelector("#wholeError").innerText.includes("三次上限")')
assert js('calls.join(",")') == '/prepare-2,/retry-2,/prepare-2,/retry-2'
assert js('document.querySelector("#resume").hidden && !prompts.length') and sdk_calls.stat().st_size == 155
click('#noteNext')
assert js('document.querySelector("#noteState").innerText.includes("尚未完成")')
click('#notePrev')
assert js('document.querySelector("#noteState").innerText.includes("未取得")'), 'Exhausted negative-ID leaf shown as pending'
single = str(Path(fixture).with_suffix('.single.pdf'))
replace_with(single, identical=True)
wait('!document.querySelector("#budget").hidden && !document.querySelector("#approve").disabled')
assert js('!document.querySelector("#unlimited").checked && document.querySelector("#limit").valueAsNumber === 100')
assert '逐頁分析 1 次' in js('document.querySelector("#estimate").innerText')
click('#approve')
wait('!document.querySelector("#lesson").hidden && !document.querySelector("#replace").disabled && document.querySelector("#progress").innerText.includes("全部完成")')
assert sdk_calls.stat().st_size == 158
replace_with(single, identical=True)
wait('!document.querySelector("#budget").hidden && !document.querySelector("#readCache").hidden')
estimate = js('document.querySelector("#estimate").innerText')
assert '沿用已快取的單頁概覽' in estimate and '未完成工作預估 0 次' in estimate and '逐頁分析 1 次' not in estimate, estimate
assert sdk_calls.stat().st_size == 158
click('#readCache')
wait('!document.querySelector("#desk").hidden && !document.querySelector("#replace").disabled')
# Restart after attempt one. Consent retries only the merge; third failure falls back locally.
replace_with(pair)
wait('!document.querySelector("#budget").hidden')
js('prompts.length = 0; window.confirm = msg => {prompts.push(msg); return false;}; document.querySelector("#limit").value = 3')
click('#approve')
wait('prompts.length && !document.querySelector("#replace").disabled')
assert sdk_calls.stat().st_size == 161 and js('prompts[0].includes("第 1 層整合")')
repeat = str(Path(pair).with_suffix('.other.pdf'))
replace_with(repeat, identical=True)
wait('!document.querySelector("#budget").hidden')
estimate = js('document.querySelector("#estimate").innerText')
assert '剩餘最多 2 次' in estimate and '自動重試' in estimate and '未完成工作預估 3–35 次' in estimate, estimate
js('prompts.length = 0; document.querySelector("#limit").value = 5; delete release["/retry-4"]; hold["/retry-4"] = true')
click('#approve')
wait('!!release["/retry-4"]')
assert js('document.querySelector("#wholeError").hidden && document.querySelector("#progress").innerText.includes("第 2/3 次請求")')
js('release["/retry-4"]()')
wait('prompts.length && !document.querySelector("#replace").disabled')
assert js('calls.slice(-4).join(",") === "/prepare-4,/retry-4,/prepare-4,/retry-4" && prompts[0].includes("建立地圖")')
assert sdk_calls.stat().st_size == 163 and js('document.querySelector("#overviewTitle").innerText.includes("備援")')
click('#overview summary')
assert js('document.querySelector("#overview").innerText.includes("未生成該組摘要") && document.querySelectorAll("#overviewPages button").length === 2')
replace_with(repeat, identical=True)
wait('!document.querySelector("#budget").hidden')
assert js('document.querySelector("#estimate").innerText.includes("不再重送該組")')
js('prompts.length = 0; document.querySelector("#limit").value = 8; delete release["/retry0"]; hold["/retry0"] = true')
click('#approve')
wait('!!release["/retry0"]')
assert js('document.querySelector("#mapTitle").innerText.includes("正在重試") && document.querySelector("#progress").innerText.includes("第 2/3 次請求")')
js('release["/retry0"]()')
wait('!document.querySelector("#lesson").hidden && !document.querySelector("#replace").disabled')
assert js('calls.join(",") === "/replace,/preflight,/consent,/next0,/retry0,/steps1" && !prompts.length'), js('calls')
assert sdk_calls.stat().st_size == 166 and js('document.querySelector("#progress").innerText.includes("部分成功")')
# Final omissions, unlike missing optional fields in per-page notes, must be disclosed.
replace_with(pair)
wait('!document.querySelector("#budget").hidden')
click('#approve')
wait('!document.querySelector("#lesson").hidden && !document.querySelector("#replace").disabled')
assert js('document.querySelector("#progress").innerText.includes("部分成功") && document.querySelector("#overviewTitle").innerText.includes("部分概覽")')
click('#overview summary')
assert js('document.querySelector("#overviewText").innerText.includes("部分概覽內容未通過核對")')
assert sdk_calls.stat().st_size == 171
# A provider size rejection never resubmits. Changing mode invalidates the plan, not the draft.
click('#openQuestions')
click('#question')
cdp('Input.insertText', text='實驗如何切分？')
send_question()
wait('document.querySelector("#answer").innerText.includes("HTTP_413") && !document.querySelector("#ask").disabled')
assert js('document.querySelector("#answer").innerText.includes("精簡文字") && document.querySelector("#ask").innerText.includes("預覽")')
preview_question()
click('#textOnly')
assert js('document.querySelector("#question").value === "實驗如何切分？" && !document.querySelector("#questionPreview").innerText && document.querySelector("#ask").innerText.includes("預覽")')
click('#ask')
wait('document.querySelector("#ask").innerText.includes("確認送出") && !document.querySelector("#ask").disabled')
plan = js('document.querySelector("#questionPreview").innerText')
assert '精簡文字' in plan and 'PDF 第 1 頁' in plan and '不傳圖片、筆記或近期對話' in plan, plan
assert sdk_calls.stat().st_size == 172
click('#ask')
wait('document.querySelector("#answer blockquote") && !document.querySelector("#ask").disabled')
assert js('document.querySelector("#answer").innerText.includes("精簡文字") && document.querySelector("#question").value === "實驗如何切分？"')
assert sdk_calls.stat().st_size == 173
click('#closeQuestions')
# No selected page yet. Arrow navigation still starts at page 1.
replace_with(pair)
wait('!document.querySelector("#budget").hidden')
js('delete release["/prepare-2"]; hold["/prepare-2"] = true')
click('#approve')
wait('!!release["/prepare-2"]')
click('#compare')
click('#following')
wait('document.querySelector("#folio").innerText.includes("2 / 2")')
js('release["/prepare-2"]()')
wait('document.querySelector("#wholeError").innerText.includes("HTTP_400") && !document.querySelector("#replace").disabled')
replace_with(repeat, identical=True)
wait('!document.querySelector("#budget").hidden')
assert js('document.querySelector("#estimate").innerText.includes("不自動送出後續工作")')
click('#approve')
wait('!document.querySelector("#desk").hidden && !document.querySelector("#replace").disabled')
assert js('calls.at(-1) === "/consent" && document.querySelector("#wholeError").innerText.includes("HTTP_400")')
assert sdk_calls.stat().st_size == 174
print('PASS: HTTP_413 reopen, no automatic resend, explicit confirmation and individual overage; HTTP_413 and MODEL_LENGTH with/without missing page 2, 21-page analysis and five text-only merge levels, pause/reload, note gaps distinct from preflight, one confirmed retry and local stop without overage before or after successful/failed QA; QA preview, clear, replacement during delayed answers and repair/remap invalidation; first merge failure/refusal and failed page focus, pending preview invalidation, comparison targets; cross-document read-only overview, reauthorization and individual overage approval; single-page and legacy whole-paper cache estimates, blocked merge estimates, split-view citation focus; MODEL_JSON auto retry, pause, resume and three-attempt stop; merge fallback on reopen, map automatic retry, omitted final claims, HTTP_400 stop, QA 413 and explicit compact text preview, 174 total mock calls')
print('PASS: local preflight and consent, QA revision and budget after failure, adaptive layouts, passage position, reduced motion, mobile dialog focus, draft retention across route changes, stale answer removal, draft isolation on replacement, native preference controls during analysis, map failure and recovery, partial quote, HTTP 401/403 stop, single approved and refused overage, viewport progress, phase percentage and ETA, progress hidden after completion and reload, upload, in-flight page and lesson reloads, pause/resume, remap, automatic four-route union, sourced overview, same-step local level switch, main prose, technical detail order and reset, partial success, explicit retry, progressive detail, cross-page evidence, stale image, image during QA, citations, no evidence, cached reload, failed/cancelled/successful replacement')
"""


async def stop(proc):
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass  # The process exited between the returncode check and kill.
    await asyncio.wait_for(proc.wait(), timeout=5)


def checkpoints(folder):
    progress = folder / 'synthetic.progress'
    calls = folder / 'synthetic.calls'
    lines = progress.read_text(encoding='ascii').splitlines() if progress.exists() else []
    recent = [s for s in lines[-5:] if s.replace(' ', '').replace('.', '').isdigit()]
    return f'SDK calls={calls.stat().st_size if calls.exists() else 0}; STEPS line/time(s)={recent}'


async def run_harness(folder, env, steps=None, *, retry_cleanup=True):
    harness = Path.home() / '.local/bin/browser-use.exe'
    action = 'test' if steps else '--reload'
    with tempfile.TemporaryFile(dir=folder) as log:
        proc = await asyncio.create_subprocess_exec(
            harness, *([] if steps else ['--reload']), cwd=folder, env=env,
            stdin=asyncio.subprocess.PIPE if steps else asyncio.subprocess.DEVNULL,
            stdout=log, stderr=asyncio.subprocess.STDOUT)
        try:
            if steps:
                # A full run can exceed 100 s. Renew only for new STEPS, never a stuck wait.
                task = asyncio.create_task(proc.communicate(steps.encode()))
                previous = checkpoints(folder)
                try:
                    for window in range(4):
                        try:
                            await asyncio.wait_for(asyncio.shield(task), timeout=40)
                            break
                        except TimeoutError:
                            current = checkpoints(folder)
                            if task.done() or current == previous or window == 3:
                                raise
                            previous = current
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            else:
                await asyncio.wait_for(proc.wait(), timeout=25)
        except TimeoutError as exc:
            raise TimeoutError(f'browser-use {action} timed out; {checkpoints(folder)}') from exc
        finally:
            if proc.returncode is None:
                await stop(proc)
        log.seek(0)
        output = log.read().decode('utf-8', 'replace').strip()
    if proc.returncode:
        # The daemon and --reload both unlink the same IPC files on shutdown.
        if (not steps and retry_cleanup and 'PermissionError: [WinError 5]' in output
                and any(f'bu-{folder.name}.{ext}' in output for ext in ('port', 'pid'))):
            await asyncio.sleep(0.2)
            return await run_harness(folder, env, retry_cleanup=False)
        raise RuntimeError(f'browser-use {action} failed: {proc.returncode}\n{output or "no child output"}')
    return output


async def seed_legacy_whole(fixture, api):
    content = make_pdf([p1, p2])
    fixture.with_suffix('.legacy.pdf').write_bytes(content)
    async with document(content) as doc:
        signatures = [(p, digest(await doc.pair(p))) for p in (1, 2)]
    notes = {str(p): evidence(p) for p in (1, 2)}
    claim = dict(text='已核對', citations=[dict(page=p, quote=notes[str(p)]['quotes'][0]) for p in (1, 2)])
    overview = dict(pages=[1, 2], gaps=[], note_gaps=[], visuals=[], omitted=0, missing_core=False,
                    question=claim, method=claim, result=claim, difficulty=None, limits=None, critique=None)
    cache = Cache(fixture.parent / 'cache', content, [str(api.base_url), 'mock', 1, 1])
    cache.used = 1
    cache.save(digest([[-1, 2], signatures]), dict(overview=overview, notes=notes, errors={}))


async def smoke(folder):
    fixture = folder / 'synthetic.pdf'
    fixture.write_bytes(pdf)
    # Helvetica StandardEncoding: octal 275 is the per-mille sign.
    rate = label(24, 240, r'The rate was 1.5\275.')
    fixture.with_suffix('.rate.pdf').write_bytes(make_pdf([p1 + rate, p2, p3]))
    fixture.with_suffix('.missing.pdf').write_bytes(make_pdf([p1, '', p3]))
    fixture.with_suffix('.long.pdf').write_bytes(make_pdf([p1] * 21))
    fixture.with_suffix('.pair.pdf').write_bytes(make_pdf([p1, p1]))
    fixture.with_suffix('.single.pdf').write_bytes(make_pdf([p1]))
    fixture.with_suffix('.bad.pdf').write_bytes(b'bad')
    env = {k: str(folder) for k in ('USERPROFILE', 'TEMP', 'TMP', 'HOME', 'LOCALAPPDATA', 'APPDATA', 'BH_HOME')}
    env.update(SystemRoot=r'C:\Windows', WINDIR=r'C:\Windows', PATH=r'C:\Windows\System32', PYTHONUTF8='1',
               ProgramFiles=r'C:\Program Files', ProgramData=r'C:\ProgramData', SYSTEMDRIVE='C:',
               BH_TELEMETRY='0', BH_UPDATE_CHECK='0', BH_RECORD='0', BH_TAB_MARKER='0',
               BU_NAME=folder.name, BH_RUNTIME_DIR=str(folder / 'ipc'), BH_TMP_DIR=str(folder / 'logs'),
               PYTHON_DOTENV_DISABLED='1', BROWSER_USE_NO_UPDATE_CHECK='1',
               ANONYMIZED_TELEMETRY='0', HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1',
               NO_PROXY='127.0.0.1,localhost')
    profile = folder / 'user'
    for name in ('Local', 'Roaming', 'LocalLow'):
        (profile / f'AppData/{name}').mkdir(parents=True)
    env.update(USERPROFILE=str(profile), LOCALAPPDATA=str(profile / 'AppData/Local'), APPDATA=str(profile / 'AppData/Roaming'))
    chrome = await asyncio.create_subprocess_exec(
        r'C:\Program Files\Google\Chrome\Application\chrome.exe', '--headless=new', '--no-first-run',
        '--no-default-browser-check', '--disable-background-networking', '--disable-sync', '--disable-component-update',
        '--disable-gpu', '--disable-crash-reporter', '--disable-breakpad', '--enable-automation',
        '--host-resolver-rules=MAP localhost 127.0.0.1, MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--remote-debugging-port=0',
        '--window-size=1400,1000', f'--user-data-dir={folder / "profile"}', 'about:blank',
        cwd=folder, env=env, stderr=asyncio.subprocess.DEVNULL)
    try:
        port_file = folder / 'profile/DevToolsActivePort'
        for _ in range(150):
            if chrome.returncode is not None:
                raise RuntimeError(f'Isolated Chrome exited during startup: {chrome.returncode}')
            try:
                port, resource = port_file.read_text().splitlines()
                break
            except (FileNotFoundError, PermissionError, ValueError):
                await asyncio.sleep(0.1)
        else:
            raise TimeoutError('Isolated Chrome did not publish DevToolsActivePort')
        env['BU_CDP_WS'] = f'ws://127.0.0.1:{port}{resource}'
        plan = paths([2, 1, 3, 1])
        plan['steps'][0]['pages'] = [2, 1]
        plan['steps'][3]['requires'] = [1]
        plan['basic_method']['ids'] = [1, 2, 3]
        plan['basic_result']['ids'] = [3, 2]
        plan['advanced_method']['ids'] = [3, 1]
        plan['advanced_result']['ids'] = [1, 4]
        first_page, replacement_lesson, narrow_lesson = [evidence(1)], lesson(2, 1), lesson(2, 1)

        def integrate(req):
            data = merged(req)
            data['overview']['result']['text'] = '比較兩端的計數。'
            data['overview']['limits']['text'] = '結果僅適用於合成組別。'
            return data

        def pages(*notes):
            return [[note] for note in notes] + [integrate, integrate]

        complete = pages(evidence(1), evidence(2), evidence(3))
        partial = dict(evidence(1), quotes=[evidence(1)['quotes'][1], '@missing'])
        partial_lesson = lesson(1)
        partial_lesson['lesson']['citations'].extend(['@missing', dict(page=1, quote='The rate was 1.5'),
                                                     dict(page=1, quote='The rate was 1.5‰')])
        partial_answer = wire(1)
        partial_answer['citations'].append('@missing')
        invalid = paths([1])
        invalid['steps'][0]['focus'] = 'invalid'
        repaired = paths([1])
        repaired['steps'][0]['requires'] = [99]
        def missing_difficulty(req):
            data = chapter_response(req)
            data['overview'].update(difficulty=None, result=None, limits=None,
                                    method=dict(text='無效主張', pages=[1], citations=['@missing']))
            return data

        def note_gap(req):
            data = chapter_response(req)
            data['overview']['limits'] = data['overview']['question']
            if data['pages'][0]['page'] == 2:
                data['pages'][0]['note']['quotes'] = ['@missing']
                data['overview']['visuals'] = []
            return data

        def dense_chapter(req):
            data = chapter_response(req)
            # Two valid overviews exceed the merge context without inflating the QA notes.
            critique = data['overview']['critique']
            for field in critique.keys() - {'target', 'verdict'}:
                critique[field] = '條件' * 3900
            return data

        def another_claim(req):
            data = integrate(req)
            overview = data['overview']
            fragments = json.loads(json.loads(req.content)['messages'][1]['content'])['fragments']['2']
            ref = next(k for k, text in fragments.items() if 'Amber counts rose' in text)
            overview['result'] = dict(text='甲篇只比較中段。', pages=[2], citations=[ref])
            overview['critique']['problem'] = '甲篇的中段能否代表整體？'
            return data

        def omitted_final(req):
            data = chapter_response(req)
            data['overview']['difficulty'] = dict(data['overview']['difficulty'], citations=['@missing'])
            return data
        responses = iter([first_page, [evidence(1)], [evidence(1)], integrate, integrate,
                          evidence(2), integrate, integrate, paths([1, 2]), lesson(1), lesson(2),
                          evidence(3), integrate, plan, lesson(2, 1), lesson(1), lesson(3), lesson(1),
                          dict(wire(3, 1), intent='compare', targets=[1, 3]), wire(),
                          *complete, plan, replacement_lesson, {}, dict(lesson=None),
                          lesson(1), lesson(1), *complete, plan,
                          lesson(2, 1), httpx.Response(401, text='unauthorized'), httpx.Response(403, text='forbidden'),
                          wire(1), dict(wire(), citations=[dict(page=9, quote='錯頁')]),
                          *pages(partial, evidence(2), evidence(3)), invalid, repaired, lesson(1),
                          dict(wire(), citations=[dict(page=9, quote='錯頁')]), partial_answer,
                          *complete, plan, narrow_lesson, lesson(1), lesson(3), partial_lesson,
                          httpx.Response(413, text='private'), reply('private', 'length'),
                          httpx.Response(413, text='private'), reply('private', 'length'),
                          missing_difficulty, *[chapter_response] * 39, reply('private', 'length'), chapter_response,
                          dense_chapter, dense_chapter, dense_chapter, dense_chapter, wire(1),
                          dense_chapter, dense_chapter, dict(wire(), citations=[dict(page=9, quote='錯頁')]),
                          note_gap, note_gap, chapter_response, wire(1), wire(1),
                          *pages(evidence(1), evidence(1), evidence(1)), wire(1), evidence(2), wire(1), integrate, integrate, paths([1, 2]),
                          missing_difficulty, chapter_response, reply('private', 'length'),
                          missing_difficulty, chapter_response, [evidence(1)], [evidence(1)], [evidence(1)], integrate, another_claim,
                          paths([1, 1]), lesson(1), lesson(1), httpx.Response(413, text='private'), chapter_response,
                          reply('private'), reply('{"private":'), [evidence(1)], reply('private'), [evidence(2)],
                          reply('private'), reply('private'), reply('private'),
                          [evidence(1)], paths([1]), lesson(1),
                          chapter_response, chapter_response, {}, {}, {}, {}, paths([1]), lesson(1),
                          chapter_response, chapter_response, omitted_final, paths([1]), lesson(1),
                          httpx.Response(413, text='private'), wire(1), httpx.Response(400)])

        chapter_calls = []
        async def handle(req):
            with fixture.with_suffix('.calls').open('ab') as log:
                log.write(b'.')
                count = log.tell()
            result = next(responses)
            if 67 <= count <= 108:  # Include the rejected final merge and its explicit retry.
                content = json.loads(req.content)['messages'][1]['content']
                if isinstance(content, list):
                    assert len(content) == 2 and content[1]['image_url']['url'].startswith('data:image/png;base64,')
                    chapter_calls.append(json.loads(content[0]['text'])['page'])
                else:
                    assert 'image_url' not in content
                    chapter_calls.append([group['pages'] for group in json.loads(content)['groups']])
            if callable(result):
                content = json.loads(req.content)['messages'][1]['content']
                if result in (integrate, another_claim) or isinstance(content, str):
                    assert isinstance(content, str) and len(json.loads(content)['groups']) == 2 and 'image_url' not in content
                else:
                    assert len(content) == 2 and content[1]['image_url']['url'].startswith('data:image/png;base64,')
                return respond(req, result(req))
            if isinstance(result, httpx.Response):
                return result
            if result is first_page or result is replacement_lesson or result is narrow_lesson:
                stage = 'page' if result is first_page else 'lesson' if result is replacement_lesson else 'narrow'
                fixture.with_suffix(f'.{stage}.started').touch()
                gate = fixture.with_suffix(f'.{stage}.release')
                async with asyncio.timeout(30):
                    while not gate.exists():
                        await asyncio.sleep(0.05)
            if isinstance(result, list):
                content = json.loads(req.content)['messages'][1]['content']
                assert len(content) == 2 and content[1]['image_url']['url'].startswith('data:image/png;base64,')
                n = json.loads(content[0]['text'])['page']
                if count <= 3:
                    assert n == count
                    fixture.with_suffix(f'.{n}.url').write_text(content[1]['image_url']['url'])
                result = whole(req, result)
                if not result['overview']['limits']:
                    result['overview']['limits'] = result['overview']['difficulty']
            if isinstance(result, dict) and 'quotes' in result:
                result = whole(req, [result])['pages'][0]['note']
            return respond(req, result)

        async with (mocked(handle) as api, service(api, 'mock', cache_dir=folder / 'cache') as url):
            await seed_legacy_whole(fixture, api)
            profile_arg = f'--user-data-dir={folder / "profile"}'
            steps = f'''link = {url!r}
fixture = {str(fixture)!r}
assert {profile_arg!r} in cdp('Browser.getBrowserCommandLine')['arguments'], 'Unexpected Chrome profile'
try:
    from websockets.sync.client import connect
    new_tab(link)
    tab = current_tab()
    activate_tab(tab)  # Background tabs suppress viewport change notifications.
    assert wait_for_load(), 'Initial load timed out'
    with connect('ws://127.0.0.1:{int(port)}/devtools/page/' + tab['targetId'], proxy=None) as page_socket:
        try:
            exec(compile({STEPS!r}, '<ui_smoke.STEPS>', 'exec'), globals().copy())
        except AssertionError as exc:
            raise AssertionError('STEPS line %s: %s' % (exc.__traceback__.tb_next.tb_lineno, exc)) from None
finally:
    cdp('Browser.close')
'''
            try:
                output = await run_harness(folder, env, steps)
                print(checkpoints(folder))
                assert next(responses, None) is None, 'Unconsumed SDK mock responses'
                # Independent of work IDs and model replies: adjacent ranges, odd tails carried forward.
                pages = list(range(1, 22))
                pairs = [[pages[i:i+w], pages[i+w:i+2*w]] for w in (1, 2, 4, 8, 16)
                         for i in range(0, len(pages)-w, 2*w)]
                assert chapter_calls == pages + pairs + [pairs[-1]], chapter_calls
            finally:
                await run_harness(folder, env)
    finally:
        await stop(chrome)
    return output


if __name__ == '__main__':
    tmp = tempfile.TemporaryDirectory()
    try:
        result = asyncio.run(smoke(Path(tmp.name)))
    finally:
        # Chrome subprocesses can briefly retain profile handles on Windows.
        deadline = time.monotonic() + 5
        while True:
            try:
                tmp.cleanup()
                break
            except OSError as exc:
                if getattr(exc, 'winerror', None) not in (5, 32, 145) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
    print(result)
