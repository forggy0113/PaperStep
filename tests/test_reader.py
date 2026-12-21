"""Exercise the real local PDF adapter and inspect only synthetic SDK traffic."""
import asyncio
import base64
from io import BytesIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from PIL import Image

from paperstep.paper import Paper, document, page_png
from paperstep.reader import Reader, connect, verified
from tests.synthetic import dense_pdf, pdf
from tests.test_check_api import reply

TEXT = [
    'Synthetic methods\n\nZircon calibration used exactly 27 synthetic records.\nThe control received no treatment; all labels were fixed.\n\n41',
    'Synthetic measurements\n\nAmber counts rose from 2 to 6, then fell to 4.\n\n8\n\n6\n\n4\n\n2\n\n0\n\nA B C\n\nFigure 1. Amber counts by group.\n\n42',
    'Synthetic comparison\n\nTable 1. Cobalt counts by group.\n\nGroup\nCount\n\nD\n3\n\nE\n7\n\nD\nE\n\nFigure 2. Raster comparison of D and E.\nResults apply only to synthetic groups.\n43',
]


def evidence(n):
    return dict(question=f'研究問題 {n}', motivation='研究動機', mechanism='控制處理條件',
                figures='圖表與比較', conditions='實驗條件', limits='未報告信賴區間',
                quotes=[TEXT[n-1].splitlines()[i] for i in (0, 2)], difficulty=n)


def paths(pages):
    ids = list(range(1, len(pages) + 1))
    steps = [dict(question=f'如何讀懂範例 {i}？', pages=[n], requires=[], hurdle='別把計數當比率')
             for i, n in enumerate(pages, 1)]
    return dict(steps=steps, basic_method=dict(ids=ids, reason='先熟悉名詞，再拆解方法'),
                basic_result=dict(ids=ids[::-1], reason='先讀圖例，再比較結果'),
                advanced_method=dict(ids=ids[::-1], reason='先看對照設計，再查前提'),
                advanced_result=dict(ids=ids, reason='先看差異，再查驗數據'))


def recommendation(mapped):
    # Compare all original fields independently of the added local metadata.
    fields = ('question', 'pages', 'requires', 'hurdle')
    plan = dict(steps=[{k: step[k] for k in fields} for step in mapped['steps']])
    for name in ('basic_method', 'basic_result', 'advanced_method', 'advanced_result'):
        route = mapped[name]
        plan[name] = dict(ids=route['ids'], reason=route['reason'].split('。', 1)[1])
    return plan


def citation(n):
    return dict(page=n, quote=TEXT[n-1].splitlines()[2])


def critique():
    return dict(problem='組別的事件率是否不同？', success='同分母下比較事件率', necessary='觀察時間相同，不一定要畫長條圖。',
                inference='分母可能改變排序。', assumption='各組曝光量相同', alternative='若 B 組人多，事件數也可能更多。',
                test='固定觀察時間後除以人數。', expected='率的排序仍一致。', refutation='若排序反轉，就不能以件數代替率。',
                verdict='證據不足')


def lesson(*pages):
    return dict(lesson=dict(critique=critique(), visuals=[],
                            method_focus='方法上，按組累計會忽略曝光時間。', result_focus='結果只比較相同觀察期的件數。',
                            conclusion='因此只能說哪組件數多，還不能說哪組更常發生。',
                            analysis='因為每多一筆事件都增加分子，母體規模也能造成差異。',
                            judgment='若要排除規模效應，必須取得分母；目前只能比較總量。',
                            analogy_limit='一格代表一筆，若各筆權重不同，長條類比就失效。',
                            intuition='想知道哪組記得多，先把每組的記錄排成一列。',
                            prerequisite='這裡的 Count 就是這一列的件數，不是比率。',
                            design='比較組別時要先檢查分母。各組總人數未知，就不能用件數判定哪組發生率較高。',
                            cause='每組的記錄數不同', mechanism='依組別計數後，把每筆記錄累加到對應長條。',
                            result='因為每多一筆，對應的長條就多一格，所以高度差能回答件數相差多少。',
                            author='回到圖中，作者用長條的高度表示各組計數。',
                            example='假設 B 組原有 6 筆記錄，每筆在長條上佔一格，共 6 格。',
                            change='只讓 B 組多一筆，其他條件不變；計數從 6 變 7，長條就多一格。',
                            inference='可能與樣本量有關，並非已證實。', limits='未交代分母。',
                            task='指出圖上的兩組計數；能說明為何不能直接換成百分比就完成。',
                            citations=[citation(n) for n in pages]))


def answer(*pages):
    return dict(visuals=[], citations=[citation(n) for n in pages], author='實驗資料', explain='學習說明', inference='證據有限')


def wire(*pages):
    return dict(answer(*pages), intent='other', targets=[])
def mocked(handler):
    return connect('https://unit.invalid/v1', 'test-only', httpx.MockTransport(handler))


def whole(req, notes):
    """Synthetic response: use only the fragment IDs the actual SDK request supplied."""
    content = json.loads(req.content)['messages'][1]['content']
    layers = [json.loads(item['text']) for item in content[::2]]
    pages, refs = [], {}
    for layer, note in zip(layers, notes, strict=True):
        n = layer['page']
        ids = {text.strip(): key for key, text in layer['fragments'].items()}
        quotes = [ids.get(q, q) if isinstance(q, str) else q for q in note['quotes']]
        pages.append(dict(page=n, note=dict(note, quotes=quotes)))
        refs[n] = list(layer['fragments'])[min(1, len(ids) - 1)]
    first, last = layers[0]['page'], layers[-1]['page']
    def claim(text, *numbers):
        chosen = list(dict.fromkeys(numbers))
        return dict(text=text, pages=chosen, citations=[refs[n] for n in chosen])
    overview = dict(question=claim('如何看出各組差異？', first), difficulty=claim('樣本數不同。', first),
                    method=claim('先核對控制條件。', first), result=claim('比較兩端的計數。', first, last),
                    limits=None, visuals=[], critique=dict(critique(), target='result'))
    for key, text in layers[-1]['fragments'].items():
        if text.strip() == 'Results apply only to synthetic groups.':
            overview['limits'] = dict(text='結果僅適用於合成組別。', pages=[last], citations=[key])
    if 2 in refs:
        overview['visuals'].append(dict(page=2, location='圖 1 橫軸 B 組', units='縱軸為件數', clarity='趨勢', reading='高於 A 組'))
    return dict(overview=overview, pages=pages)


def sequential(notes):
    """One real SDK request per page followed by N−1 text-only merges."""
    return [[note] for note in notes] + [merged] * (len(notes) - 1)


def merged(req):
    context = json.loads(json.loads(req.content)['messages'][1]['content'])
    left, right = context['groups']
    pages = left['pages'] + right['pages']
    refs = context['fragments']
    def claim(*numbers, limit=False):
        ids = []
        for n in numbers:
            parts = refs[str(n)]
            quote = 'Results apply only to synthetic groups.' if limit else TEXT[(n - 1) % 3].splitlines()[2]
            ids.append(next((k for k, v in parts.items() if v.strip() == quote), next(iter(parts))))
        return dict(text='核對兩端引文', pages=list(numbers), citations=ids)
    start = claim(pages[0])
    return dict(pages=pages, overview=dict(question=start, difficulty=start, method=start,
        result=claim(pages[0], pages[-1]), limits=claim(pages[-1], limit=True),
        visuals=left['visuals'] + right['visuals'], critique=dict(critique(), target='result')))


def respond(req, result):
    if callable(result):
        result = result(req)
    return reply(json.dumps(whole(req, result) if isinstance(result, list) else result))


class Citations(unittest.TestCase):
    def test_valid_quote_overlaps_rejected_partial_word(self):
        quote = 'significant; significant'
        self.assertEqual(verified('non-significant; significant; significant', quote), quote)

    def test_compounds_and_grouped_numbers_are_indivisible(self):
        for separator in ('-', '‐', '‑', '–', '\u00ad', '－', '-\n'):
            token = 'non' + separator + 'significant'
            with self.subTest(token=token):
                for part in ('non', 'significant', 'significant effect'):
                    with self.assertRaisesRegex(ValueError, '引文'):
                        verified(token + ' effect', part)
                self.assertEqual(verified(token + ' effect', token), token)
        for separator in ('\u202f', '\u00a0', '\u2009', '\u2007', ' ', "'", '’'):
            token = '−1' + separator + '234.5%'
            with self.subTest(token=token):
                for part in ('−1', '234.5%', '234.5% decrease'):
                    with self.assertRaisesRegex(ValueError, '引文'):
                        verified(token + ' decrease', part)
                self.assertEqual(verified(token + ' decrease', token), token)
        self.assertEqual(verified('non-significant; significant effect', 'significant'), 'significant')
        self.assertEqual(verified('1 2 3\n234.5%', '234.5%'), '234.5%')
        self.assertEqual(verified('−1\u202f234\u202f567.5%', '−1 234 567.5%'), '−1\u202f234\u202f567.5%')

    def test_comma_separates_fractions(self):
        text = '1/2,3/4'
        for quote in ('1/2', '3/4'):
            with self.subTest(quote=quote):
                self.assertEqual(verified(text, quote), quote)
        with self.assertRaisesRegex(ValueError, '引文'):
            verified(text, '4')

    def test_complete_fraction_and_scientific_values_only(self):
        for value, parts in [('1/2', ('1', '2 reduction.')),
                             ('−1 ⁄ 2%', ('−1', '2%', '1 ⁄ 2%')),
                             ('1,249/2,359.5', ('1', '249/2,359.5', '1,249/2', '359.5')),
                             ('1.25 × 10^−3', ('1.25', '10^−3', '−3', '3 reduction.')),
                             ('1.25 × 10^(−3)', ('1.25', '10^(−3)', '−3')),
                             ('2 x 10⁻⁴', ('2', '10⁻⁴', '⁴')),
                             ('10^6', ('10', '6')),
                             ('2 × 10^{-3}', ('2', '10^{-3}', '-3')),
                             ('1.2×10−5', ('1.2', '10−5', '5')),
                             ('1.25e-3', ('1.25', '3'))]:
            text = f'A {value} reduction.'
            with self.subTest(value=value):
                self.assertEqual(verified(text, value), value)
                self.assertEqual(verified(text, value + ' reduction.'), value + ' reduction.')
                for part in parts:
                    with self.assertRaisesRegex(ValueError, '引文', msg=part):
                        verified(text, part)
        self.assertEqual(verified('A 1/2 reduction. A 2 reduction.', '2 reduction.'), '2 reduction.')
        for quote in ('1', '2', '中', 'A'):
            self.assertEqual(verified('A 1 或 2 中', quote), quote)

    def test_punctuation_is_not_evidence(self):
        for quote in ('.', '。', '…', '—', '_', ' , '):
            with self.subTest(quote=quote), self.assertRaisesRegex(ValueError, '引文'):
                verified('Methods. 。 … — _ , ', quote)

    def test_no_partial_words_or_numbers(self):
        text = '無效 ineffective，下降-125.75% 或 −0.35 ％，另見 1,249.2。'
        for quote in ('effective', 'ineffect', '25.75%', '125.75%', '-125', '-125.75', '75%',
                      '0.35', '0.35 ％', '35 ％', '249.2', '1,249'):
            with self.subTest(quote=quote), self.assertRaisesRegex(ValueError, '引文'):
                verified(text, quote)
        for quote in ('無效', '下降', '-125.75%', 'ineffective', '−0.35 ％', '1,249.2'):
            self.assertEqual(verified(text, quote), quote)
        self.assertEqual(verified('ineffective; effective\n treatment', 'effective treatment'), 'effective\n treatment')
        self.assertEqual(verified('文中有中文English說明。', '中文English'), '中文English')


class RenderFormats(unittest.TestCase):
    def test_png_and_jpeg_preserve_entire_decoded_image(self):
        frame = Image.new('RGB', (41, 73), 'white')
        frame.paste('blue', (0, 0, 16, 32))
        frame.paste('red', (31, 64, 41, 73))
        for fmt in ('PNG', 'JPEG'):
            with self.subTest(fmt=fmt):
                buf = BytesIO()
                frame.save(buf, fmt)
                raw = buf.getvalue()
                part = dict(type='image', mimeType='image/' + fmt.lower(), data=base64.b64encode(raw).decode())
                result = page_png([part])
                with Image.open(BytesIO(raw)) as original, Image.open(BytesIO(result)) as converted:
                    self.assertEqual(original.format, fmt)
                    self.assertEqual(converted.format, 'PNG')
                    self.assertEqual(converted.size, (41, 73))
                    self.assertEqual(converted.tobytes(), original.tobytes())
                if fmt == 'PNG':
                    self.assertEqual(result, raw)
                part['mimeType'] = 'image/png' if fmt == 'JPEG' else 'image/jpeg'
                with self.assertRaises(OSError):
                    page_png([part])


async def act(reader, intent, **args):
    """Send the visible revision and target, as the browser would."""
    view = reader.state()
    args.setdefault('revision', view['budget_revision' if intent == 'budget' else 'revision'])
    if intent == 'next':
        args.setdefault('page', view['pending'])
    if intent == 'ask' and 'approval' not in args:
        preview = await reader.act('preview', **args)
        args['approval'] = preview['approval']
    return await reader.act(intent, **args)


async def read_pages(reader):
    view = reader.state()
    while view['pending'] is not None and view['pending'] < 0:
        n = view['pending']
        view = await act(reader, 'next')
        if n in view['errors']:
            break
    return view


async def ready(doc, client, model, limit=50):
    reader = Reader(doc, client, model)
    while reader.state()['estimate'] is None:
        await act(reader, 'preflight')
    await act(reader, 'consent', limit=limit)
    return reader


class Integration(unittest.IsolatedAsyncioTestCase):
    async def test_pdf_process_does_not_inherit_credentials(self):
        fake = dict(API_KEY='test-only', MODEL='mock', API_BASE_URL='https://unit.invalid/v1')
        with (patch.dict(os.environ, fake), patch('asyncio.create_subprocess_exec', side_effect=OSError) as launch,
              self.assertRaises(OSError)):
            await Paper(Path('unused')).start()
        self.assertFalse(fake.keys() & launch.call_args.kwargs['env'].keys())

    async def test_dense_paper_full_text_and_image(self):
        received = []
        def handle(req):
            content = json.loads(req.content)['messages'][1]['content']
            received.append(content)
            notes = [dict(evidence(1), quotes=[next(iter(json.loads(item['text'])['fragments']))]) for item in content[::2]]
            return respond(req, notes)

        # Even if the provider can accept the entire document, send one page per request.
        async with document(dense_pdf()) as doc, mocked(handle) as client:
            with patch.object(Reader, 'MAX_BYTES', 64 << 20):
                reader = await ready(doc, client, 'mock')
            for _ in range(15):
                view = await act(reader, 'next')
            self.assertEqual(view['errors'], {})
            self.assertEqual((len(received), view['used'], {len(c) for c in received}), (15, 15, {2}))
            for n, (layer, image) in enumerate(received, 1):
                text = ''.join(json.loads(layer['text'])['fragments'].values())
                raw = base64.b64decode(image['image_url']['url'].split(',')[1], validate=True)
                rows = 1 if n in (9, 12, 15) else 63
                self.assertEqual(text.count('The calibration'), rows)
                self.assertTrue(text.endswith(f'End of page {n}'))
                self.assertTrue(raw.startswith(bytes.fromhex("89504e470d0a1a0a")))
                self.assertEqual(raw, doc.image(n))

    async def test_uploaded_pdf_to_verified_reading_map(self):
        calls = []
        responses = iter([*sequential([evidence(1), evidence(2), evidence(3)]), paths([2, 1, 3])])
        def handle(req):
            calls.append(req)
            return respond(req, next(responses))

        async with document(pdf) as doc, mocked(handle) as client:
            reader = await ready(doc, client, 'mock')
            self.assertFalse(calls)
            view = await read_pages(reader)
            self.assertEqual((len(calls), view['used'], view['pending'], view['paths']), (5, 5, 0, None))
            self.assertEqual(view['groups'][-2]['request_bytes'], len(calls[0].content))
            overview = view['overview']
            self.assertEqual(overview['result']['citations'], [citation(1), citation(3)])
            self.assertEqual(overview['limits']['citations'], [dict(page=3, quote='Results apply only to synthetic groups.')])
            self.assertEqual(overview['visuals'][0]['page'], 2)
            self.assertEqual(overview['visuals'][0]['clarity'], '趨勢')
            self.assertEqual(overview['visuals'][0]['units'], '縱軸為件數')
            content = [json.loads(c.content)['messages'][1]['content'] for c in calls[:3]]
            self.assertEqual([len(c) for c in content], [2, 2, 2])
            for n, (text, image) in enumerate(content, 1):
                self.assertEqual(text['type'], 'text')
                layer = json.loads(text['text'])
                self.assertEqual(layer['page'], n)
                self.assertEqual(''.join(layer['fragments'].values()), TEXT[n-1])
                prefix, encoded = image['image_url']['url'].split(',')
                self.assertEqual(prefix, 'data:image/png;base64')
                raw = base64.b64decode(encoded, validate=True)
                self.assertEqual(raw, doc.image(n))
                self.assertEqual(len(raw), [36517, 39207, 50901][n-1])
                self.assertEqual(view['evidence'][n], evidence(n))
            mapped = await act(reader, 'next')
            self.assertEqual(mapped['used'], 6)
            self.assertEqual(recommendation(mapped['paths']), paths([2, 1, 3]))
            self.assertEqual([json.loads(c.content)['model'] for c in calls], ['mock'] * 6)
            self.assertEqual(json.loads(json.loads(calls[-1].content)['messages'][1]['content'])['overview'], overview)
            self.assertEqual((mapped['estimate']['min_calls'], mapped['estimate']['max_calls']), (9, 9))


class Sample:
    count = 3

    async def pair(self, n):
        return TEXT[(n - 1) % 3], 'aW1hZ2U='


class Chapters(Sample):
    count = 7
    lines = ['Introduction', '1 Methods', 'Table 1: Group count', 'D = 3, E = 7',
             'Results', 'Fixed labels', 'Appendix A\nOnly with fixed controls.']

    async def pair(self, n):
        return self.lines[n - 1] + f'\nUnique text {n}', base64.b64encode(f'image {n}'.encode()).decode()


def chapter_response(req):
    content = json.loads(req.content)['messages'][1]['content']
    if isinstance(content, list):
        notes = [dict(evidence(1), quotes=[next(iter(json.loads(part['text'])['fragments']))])
                 for part in content[::2]]
        return whole(req, notes)
    context = json.loads(content)
    if 'groups' not in context:
        return paths([1])
    refs = {int(n): next((k for k, text in items.items() if 'Only with fixed controls.' in text), next(iter(items)))
            for n, items in context['fragments'].items() if items}
    pages = sorted(map(int, context['fragments']))
    def claim(*numbers):
        return dict(text='核對承接的表頭、數值與限制', pages=list(numbers), citations=[refs[n] for n in numbers])
    start = claim(pages[0])
    result = claim(3, 4) if {3, 4} <= refs.keys() else start
    return dict(pages=pages, overview=dict(question=start, difficulty=start, method=start, result=result,
                                           limits=claim(pages[-1]), visuals=[], critique=dict(critique(), target='result')))


class Hierarchy(unittest.IsolatedAsyncioTestCase):
    async def test_merge_keeps_only_original_visuals_from_nested_fallback_and_regular_child(self):
        class Five(Sample):
            count = 5

        visuals = [dict(page=p, location=f'圖 {p}', units='件', clarity='趨勢', reading='下降') for p in (1, 3, 5)]

        def handle(req):
            result = chapter_response(req)
            pages = result['pages']
            if pages in ([1, 2], [1, 2, 3, 4]):
                return respond(req, {})  # Exhaust a child and then its parent.
            if isinstance(pages[0], dict):
                pages = [pages[0]['page']]
            originals = [v for v in visuals if v['page'] in pages]
            result['overview']['visuals'] = originals
            if len(pages) == 5:
                result['overview']['visuals'] += [dict(v, reading='上升') for v in originals]
            return respond(req, result)

        async with mocked(handle) as api:
            reader = await ready(Five(), api, 'mock')
            for _ in range(2):
                n = (await read_pages(reader))['page_retry']
                await act(reader, 'retry', page=n)
                state = await act(reader, 'retry', page=n)
                self.assertEqual(state['groups'][n]['overview']['fallback'], 'MODEL_FIELDS')
            overview = (await read_pages(reader))['overview']
            self.assertEqual(overview['visuals'], visuals)
            self.assertEqual(overview['omitted'], 3)

    async def test_unmergeable_pairs_stop_locally_and_keep_both_groups(self):
        calls = []
        def handle(req):
            calls.append(req)
            return respond(req, chapter_response(req))
        async with mocked(handle) as api:
            sample = Sample()
            sample.count = 2
            reader = await ready(sample, api, 'mock', limit=3)
            for _ in range(2):
                view = await act(reader, 'next')
            self.assertEqual(view['pending'], -4)
            reader.MAX_BYTES = 1  # No pair can fit; forwarding one group would never reduce the frontier.
            pending = await act(reader, 'budget', limit=2)
            self.assertEqual((pending['pending'], pending['next_action']), (-4, 'next'))
            self.assertFalse(pending['pending_billable'])
            self.assertTrue(pending['needs_allow'])  # Other billable actions still require confirmation.
            stopped = await act(reader, pending['next_action'], page=-4)
            self.assertEqual(stopped['limit'], 2)
            self.assertEqual(stopped['errors'][-4]['code'], 'MERGE_STALLED')
            self.assertFalse(stopped['errors'][-4]['retryable'])
            self.assertIsNone(stopped['pending'])
            self.assertIsNone(stopped['paths'])
            self.assertEqual((stopped['used'], len(calls)), (2, 2))
            self.assertEqual(stopped['evidence'], view['evidence'])
            self.assertEqual(stopped['groups'], view['groups'])
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-4)

    async def test_no_coverage_by_echoing_only_one_child(self):
        def handle(req):
            result = chapter_response(req)
            if result['pages'] == [1, 2, 3]:
                result['overview']['limits'] = result['overview']['question']
            return respond(req, result)
        async with mocked(handle) as api:
            reader = await ready(Sample(), api, 'mock')
            for _ in range(5):
                view = await act(reader, 'next')
            self.assertIsNone(view['pending'])
            self.assertIsNone(view['overview'])
            self.assertEqual(view['errors'][-6]['code'], 'SOURCE_PAGE')
            self.assertEqual(set(view['evidence']), {1, 2, 3})

    async def test_missing_note_survives_each_overview_and_map_separate_from_preflight(self):
        class Missing(Sample):
            count = 8
            async def pair(self, n):
                return ('', 'x') if n == 7 else await super().pair(n)

        contexts = []
        def handle(req):
            content = json.loads(req.content)['messages'][1]['content']
            result = chapter_response(req)
            if isinstance(content, str):
                contexts.append(json.loads(content))
            elif result['pages'][0]['page'] == 2:
                result['pages'][0]['note']['quotes'] = ['@missing']
                result['overview']['visuals'] = []
            return respond(req, result)

        async with mocked(handle) as api:
            with patch.object(Reader, 'MAX_IMAGES', 3):
                reader = await ready(Missing(), api, 'mock')
                for _ in range(14):
                    view = await act(reader, 'next')
            self.assertEqual(recommendation(view['paths']), paths([1]))
            self.assertEqual(set(view['errors']), {2, 7})
            self.assertEqual([c['gaps'] for c in contexts[:-1]], [[2], [], [], [2], [7], [2, 7]])
            self.assertTrue(contexts[0]['fragments']['2'])  # Verified overview remains even without a valid note.
            self.assertEqual(contexts[-1]['overview'], view['overview'])
            self.assertEqual([n['page'] for n in contexts[-1]['notes']], [1, 3, 4, 5, 6, 8])
            for group in view['groups'].values():
                overview = group['overview']
                with self.subTest(pages=group['pages']):
                    notes = [2] if 2 in group['pages'] else []
                    self.assertEqual(overview['gaps'], notes + group['gaps'])
                    self.assertEqual(overview['note_gaps'], notes)
            self.assertEqual([c['groups'][0]['note_gaps'] for c in contexts[:-1]], [[], [], [], [2], [], [2]])

    async def test_partial_pdf_preserves_oversize_and_unavailable_page_gaps(self):
        class Broken(Chapters):
            async def pair(self, n):
                return {2: ('x', ''), 4: ('', 'x'), 5: ('x', 'x' * 30000)}.get(n, await super().pair(n))
        merges = []
        def handle(req):
            content = json.loads(req.content)['messages'][1]['content']
            if isinstance(content, str):
                merges.append(json.loads(content))
            return respond(req, chapter_response(req))
        async with mocked(handle) as api:
            with patch.object(Reader, 'MAX_BYTES', 20000):
                reader = await ready(Broken(), api, 'mock')
                view = reader.state()
                self.assertEqual(view['estimate']['pages'], 4)
                self.assertEqual({p: e['code'] for p, e in view['errors'].items()},
                                 {2: 'PDF_IMAGE', 4: 'PDF_NO_TEXT', 5: 'PDF_CAPACITY'})
                for _ in range(len(view['groups'])):
                    view = await act(reader, 'next')
                self.assertEqual(view['overview']['pages'], [1, 3, 6, 7])
                self.assertEqual(view['overview']['gaps'], [2, 4, 5])
                self.assertEqual([m['gaps'] for m in merges], [[2], [], [2, 4, 5]])
                self.assertEqual(merges[-1]['groups'][0]['gaps'], [2])
                for group in view['groups'].values():
                    if group['level']:
                        pages = group['pages']
                        self.assertEqual(group['overview']['gaps'],
                                         [p for p in [2, 4, 5] if pages[0] < p < pages[-1]])
                self.assertEqual(set(view['evidence']) | set(view['errors']), set(range(1, 8)))
                self.assertEqual(view['pending'], 0)

    async def test_complete_pairs_and_traceable_binary_levels_before_one_shared_map(self):
        sent = []
        def handle(req):
            sent.append(json.loads(req.content)['messages'][1]['content'])
            return respond(req, chapter_response(req))
        doc = Chapters()
        async with mocked(handle) as api:
            reader = await ready(doc, api, 'mock')
            view = reader.state()
            self.assertEqual(sent, [])
            self.assertEqual([g['pages'] for g in view['groups'].values() if not g['level']],
                             [[1], [2], [3], [4], [5], [6], [7]])
            self.assertEqual((view['estimate']['min_calls'], view['estimate']['max_calls']), (15, 46))
            for _ in range(13):
                view = await act(reader, 'next')
                self.assertFalse(view['errors'])
            self.assertEqual(view['pending'], 0)
            self.assertEqual([g['level'] for g in view['groups'].values()], [0]*7 + [1, 1, 1, 2, 2, 3])
            for group, content in zip(view['groups'].values(), sent, strict=True):
                self.assertEqual(group['overview']['pages'], group['pages'])
                if not group['level']:
                    self.assertEqual(len(content), 2 * len(group['pages']))
                    for n, layer, image in zip(group['pages'], content[::2], content[1::2], strict=True):
                        text, encoded = await doc.pair(n)
                        self.assertEqual(''.join(json.loads(layer['text'])['fragments'].values()), text)
                        self.assertEqual(image['image_url']['url'], 'data:image/png;base64,' + encoded)
                else:
                    context = json.loads(content)
                    self.assertEqual([n for child in context['groups'] for n in child['pages']], group['pages'])
                    self.assertEqual([note['conditions'] for note in context['notes']], ['實驗條件'] * len(group['pages']))
            overview = view['overview']
            self.assertEqual([ref['page'] for ref in overview['result']['citations']], [3, 4])
            self.assertIn('Only with fixed controls.', overview['limits']['citations'][0]['quote'])
            mapped = await act(reader, 'next')
            self.assertEqual((mapped['used'], mapped['estimate']['max_calls']), (14, 15))
            self.assertEqual(json.loads(sent[-1])['overview'], overview)


class Preflight(unittest.IsolatedAsyncioTestCase):
    async def test_whole_map_repeated_long_fragment_stops_locally(self):
        class LongWord(Sample):
            count = 1

            async def pair(self, n):
                return 'x' * 90000, 'aW1hZ2U='

        for limit in (2, 1):
            with self.subTest(limit=limit):
                calls = []
                def handle(req):
                    calls.append(req)
                    return respond(req, chapter_response(req))
                async with mocked(handle) as api:
                    reader = await ready(LongWord(), api, 'mock', limit=limit)
                    whole = await act(reader, 'next')
                    self.assertEqual((whole['estimate']['strategy'], whole['pending']), ('whole', 0))
                    self.assertEqual(whole['evidence'][1]['quotes'], ['x' * 90000])
                    if limit == 2:
                        adjusted = await act(reader, 'budget', limit=1)
                        self.assertEqual((adjusted['pending'], adjusted['pending_billable'], adjusted['next_action']),
                                         (0, False, 'next'))
                        await act(reader, 'budget', limit=2)
                    if limit == 1:
                        self.assertFalse(whole['pending_billable'])
                        with self.assertRaises(ValueError):
                            await act(reader, 'next', allow=True)
                    stopped = await act(reader, 'next')
                    self.assertEqual((stopped['used'], stopped['limit'], len(calls)), (1, limit, 1))
                    self.assertEqual(stopped['errors'][0]['code'], 'INPUT_CAPACITY')
                    self.assertIn('輸入加輸出', stopped['errors'][0]['message'])
                    self.assertFalse(stopped['errors'][0]['retryable'])
                    self.assertIsNone(stopped['pending'])
                    self.assertIsNone(stopped['paths'])
                    self.assertEqual(stopped['overview'], whole['overview'])
                    self.assertEqual(stopped['evidence'], whole['evidence'])
                    with self.assertRaises(ValueError):
                        await act(reader, 'retry', page=0)

    async def test_capacity_is_local_and_consent_is_bound_to_the_estimate_and_destination(self):
        calls = []
        async with mocked(calls.append) as api:
            doc = Sample()
            reader = Reader(doc, api, 'mock')
            checked = await act(reader, 'preflight')
            e = checked['estimate']
            self.assertEqual((e['strategy'], e['min_calls'], e['max_calls'], e['hits']), ('split', 7, 38, 0))
            self.assertEqual((e['destination'], e['model']), ('https://unit.invalid', 'mock'))
            self.assertNotIn('test-only', str(e))
            for field, limit, reason in [('MAX_IMAGES', 2, '圖片'), ('MAX_BYTES', 100, '位元組'),
                                         ('CONTEXT', e['tokens'] + e['reserve'] - 1, '輸入'),
                                         ('MAX_OUTPUT', e['reserve'] - 1, '輸出')]:
                with self.subTest(field=field):
                    limited = Reader(doc, api, 'mock')
                    setattr(limited, field, limit)
                    view = await act(limited, 'preflight')
                    self.assertEqual(view['estimate']['strategy'], 'split')
                    self.assertIn(reason, view['estimate']['reason'])
                    if view['groups']:
                        await act(limited, 'consent', limit=100)
                    else:
                        self.assertEqual(set(view['estimate']['errors']), {1, 2, 3})
                        with self.assertRaises(ValueError):
                            await act(limited, 'consent', limit=100)
            api.base_url = 'https://changed.invalid/v1'
            with self.assertRaises(ValueError):
                await act(reader, 'consent', limit=1)
            api.base_url = 'https://unit.invalid/v1'
            await act(reader, 'consent', limit=1)
            api.base_url = 'https://changed.invalid/v1'
            with self.assertRaises(ValueError):
                await act(reader, 'next')
            self.assertEqual((calls, reader.state()['used']), ([], 0))

    async def test_page_repair_cannot_send_changed_preflight_content(self):
        calls = []
        def handle(req):
            calls.append(req)
            data = whole(req, [evidence(len(calls))])
            if len(calls) == 2:
                data['pages'][0]['note']['quotes'] = ['@wrong']
            return respond(req, data)

        async with mocked(handle) as api:
            doc = Sample()
            reader = await ready(doc, api, 'mock', limit=2)
            await act(reader, 'next')
            view = await act(reader, 'next')
            self.assertEqual(view['errors'][2]['code'], 'SOURCE_ID')
            with patch.object(doc, 'pair', return_value=(TEXT[1], 'Y2hhbmdlZA==')):
                view = await act(reader, 'retry', page=2, allow=True)
            self.assertEqual((len(calls), view['used'], view['limit']), (2, 2, 2))
            self.assertEqual(view['errors'][2]['code'], 'PDF_CHANGED')
            self.assertFalse(view['errors'][2]['retryable'])

    async def test_state_and_intent_results_are_independent_snapshots(self):
        async with mocked(lambda req: respond(req, [evidence(1)])) as api:
            reader = Reader(Sample(), api, 'mock')
            await act(reader, 'preflight')
            consent = await act(reader, 'consent', limit=1)
            page = await act(reader, 'next')
            self.assertEqual((consent['used'], consent['evidence'], consent['attempts']), (0, {}, {}))
            page['evidence'][1]['quotes'].clear()
            reader.state()['estimate']['errors'][2] = {'code': 'PDF_LOCAL'}
            current = reader.state()
            self.assertEqual(current['evidence'][1], evidence(1))
            self.assertEqual(current['estimate']['errors'], {})
            self.assertTrue(current['pending_billable'])

    async def test_intents_bind_zero_limit_approval_to_one_page_request_and_revision(self):
        sent = []

        def handle(req):
            sent.append(json.loads(json.loads(req.content)['messages'][1]['content'][0]['text'])['page'])
            return respond(req, [evidence(1)])

        async with mocked(handle) as api:
            reader = Reader(Sample(), api, 'mock')
            start = reader.state()
            self.assertEqual(start['limit'], 100)
            self.assertFalse(start['unlimited'])
            checked = await reader.act('preflight', revision=start['revision'])
            for intent, args in [('next', dict(page=1, allow=True)), ('consent', dict(limit=False))]:
                with self.assertRaises(ValueError):
                    await reader.act(intent, revision=checked['revision'], **args)
            view = await reader.act('consent', revision=checked['revision'], limit=0)
            self.assertTrue(view['needs_allow'])
            approval = dict(page=-2, revision=view['revision'], allow=True)
            await reader.act('prepare', page=-2, revision=view['revision'])
            for invalid in (dict(approval, page=2), dict(approval, allow=False), dict(approval, allow=1)):
                with self.assertRaises(ValueError):
                    await reader.act('batch', **invalid)
            self.assertEqual(sent, [])
            result = await reader.act('batch', **approval)
            self.assertEqual((result['used'], result['limit'], result['pending']), (1, 1, -3))
            with self.assertRaises(ValueError):
                await reader.act('batch', **approval)
            self.assertEqual(sent, [1])
            self.assertEqual(reader.state()['evidence'], {1: evidence(1)})
            other = Reader(Sample(), api, 'mock')
            checked = await other.act('preflight', revision=other.state()['revision'])
            approved = await other.act('consent', revision=checked['revision'], limit=10000)
            self.assertEqual((approved['limit'], approved['used'], sent), (10000, 0, [1]))

    async def test_unreadable_page_needs_no_paid_overage_and_no_automatic_retry(self):
        doc = Sample()
        doc.count = 1
        reader = Reader(doc, None, 'mock')
        with patch.object(doc, 'pair', side_effect=OSError) as pair:
            with self.assertRaises(ValueError):
                await act(reader, 'prepare', page=1)
            await act(reader, 'preflight')
            self.assertEqual(reader.state()['estimate']['max_calls'], 0)
            for intent, args in [('consent', dict(limit=0)), ('prepare', dict(page=-1)),
                                 ('next', dict(allow=True)), ('retry', dict(page=1, allow=True))]:
                with self.assertRaises(ValueError):
                    await act(reader, intent, **args)
            pair.assert_awaited_once_with(1)
        self.assertEqual(reader.state()['estimate']['errors'][1]['code'], 'PDF_LOCAL')
        self.assertIsNone(reader.state()['pending'])
        self.assertEqual((reader.state()['used'], reader.state()['consented']), (0, False))

    async def test_local_batches_resume_without_repeat_and_disallow_early_consent(self):
        class More(Sample):
            count = 4

        doc = More()
        reader = Reader(doc, None, 'mock')
        self.assertEqual(reader.state()['checked'], 0)
        with patch.object(doc, 'pair', wraps=doc.pair) as pairs:
            await act(reader, 'preflight')
            self.assertEqual(reader.state()['checked'], 3)
            self.assertIsNone(reader.state()['estimate'])
            with self.assertRaises(ValueError):
                await act(reader, 'consent', limit=1)
            await act(reader, 'preflight')
            await act(reader, 'preflight')
            self.assertEqual([c.args for c in pairs.await_args_list], [(1,), (2,), (3,), (4,)])
        self.assertEqual(reader.state()['estimate']['pages'], 4)
        await act(reader, 'consent', limit=0)
        self.assertEqual(reader.state()['limit'], 0)
        with self.assertRaises(ValueError):
            await act(reader, 'next')

    async def test_recovered_page_checks_all_capacity_limits_before_charging(self):
        for field, limit, reason in [('MAX_IMAGES', 0, '圖片'), ('MAX_BYTES', 8000, '位元組'),
                                     ('CONTEXT', 4000, '輸入'), ('MAX_OUTPUT', 2559, '輸出')]:
            calls = []
            def handle(req):
                calls.append(req)
                return respond(req, [evidence(1 if len(calls) == 1 else 3)])
            with self.subTest(field=field):
                async with mocked(handle) as api:
                    doc = Sample()
                    pair = doc.pair
                    async def partial(n):
                        if n == 2:
                            raise OSError
                        return await pair(n)
                    with patch.object(doc, 'pair', side_effect=partial):
                        reader = await ready(doc, api, 'mock', limit=2)
                    await act(reader, 'next')
                    await act(reader, 'next')
                    setattr(reader, field, limit)
                    with patch.object(doc, 'pair', return_value=(TEXT[1], 'aW1hZ2U=' * 1200)):
                        view = await act(reader, 'retry', page=2, allow=True)
                    self.assertEqual((len(calls), view['used'], view['limit']), (2, 2, 2))
                    self.assertEqual(view['errors'][2]['code'], 'PDF_CAPACITY')
                    self.assertIn(reason, view['errors'][2]['message'])
                    self.assertFalse(view['errors'][2]['retryable'])
                    self.assertEqual(set(view['evidence']), {1, 3})
    async def test_preflight_reuses_local_pairs_and_does_not_auto_retry_failures(self):
        calls, sizes = [], []

        def handle(req):
            sizes.append(len(req.content))
            calls.append(json.loads(req.content)['messages'][1]['content'])
            if len(calls) <= 2:
                return respond(req, [evidence(1 if len(calls) == 1 else 3)])
            return respond(req, whole(req, [evidence(2)])['pages'][0]['note'])

        async with document(pdf) as doc, mocked(handle) as api:
            reader = Reader(doc, api, 'mock')
            pair = doc.pair

            async def partial(n):
                if n == 2:
                    raise OSError('private')
                return await pair(n)

            with patch.object(doc, 'pair', side_effect=partial):
                await act(reader, 'preflight')
            self.assertEqual(calls, [])
            await act(reader, 'consent', limit=3)
            with patch.object(doc, 'call', side_effect=AssertionError) as rpc:
                for page in (-2, -3):
                    await act(reader, 'prepare', page=page)
                    await act(reader, 'batch', page=page)
                rpc.assert_not_awaited()
            self.assertEqual(reader.state()['errors'][2]['code'], 'PDF_LOCAL')
            self.assertEqual(reader.state()['used'], 2)
            self.assertEqual([json.loads(c[0]['text'])['page'] for c in calls], [1, 3])
            self.assertEqual(base64.b64decode(calls[0][1]['image_url']['url'].split(',')[1]), doc.image(1))
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=2)
            repair = await act(reader, 'prepare', page=2, retry=True)
            self.assertEqual(repair['text_chars'], len(TEXT[1]))
            self.assertEqual(repair['image_base64_chars'], len(base64.b64encode(doc.image(2))))
            for invalid in (None, True, 'stale'):
                with self.assertRaises(ValueError):
                    await act(reader, 'retry', page=2, approval=invalid)
            self.assertEqual((len(calls), reader.state()['used'], reader.state()['attempts'][2]), (2, 2, 1))
            await act(reader, 'retry', page=2, approval=repair['approval'])
            self.assertEqual(reader.state()['used'], 3)
            self.assertEqual(repair['request_bytes'], sizes[-1])
            self.assertEqual(json.loads(calls[-1][0]['text'])['page'], 2)

    async def test_local_estimate_requires_explicit_consent_before_any_send(self):
        class Partial(Sample):
            async def pair(self, n):
                if n == 2:
                    raise OSError('private-path')
                return await super().pair(n)

        calls = []

        def handle(req):
            calls.append(req)
            return respond(req, [evidence(1)])

        async with mocked(handle) as api:
            reader = Reader(Partial(), api, 'mock')
            with self.assertRaises(ValueError):
                await act(reader, 'consent', limit=5)
            await act(reader, 'preflight')
            state = reader.state()
            self.assertFalse(state['consented'])
            estimate = state['estimate']
            self.assertEqual((estimate['pages'], estimate['min_calls'], estimate['max_calls']), (2, 5, 36))
            self.assertEqual(estimate['text_chars'], len(TEXT[0]) + len(TEXT[2]))
            self.assertEqual(estimate['image_base64_chars'], 16)
            self.assertEqual(estimate['errors'][2]['code'], 'PDF_LOCAL')
            self.assertNotIn('private-path', str(state))
            self.assertNotIn(TEXT[0], str(state))
            for invalid in (True, False, -1, 1.5, '2', None, 10001):
                with self.subTest(limit=invalid), self.assertRaises(ValueError):
                    await act(reader, 'consent', limit=invalid)
            for allowed in (False, True):
                with self.assertRaises(ValueError):
                    await act(reader, 'next', allow=allowed)
            self.assertEqual((calls, reader.state()['used'], reader.state()['pending']), ([], 0, -2))
            await act(reader, 'consent', limit=1)
            self.assertTrue(reader.state()['consented'])
            self.assertNotEqual(reader.state()['revision'], state['revision'])
            with self.assertRaises(ValueError):
                await act(reader, 'consent', limit=100)
            await act(reader, 'next')
            self.assertEqual((reader.state()['limit'], reader.state()['used'], len(calls)), (1, 1, 1))


class Batches(unittest.IsolatedAsyncioTestCase):
    async def test_slow_lesson_does_not_hide_ready_siblings_or_reopen_quota(self):
        release, sent = asyncio.Event(), asyncio.Event()
        results = iter([*sequential([evidence(1), evidence(2), evidence(3)]), paths([1, 2, 3, 1]), lesson(1), lesson(2), lesson(3)])
        async def handle(req):
            result = next(results)
            if result == lesson(1):
                await asyncio.wait_for(release.wait(), 10)
            elif result == lesson(3):
                sent.set()
            return respond(req, result)
        async with mocked(handle) as api:
            reader = await ready(Sample(), api, 'mock', limit=9)
            await read_pages(reader)
            mapped = await act(reader, 'next')
            batch = asyncio.create_task(act(reader, 'batch', step=1))
            try:
                await asyncio.wait_for(sent.wait(), 5)
                state = reader.state()
                self.assertEqual(state['lessons'], {2: lesson(2)['lesson'], 3: lesson(3)['lesson']})
                self.assertEqual(state['generating'], [1])
                self.assertEqual((state['used'], state['limit']), (9, 9))
                with self.assertRaises(ValueError):
                    await act(reader, 'batch', step=4, allow=True)
            finally:
                release.set()
                finished = await batch
            self.assertEqual((finished['generating'], finished['pending_lesson']), ([], 4))
            self.assertNotEqual(mapped['revision'], finished['revision'])
            route = await act(reader, 'route', revision=mapped['revision'], level='basic', goal='result', selected=[1, 2])
            self.assertEqual(route['ids'], [2, 1])
            with self.assertRaises(ValueError):
                await act(reader, 'batch', revision=mapped['revision'], step=4, allow=True)
            self.assertEqual(reader.state()['used'], 9)

    async def test_eta_counts_active_batches_not_idle_reloads_or_previous_stage(self):
        sample = Sample()
        sample.count = 9
        responses = iter([*sequential([evidence(n) for n in (1, 2, 3) * 3]), paths([1, 2, 3, 1]), lesson(1), {}, lesson(3), lesson(1)])
        async with mocked(lambda req: respond(req, next(responses))) as api:
            reader = await ready(sample, api, 'mock')
            with patch('paperstep.reader.time') as clock:
                clock.monotonic.side_effect = [2000, 2003, 3000, 3007]
                for _ in range(2):
                    await act(reader, 'prepare', page=-2)
                    self.assertIsNone(reader.state()['eta'])
                clock.monotonic.side_effect = list(range(34))
                await act(reader, 'batch', page=-2)
                self.assertEqual(reader.state()['eta'], 8)
                await read_pages(reader)
                clock.monotonic.side_effect = [2000, 2003, 3000, 3007]
                self.assertIsNone(reader.state()['eta'])
                await act(reader, 'next')
                self.assertIsNone(reader.state()['eta'])
                await act(reader, 'batch', step=1)
                self.assertEqual(reader.state()['eta'], 3)
                self.assertEqual(reader.state()['pending_lesson'], 4)
                await act(reader, 'batch', step=4)
                self.assertIsNone(reader.state()['eta'])
                self.assertEqual(reader.state()['used'], 22)

    async def test_batch_cap_local_failure_and_single_overage(self):
        class Partial(Sample):
            count = 5
            async def pair(self, n):
                if n == 1:
                    raise ValueError('private')
                return await super().pair(n)

        calls = []
        responses = iter([*sequential([evidence(i) for i in (2, 3, 1, 2)]), paths([2, 3, 4]), lesson(2), lesson(3), lesson(1)])
        def handle(req):
            calls.append(json.loads(req.content)['messages'][1]['content'])
            return respond(req, next(responses))

        async with mocked(handle) as api:
            reader = await ready(Partial(), api, 'mock', limit=9)
            with self.assertRaises(ValueError):
                await act(reader, 'batch', page=-2)
            await act(reader, 'prepare', page=-2)
            with self.assertRaises(ValueError):
                await act(reader, 'batch', page=-2, allow=True)
            await act(reader, 'batch', page=-2)
            await read_pages(reader)
            self.assertEqual([json.loads(c[0]['text'])['page'] for c in calls[:4]], [2, 3, 4, 5])
            self.assertEqual((reader.state()['used'], reader.state()['pending']), (7, 0))
            self.assertNotIn('private', str(reader.state()))
            await act(reader, 'next')
            await act(reader, 'batch', step=1)
            for step in (2, 3):
                self.assertEqual(reader.state()['pending_lesson'], step)
                with self.assertRaises(ValueError):
                    await act(reader, 'batch', step=step)
                self.assertEqual(reader.state()['used'], reader.state()['limit'])
                await act(reader, 'batch', step=step, allow=True)
                self.assertEqual((reader.state()['used'], reader.state()['limit']), (step + 8, step + 8))
            self.assertEqual(len(calls), 11)

    async def test_immediate_http_error_stops_before_mapping(self):
        from paperstep.issues import Issue

        # Fail at the model boundary before yielding; a network failure may arrive after all three sends.
        api = Mock()
        api.chat.completions.create = AsyncMock(side_effect=Issue('HTTP_401', '拒絕', '檢查設定', retryable=False))
        reader = await ready(Sample(), api, 'mock')
        await act(reader, 'prepare', page=-2)
        result = await act(reader, 'batch', page=-2)
        self.assertTrue(result['stopped'])
        self.assertEqual((result['used'], result['pending'], api.chat.completions.create.await_count), (1, -3, 1))
        self.assertEqual(result['errors'][-2]['code'], 'HTTP_401')

    async def test_pages_and_parallel_lessons_preserve_sources_and_stage_boundaries(self):
        calls, active = [], set()
        peak = 0
        gate = asyncio.Event()

        async def handle(req):
            nonlocal peak
            content = json.loads(req.content)['messages'][1]['content']
            if isinstance(content, list) and 'sources' not in json.loads(content[0]['text']):
                calls.append([json.loads(item['text'])['page'] for item in content[::2]])
                return respond(req, [evidence(calls[-1][0])])
            elif isinstance(content, str) and 'groups' in json.loads(content):
                calls.append('merge')
                return respond(req, merged)
            elif isinstance(content, str) and 'notes' in json.loads(content):
                calls.append([note['page'] for note in json.loads(content)['notes']])
                return reply(json.dumps(paths([3, 2, 1])))
            else:
                n = json.loads(content[0]['text'])['sources'][0]['page']
                data = {} if n == 2 else lesson(n)
            calls.append(n)
            active.add(n)
            peak = max(peak, len(active))
            if len(active) == 3:
                gate.set()
            await asyncio.wait_for(gate.wait(), 2)
            active.remove(n)
            return reply(json.dumps(data))

        async with mocked(handle) as api:
            reader = await ready(Sample(), api, 'mock')
            await act(reader, 'prepare', page=-2)
            self.assertEqual((reader.state()['used'], reader.state()['pending'], calls), (0, -2, []))
            await act(reader, 'batch', page=-2)
            await read_pages(reader)
            self.assertEqual(reader.state()['evidence'], {n: evidence(n) for n in (1, 2, 3)})
            self.assertEqual(peak, 0)
            await act(reader, 'next')
            gate.clear()
            await act(reader, 'batch', step=1)
            self.assertEqual(peak, 3)
            self.assertEqual(calls, [[1], [2], [3], 'merge', 'merge', [1, 2, 3], 3, 2, 1])
            self.assertEqual(reader.state()['lessons'], {1: lesson(3)['lesson'], 3: lesson(1)['lesson']})
            self.assertEqual(reader.state()['lesson_errors'][2]['code'], 'MODEL_FIELDS')
            self.assertIsNone(reader.state()['pending_lesson'])
            with self.assertRaises(ValueError):
                await act(reader, 'batch', step=1)
            self.assertEqual(reader.state()['used'], 9)


class Limits(unittest.IsolatedAsyncioTestCase):
    async def test_unlimited_is_explicit_reversible_and_still_caps_each_page(self):
        handle = Mock(side_effect=lambda req: reply('{'))
        async with mocked(handle) as api:
            reader = Reader(Sample(), api, 'mock')
            await act(reader, 'preflight')
            for intent, args in [('budget', dict(unlimited=True, confirm=True)),
                                 ('consent', dict(limit=1, unlimited=True)),
                                 ('consent', dict(limit=1, unlimited=1, confirm=True))]:
                with self.assertRaises(ValueError):
                    await act(reader, intent, **args)
            view = await act(reader, 'consent', limit=1, unlimited=True, confirm=True)
            self.assertTrue(view['unlimited'])
            await act(reader, 'next')
            view = await act(reader, 'retry', page=-2)
            self.assertFalse(view['needs_allow'])
            limited = await act(reader, 'budget', unlimited=False)
            self.assertEqual((limited['used'], limited['limit'], limited['needs_allow']), (2, 1, True))
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-2)
            with self.assertRaises(ValueError):
                await reader.act('budget', revision=view['budget_revision'], unlimited=True, confirm=True)
            with self.assertRaises(ValueError):
                await act(reader, 'budget', unlimited=True, confirm=1)
            await act(reader, 'budget', unlimited=True, confirm=True)
            view = await act(reader, 'retry', page=-2)
            self.assertTrue(view['page_blocked'])
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-2)
            self.assertEqual(handle.call_count, 3)

    async def test_live_budget_changes_while_preparing_lessons_do_not_spend_attempts(self):
        started, release = asyncio.Event(), asyncio.Event()
        results = iter([*sequential([evidence(1), evidence(2), evidence(3)]), paths([1, 2, 3]), lesson(1)])
        async with mocked(lambda req: respond(req, next(results))) as api:
            reader = await ready(Sample(), api, 'mock')
            await read_pages(reader)
            await act(reader, 'next')
            async def delayed_images(*args):
                started.set()
                await release.wait()
            with patch.object(reader, '_images', side_effect=delayed_images):
                batch = asyncio.create_task(act(reader, 'batch', step=1))
                await asyncio.wait_for(started.wait(), 5)
                try:
                    for value in (True, -1, None, 1.5, '10', 10001):
                        with self.assertRaises(ValueError):
                            await act(reader, 'budget', limit=value)
                    await act(reader, 'budget', limit=5)
                finally:
                    release.set()
                    view = await batch
            self.assertEqual((view['used'], view['limit'], view['lesson_attempts'], view['lesson_errors']), (6, 5, {}, {}))
            self.assertTrue(view['needs_allow'])
            await act(reader, 'budget', limit=7)
            view = await act(reader, 'batch', step=1)
            self.assertEqual((view['used'], view['lesson_attempts']), (7, {1: 1}))

    async def test_json_diagnostics_and_automatic_page_retry_budget(self):
        replies = iter(['{"private-data":', '{} private-data', '{"private-data":"\\q"}'])
        async with mocked(lambda req: reply(next(replies))) as api:
            reader = await ready(Sample(), api, 'mock')
            for count, reason in enumerate(('內容未結束', '結尾有多餘內容', '跳脫字元無效'), 1):
                await act(reader, 'next' if count == 1 else 'retry', page=-2)
                state = reader.state()
                problem = state['errors'][-2]
                self.assertEqual((problem['code'], state['used'], problem['retryable']), ('MODEL_JSON', count, count < 3))
                self.assertEqual(state['page_retry'], -2 if count < 3 else None)
                self.assertEqual(state['page_blocked'], count == 3)
                self.assertIn(reason, problem['message'])
                self.assertRegex(problem['message'], r'第 1 行第 \d+ 欄')
                self.assertNotIn('private-data', str(state))
    async def test_safe_diagnostics_and_exact_fenced_evidence(self):
        valid = evidence(1)
        valid['mechanism'] = '較長的機制。' * 100
        for reason in ('JSON', '截斷', '欄位 difficulty', '額外欄位', '引文', None):
            def handle(req):
                data = whole(req, [valid])
                if reason == 'JSON':
                    return reply('{private-data')
                if reason == '截斷':
                    return reply('private-data', 'length')
                if reason == '欄位 difficulty':
                    data['pages'][0]['note']['difficulty'] = 'private-data'
                if reason == '額外欄位':
                    data['private-data'] = True
                if reason == '引文':
                    data['pages'][0]['note']['quotes'] = ['private-data']
                return reply('```JSON' + chr(10) + json.dumps(data) + chr(10) + '```')
            with self.subTest(reason=reason):
                async with mocked(handle) as api:
                    doc = Sample()
                    doc.count = 1
                    reader = await ready(doc, api, 'mock')
                    view = await act(reader, 'next')
                    self.assertEqual(view['used'], 1)
                    self.assertNotIn('private-data', str(view))
                    if reason:
                        self.assertIn(reason, next(iter(view['errors'].values()))['message'])
                        self.assertFalse(view['evidence'])
                        self.assertIsNone(view['pending'])
                    else:
                        self.assertEqual(view['evidence'][1], valid)

    async def test_pdf_diagnostics_do_not_leak_or_send(self):
        page = {'pages': [{'page': 1, 'text': 'private-text'}]}, []
        cases = [([OSError('private-path')], '抽文失敗'),
                 ([(dict(pages=[dict(page=1, text='  ')]), [])], '無可用文字'),
                 ([(dict(pages=[dict(page=2, text='private-text')]), [])], '文字頁序不符'),
                 ([page, TimeoutError('private-path')], '整頁渲染逾時'),
                 ([page, ValueError('private-path')], '整頁渲染失敗'),
                 ([page, ({'pages_rendered': [2]}, [])], '圖片頁序不符'),
                 ([page, ({'pages_rendered': [1]}, [{'type': 'image', 'mimeType': 'image/jpeg', 'data': 'cHJpdmF0ZQ=='}])], '整頁圖片無效')]
        for responses, reason in cases:
            doc = Paper(Path('unused'))
            doc.count = 1
            with (self.subTest(reason=reason), patch.object(doc, 'start'),
                  patch.object(doc, 'call', side_effect=responses)):
                reader = Reader(doc, None, 'mock')
                await act(reader, 'preflight')
                with self.assertRaises(ValueError):
                    await act(reader, 'consent', limit=10)
                self.assertEqual(reader.state()['estimate']['errors'][1]['message'], reason + '，未送出')
                self.assertEqual(reader.state()['estimate']['errors'][1]['stage'], 'PDF')
                self.assertTrue(reader.state()['estimate']['errors'][1]['code'].startswith('PDF_'))
                self.assertEqual(reader.state()['used'], 0)
                self.assertNotIn('private', str(reader.state()))

    async def test_quota_includes_map_even_when_all_pages_succeed(self):
        calls = []

        def handle(req):
            calls.append(req)
            if len(calls) <= 5:
                return respond(req, [evidence(len(calls))] if len(calls) <= 3 else merged)
            return respond(req, wire(1) if len(calls) <= 50 else paths([2, 1]))

        async with mocked(handle) as client:
            sample = Sample()
            reader = await ready(sample, client, 'mock')
            with self.assertRaises(ValueError):
                await act(reader, 'next', allow=True)
            await read_pages(reader)
            for _ in range(45):
                await act(reader, 'ask', page=1, question='方法？')
            self.assertEqual(reader.state()['pending'], 0)
            with self.assertRaises(ValueError):
                await act(reader, 'next')
            self.assertEqual(len(calls), 50)
            await act(reader, 'next', allow=True)
            self.assertEqual(len(calls), 51)
            self.assertEqual(reader.state()['used'], 51)
            self.assertEqual(recommendation(reader.state()['paths']), paths([2, 1]))

    async def test_approval_not_transferred_after_local_failure_or_redirect(self):
        calls = []

        def redirect(req):
            calls.append(req)
            return httpx.Response(307, headers={'Location': 'https://other.invalid/'})

        async with mocked(redirect) as client:
            sample = Sample()
            reader = await ready(sample, client, 'mock', limit=0)
            with unittest.mock.patch.object(sample, 'pair', side_effect=ValueError):
                await act(reader, 'next', allow=True)
            self.assertEqual(reader.state()['limit'], 0)
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-2)
            await act(reader, 'retry', page=-2, allow=True)
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-2)
            self.assertEqual(len(calls), 1)
            self.assertEqual(reader.state()['used'], 1)
            self.assertEqual(reader.state()['errors'][-2]['code'], 'HTTP_307')
            self.assertFalse(reader.state()['errors'][-2]['retryable'])

    async def test_transient_retry_is_bounded_redacted_and_requires_fresh_quota(self):
        requests = []

        def handle(req):
            requests.append(req)
            return httpx.Response(429, json={'error': {'message': 'private-data'}})

        async with mocked(handle) as client:
            reader = await ready(Sample(), client, 'mock', limit=1)
            await act(reader, 'next')
            for count in (1, 2, 3):
                problem = reader.state()['errors'][-2]
                self.assertEqual((problem['stage'], problem['page'], problem['code']), ('逐頁分析', None, 'HTTP_429'))
                self.assertTrue(problem['transient'] and problem['action'])
                self.assertEqual(problem['retryable'], count < 3)
                self.assertNotIn('private-data', str(reader.state()))
                self.assertEqual(len(requests), count)
                self.assertEqual(reader.state()['used'], count)
                with self.assertRaises(ValueError):
                    await act(reader, 'retry', page=-2)
                if count < 3:
                    await act(reader, 'retry', page=-2, allow=True)
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-2, allow=True)
            self.assertEqual(len(requests), 3)

    async def test_map_and_lesson_reject_fourth_attempt_even_with_quota(self):
        for stage in ('map', 'lesson'):
            valid = [[evidence(1)]] if stage == 'map' else [[evidence(1)], paths([1])]
            replies = iter(valid)
            handle = Mock(side_effect=lambda req: respond(req, next(replies, {})))
            doc = Sample()
            doc.count = 1
            async with mocked(handle) as client:
                reader = await ready(doc, client, 'mock')
                for _ in valid:
                    await act(reader, 'next')
                for attempt in (1, 2, 3):
                    if stage == 'map':
                        view = await act(reader, 'next' if attempt == 1 else 'retry', page=0)
                        error = view['errors'][0]
                    else:
                        view = await act(reader, 'lesson', step=1, attempt=attempt - 1)
                        error = view['lesson_errors'][1]
                    self.assertEqual(error['retryable'], attempt < 3, stage)
                    self.assertEqual(view['used'], len(valid) + attempt, stage)
                    self.assertEqual(handle.call_count, view['used'], stage)
                with self.assertRaises(ValueError, msg=stage):
                    if stage == 'map':
                        await act(reader, 'retry', page=0)
                    else:
                        await act(reader, 'lesson', step=1, attempt=3)
                self.assertEqual(reader.state()['used'], len(valid) + 3, stage)
                self.assertEqual(handle.call_count, len(valid) + 3, stage)

    async def test_partial_failures_and_individual_retries(self):
        class Partial(Sample):
            async def pair(self, n):
                if n == 1:
                    raise ValueError('sensitive')
                return await super().pair(n)

        replies = iter([httpx.ReadTimeout('sensitive'), *sequential([evidence(1), evidence(3)]), paths([3]), evidence(2), merged, paths([3, 2])])

        def handle(req):
            answer = next(replies)
            if isinstance(answer, Exception):
                raise answer
            if answer == evidence(2):
                return respond(req, whole(req, [answer])['pages'][0]['note'])
            return respond(req, answer)

        async with mocked(handle) as client:
            reader = await ready(Partial(), client, 'mock')
            failed = await act(reader, 'next')
            self.assertIn('逾時', failed['errors'][-2]['message'])
            self.assertTrue(failed['errors'][-2]['transient'])
            self.assertEqual(failed['pending'], -3)
            await act(reader, 'retry', page=-2)
            await read_pages(reader)
            await act(reader, 'next')
            state = reader.state()
            self.assertEqual(state['used'], 5)
            self.assertEqual(state['evidence'], {3: evidence(3)})
            self.assertEqual(state['errors'][2]['code'], 'SOURCE_ID')
            self.assertNotIn('sensitive', str(state))
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=3)
            for _ in range(2):
                await act(reader, 'retry', page=1)
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=1)
            await act(reader, 'retry', page=2)
            await read_pages(reader)
            await act(reader, 'next')
            # The timed-out analysis and its retry leave only one note repair for page 2.
            self.assertEqual(reader.state()['attempts'], {-2: 2, -3: 1, -4: 1, 1: 3, 2: 3, 3: 1, 0: 1})
            self.assertEqual(recommendation(reader.state()['paths']), paths([3, 2]))
            self.assertEqual(reader.state()['used'], 8)

    async def test_concepts_can_span_pages_or_share_one_page(self):
        plan = paths([1, 2, 2])
        plan['steps'][0]['pages'] = [1, 2]
        plan['steps'][1]['requires'] = [1, 1]
        plan['steps'][2]['requires'] = [2, 1, 2]
        plan['advanced_method']['ids'] = [1, 2, 3]
        plan['basic_result']['ids'] = [1, 2, 3]
        requests = []
        results = iter([*sequential([evidence(1), evidence(2), evidence(1)]), plan])

        def handle(req):
            requests.append(json.loads(req.content)['messages'][1]['content'])
            return respond(req, next(results))

        async with mocked(handle) as api:
            reader = await ready(Sample(), api, 'mock')
            for _ in range(6):
                await act(reader, 'next')
            plan['steps'][1]['requires'] = [1]
            plan['steps'][2]['requires'] = [2, 1]
            mapped = reader.state()['paths']
            self.assertEqual(recommendation(mapped)['steps'], plan['steps'])
            for name in ('basic_method', 'basic_result', 'advanced_method', 'advanced_result'):
                self.assertEqual(mapped[name]['ids'], plan[name]['ids'])
                self.assertIn('重排', mapped[name]['reason'])
            self.assertEqual(json.loads(requests[-1])['notes'], [dict(page=i, **evidence(i)) for i in (1, 2)])
            self.assertEqual(len(requests), 6)
            self.assertEqual(reader.state()['lessons'], {})

    async def test_overview_must_point_to_distinct_supplied_pages_and_both_ends(self):
        for bad in ('duplicate', 'wrong', 'missing', 'stale', 'rewritten', 'joined', 'number', 'none'):
            replies = iter(sequential([evidence(1), evidence(2), evidence(3)]))
            def handle(req):
                result = next(replies)
                if isinstance(result, list):
                    return respond(req, result)
                data = result(req)
                if len(data['pages']) != 3:
                    return respond(req, data)
                claim = data['overview']['result']
                claim['text'] = '不可顯示的比較'
                if bad == 'duplicate':
                    claim['pages'].append(1)
                elif bad == 'wrong':
                    claim['pages'] = [1, 2]
                elif bad == 'missing':
                    claim['citations'].pop()
                elif bad == 'none':
                    claim['citations'] = []
                else:
                    claim['citations'].append(dict(stale='@other:1:2', rewritten='Zircon used 27',
                                                   joined='Synthetic methods 27', number='7 synthetic records.')[bad])
                visuals = data['overview']['visuals']
                visuals.append(dict(visuals[0], page=41, reading='偽圖'))
                visuals.append(dict(visuals[0], reading='估計多出 28.5%'))
                visuals.append(dict(visuals[0], clarity='無法判讀', reading='估計多出 33 件'))
                return respond(req, data)
            async with mocked(handle) as api:
                reader = await ready(Sample(), api, 'mock')
                view = await read_pages(reader)
                self.assertNotIn('不可顯示', str(view), bad)
                self.assertNotIn('偽圖', str(view))
                self.assertNotIn('估計多出', str(view))
                self.assertEqual(view['overview']['omitted'], 4)
                self.assertIsNone(view['overview']['critique'])
                self.assertTrue(view['overview']['missing_core'])
                self.assertEqual(view['overview']['limits']['citations'], [dict(page=3, quote='Results apply only to synthetic groups.')])
                self.assertIsNone(view['pending'])
                self.assertEqual(view['used'], 5)

    async def test_map_keeps_isolated_concepts_and_merges_every_source_before_generation(self):
        plan = paths([1, 2, 3, 1, 2, 3])
        plan['steps'][0].update(focus='method', requires=[3, 99])
        plan['steps'][1].update(focus='result', requires=[3])
        plan['steps'][3]['requires'] = [5]
        plan['steps'][4]['requires'] = [4]
        plan['steps'][5]['question'] = plan['steps'][0]['question']
        plan['steps'][5]['focus'] = 'method'
        for key in ('basic_method', 'basic_result', 'advanced_method', 'advanced_result'):
            plan[key]['ids'] = [2, 6, 1]
        results = iter([*sequential([evidence(1), evidence(2), evidence(3)]), plan, lesson(1, 3), lesson(2), lesson(3), lesson(1), lesson(2)])
        async with mocked(lambda req: respond(req, next(results))) as client:
            reader = await ready(Sample(), client, 'mock')
            await read_pages(reader)
            state = await act(reader, 'next')
            self.assertFalse(state['errors'])
            self.assertEqual(state['used'], 6)
            self.assertEqual(state['evidence'], {i: evidence(i) for i in (1, 2, 3)})
            self.assertEqual(state['overview']['limits']['citations'], [dict(page=3, quote='Results apply only to synthetic groups.')])
            routes = state['paths']
            self.assertEqual(len({s['id'] for s in routes['steps']}), 5)
            self.assertEqual(routes['steps'][0]['pages'], [1, 3])
            self.assertEqual(routes['steps'][0]['requires'], [3])
            self.assertIn('循環', str(routes['warnings']))
            self.assertIn('99', str(routes['warnings']))
            for level in ('basic', 'advanced'):
                for goal, ids in [('method', [3, 1, 2]), ('result', [3, 2, 1])]:
                    route = routes[f'{level}_{goal}']
                    self.assertEqual(route['ids'], ids)
                    self.assertEqual(route['optional'], [4, 5])
            self.assertEqual(state['estimate']['max_calls'], 11)
            manual = await act(reader, 'route', selected=[1, 2], current=4, level='basic', goal='method')
            self.assertEqual(manual['prerequisites'], [3])
            self.assertEqual(manual['current'], 1)
            self.assertIn('手選', manual['notice'])
            self.assertEqual(state, reader.state())
            batch = await act(reader, 'batch', step=1)
            self.assertEqual(batch['lessons'][1], lesson(1, 3)['lesson'])
            self.assertEqual(batch['pending_lesson'], 4)
            done = await act(reader, 'batch', step=4)
            self.assertEqual(done['used'], 11)
            self.assertEqual(done['lessons'][5], lesson(2)['lesson'])
            self.assertIsNone(done['pending_lesson'])

    async def test_unused_step_cannot_hide_bad_pages_or_missing_prerequisites(self):
        for field in ('pages', 'requires'):
            plan = paths([1])
            plan['steps'].append(dict(plan['steps'][0], pages=[2] if field == 'pages' else [1]))
            if field == 'requires':
                plan['steps'][0]['requires'] = [2]
            results = iter([[evidence(1)], plan])
            async with mocked(lambda req: respond(req, next(results))) as client:
                sample = Sample()
                sample.count = 1
                reader = await ready(sample, client, 'mock')
                await act(reader, 'next')
                state = await act(reader, 'next')
                if field == 'requires':
                    self.assertIn('循環', str(state['paths']['warnings']))
                    self.assertEqual(state['paths']['steps'][0]['requires'], [])
                else:
                    self.assertIsNone(state['paths'])
                    self.assertEqual(state['errors'][0]['code'], 'SOURCE_PAGE')
                self.assertEqual(state['used'], 2)

    async def test_map_rejects_blank_reason_but_deduplicates_repeated_step(self):
        for route in [dict(ids=[1], reason='   '), dict(ids=[1, 1], reason='先看圖')]:
            results = iter([[evidence(1)], dict(paths([1]), advanced_result=route)])
            async with mocked(lambda req: respond(req, next(results))) as client:
                sample = Sample()
                sample.count = 1
                reader = await ready(sample, client, 'mock')
                await act(reader, 'next')
                state = await act(reader, 'next')
                if len(route['ids']) == 1:
                    self.assertIsNone(state['paths'])
                    self.assertIn(0, state['errors'])
                else:
                    self.assertEqual(state['paths']['advanced_result']['ids'], [1])
                    self.assertEqual(state['estimate']['max_calls'], 3)

    async def test_invalid_evidence_and_map_do_not_pass(self):
        results = iter([*sequential([evidence(2), evidence(2), dict(evidence(3), difficulty='3')]), paths([1])])
        async with mocked(lambda req: respond(req, next(results))) as client:
            reader = await ready(Sample(), client, 'mock')
            for _ in range(6):
                await act(reader, 'next')
            self.assertEqual(reader.state()['evidence'], {2: evidence(2)})
            self.assertEqual(set(reader.state()['errors']), {0, 1, 3})
            self.assertIsNone(reader.state()['paths'])


class Lessons(unittest.IsolatedAsyncioTestCase):
    async def test_checked_images_follow_step_order_and_replacement_stops_before_billing(self):
        class Distinct(Sample):
            changed = False
            async def pair(self, n):
                return TEXT[n - 1], base64.b64encode(bytes([n, self.changed])).decode()
        doc = Distinct()
        plan = paths([3, 1])
        plan['steps'][0]['pages'] = [3, 1]
        guided = lesson(3, 1)
        guided['lesson']['critique']['verdict'] = '未發現明確漏洞'
        guided['lesson']['visuals'] = [dict(page=3, location='表 1，第 D 列', units='Count 件', clarity='確值', reading='3 件')]
        calls = []
        replies = iter([*sequential([evidence(n) for n in (1, 2, 3)]), plan, guided])
        def handle(req):
            calls.append(json.loads(req.content)['messages'][1]['content'])
            return respond(req, next(replies))
        async with mocked(handle) as api:
            reader = await ready(doc, api, 'mock')
            await read_pages(reader)
            await act(reader, 'next')
            view = await act(reader, 'lesson', step=1)
            self.assertEqual(view['overview']['critique']['verdict'], '證據不足')
            self.assertEqual(view['lessons'][1], guided['lesson'])
            self.assertEqual(calls[6][1:], [calls[2][1], calls[0][1]])
            context = json.loads(calls[6][0]['text'])
            self.assertEqual([s['fragments'] for s in context['sources']],
                             [json.loads(calls[i][0]['text'])['fragments'] for i in (2, 0)])
            doc.changed = True
            view = await act(reader, 'batch', step=2)
            self.assertEqual(view['lesson_errors'][2]['code'], 'PDF_CHANGED')
            self.assertEqual((view['used'], len(calls)), (7, 7))
            self.assertEqual(view['lessons'], {1: guided['lesson']})

    async def test_local_lesson_capacity_stops_without_overage_or_partial_edition(self):
        for key, limit, reason in [('MAX_IMAGES', 1, '圖片'), ('MAX_BYTES', 1, '位元組'),
                                   ('CONTEXT', 1, '輸入加輸出'), ('MAX_OUTPUT', 6143, '輸出預留')]:
            with self.subTest(key=key):
                plan = paths([1, 2])
                plan['steps'][1]['pages'] = [2, 3]
                replies = iter([*sequential([evidence(n) for n in (1, 2, 3)]), plan, lesson(1)])
                calls = []
                def handle(req):
                    calls.append(req)
                    return respond(req, next(replies))
                async with mocked(handle) as api:
                    reader = await ready(Sample(), api, 'mock', limit=7)
                    await read_pages(reader)
                    await act(reader, 'next')
                    await act(reader, 'lesson', step=1)
                    with patch.object(reader, key, limit):
                        self.assertFalse(reader.state()['pending_billable'])
                        with self.assertRaises(ValueError):
                            await act(reader, 'batch', step=2, allow=True)
                        view = await act(reader, 'batch', step=2)
                    error = view['lesson_errors'][2]
                    self.assertEqual((error['code'], error['step'], error['retryable']), ('INPUT_CAPACITY', 2, False))
                    self.assertIn(reason, error['message'])
                    self.assertIsNone(view['pending_lesson'])
                    self.assertEqual(view['lessons'], {1: lesson(1)['lesson']})
                    self.assertEqual((view['used'], view['limit'], len(calls)), (7, 7, 7))

    async def test_no_fallback_after_truncation_bad_visual_incomplete_or_unsupported_lesson(self):
        base = lesson(1, 2)['lesson']
        for changes, code in [(None, 'MODEL_LENGTH'), (dict(judgment=''), 'MODEL_FIELDS'),
                              (dict(analysis=base['result']), 'MODEL_FIELDS'), (dict(critique={}), 'MODEL_FIELDS'),
                              (dict(citations=['@unknown']), 'SOURCE_ID'), (dict(citations=[citation(1)]), 'SOURCE_PAGE'),
                              (dict(visuals=[dict(page=2, location='B', units='件', clarity='趨勢', reading='約 6')]), 'SOURCE_PAGE')]:
            with self.subTest(changes=changes):
                plan = paths([1, 1])
                plan['steps'][1]['pages'] = [1, 2]
                calls = []
                replies = iter([*sequential([evidence(n) for n in (1, 2, 3)]), plan, lesson(1)])
                def handle(req):
                    calls.append(req)
                    if len(calls) < 8:
                        return respond(req, next(replies))
                    if changes is None:
                        return reply(json.dumps(dict(lesson=base)), finish='length')
                    return respond(req, dict(lesson=dict(base, **changes)))
                async with mocked(handle) as api:
                    reader = await ready(Sample(), api, 'mock')
                    await read_pages(reader)
                    await act(reader, 'next')
                    await act(reader, 'lesson', step=1)
                    view = await act(reader, 'batch', step=2)
                    self.assertEqual(view['lesson_errors'][2]['code'], code)
                    self.assertEqual(view['lessons'], {1: lesson(1)['lesson']})
                    self.assertIsNone(view['pending_lesson'])
                    self.assertEqual((view['used'], len(calls)), (8, 8))

    async def test_distinct_scientific_openings_are_preserved(self):
        for first, design in [('1.5%', '15%'), ('1:2', '12'), ('n!', 'n'), ('mW', 'MW'),
                              ('1,234', '1234'), ('1 2', '12'), ('a b', 'ab'), ('1', '12'),
                              ('5 Mmol', '5 mmol'), ('n！', 'n'), ('5！', '5')]:
            with self.subTest(first=first, design=design):
                await self.check_opening(dict(intuition=first, prerequisite='2', design=design), design)

    async def test_duplicate_openings_use_checked_limits_or_disclose_sharing(self):
        combined = dict(intuition='看 Count。', prerequisite='比較組別。', design='看 count！\n比較組別')
        labeled = dict(intuition='先看判讀限制：沒有對照', design='先看判讀限制：沒有對照',
                       limits='沒有對照')
        cases = [(combined, '先看判讀限制：未交代分母。'),
                 (dict(combined, limits='看 Count。'), '共用開場：看 count！\n比較組別'),
                 (labeled, '共用開場：先看判讀限制：沒有對照'),
                 (dict(labeled, prerequisite='先看條件改變：改變分組。'), '共用開場：先看判讀限制：沒有對照')]
        for fields, opening in cases:
            with self.subTest(fields=fields):
                await self.check_opening(fields, opening)

    async def check_opening(self, fields, opening):
        body = dict(lesson(1)['lesson'], **fields)
        replies = iter([[evidence(1)], paths([1]), dict(lesson=body)])
        async with mocked(lambda req: respond(req, next(replies))) as api:
            sample = Sample()
            sample.count = 1
            reader = await ready(sample, api, 'mock')
            await act(reader, 'next')
            await act(reader, 'next')
            await act(reader, 'lesson', step=1)
            await act(reader, 'lesson', step=1)
            self.assertEqual(reader.state()['lessons'][1], dict(body, design=opening))
            self.assertEqual(reader.state()['used'], 3)

    async def test_four_routes_share_one_pass_with_quota_failure_and_missing_evidence(self):
        plan = paths([1, 2, 3, 1, 2])
        plan['basic_method']['ids'] = [1, 2]
        plan['basic_result']['ids'] = [1, 3]
        plan['advanced_method']['ids'] = [3, 4]
        plan['advanced_result']['ids'] = [1, 5]
        replies = iter([*sequential([evidence(1), evidence(2), evidence(3)]), plan,
                        lesson(1), {}, dict(lesson=None), lesson(1), lesson(2), lesson(2)])
        calls = []

        def handle(req):
            calls.append(json.loads(req.content)['messages'][1]['content'])
            return respond(req, next(replies))

        async with mocked(handle) as api:
            reader = await ready(Sample(), api, 'mock', limit=7)
            for _ in range(6):
                await act(reader, 'next')
            for i in range(1, 6):
                self.assertEqual(reader.state()['pending_lesson'], i)
                if i > 1:
                    with self.assertRaises(ValueError):
                        await act(reader, 'lesson', step=i)
                    self.assertEqual(len(calls), i + 5)
                await act(reader, 'lesson', step=i, allow=i > 1)
            view = reader.state()
            self.assertIsNone(view['pending_lesson'])
            self.assertEqual(view['lesson_attempts'], {1: 1, 2: 1, 3: 1, 4: 1, 5: 1})
            self.assertEqual(view['lesson_errors'][2]['code'], 'MODEL_FIELDS')
            self.assertEqual(view['lessons'], {1: lesson(1)['lesson'], 3: None, 4: lesson(1)['lesson'], 5: lesson(2)['lesson']})
            self.assertEqual([json.loads(c[0]['text'])['question'] for c in calls[6:]], [step['question'] for step in plan['steps']])
            with self.assertRaises(ValueError):
                await act(reader, 'lesson', step=2, attempt=1)
            self.assertEqual((reader.state()['used'], len(calls)), (11, 11))
            await act(reader, 'lesson', step=2, attempt=1, allow=True)
            self.assertIsNone(reader.state()['pending_lesson'])
            self.assertFalse(reader.state()['lesson_errors'])
            self.assertEqual((reader.state()['used'], len(calls)), (12, 12))

    async def test_page_ten_and_step_two_keep_verified_quotes_without_resending(self):
        sample = Sample()
        sample.count = 10
        broken = 'private-data'
        mixed = dict(evidence(1), quotes=[*evidence(1)['quotes'], broken])
        guided = lesson(1)['lesson']
        guided['citations'] = [dict(page=10, quote=citation(1)['quote']), dict(page=10, quote=broken)]
        results = iter([*sequential([*(evidence(i % 3 + 1) for i in range(9)), mixed]), paths([1, 10]), dict(lesson=guided)])
        calls = []

        def handle(req):
            calls.append(req)
            return respond(req, next(results))

        async with mocked(handle) as api:
            reader = await ready(sample, api, 'mock')
            await read_pages(reader)
            self.assertNotIn(10, reader.state()['errors'])
            self.assertEqual(reader.state()['evidence'][10]['omitted'], 1)
            self.assertEqual(reader.state()['evidence'][10]['quotes'], evidence(1)['quotes'])
            self.assertNotIn('控制處理條件', reader.state()['evidence'][10]['mechanism'])
            await act(reader, 'next')
            for _ in range(2):
                await act(reader, 'lesson', step=2)
            self.assertEqual(reader.state()['lessons'][2], dict(citations=guided['citations'][:1], omitted=1))
            self.assertNotIn(broken, str(reader.state()))
            self.assertEqual((reader.state()['used'], len(calls)), (21, 21))

    async def test_fragment_ids_bind_to_document_page_and_supplied_sources(self):
        sent = []
        results = []

        def handle(req):
            msg = json.loads(req.content)['messages'][1]['content']
            if isinstance(msg, list) and 'fragments' in json.loads(msg[0]['text']):
                pages = [json.loads(item['text']) for item in msg[::2]]
                sent.append(pages)
                notes = []
                for page in pages:
                    ids = list(page['fragments'])
                    notes.append(dict(evidence(1), quotes=[ids[1], ids[1], 'unverified']))
                return respond(req, notes)
            sent.append(json.loads(msg[0]['text'] if isinstance(msg, list) else msg))
            if 'groups' in sent[-1]:
                return respond(req, merged)
            return reply(json.dumps(results.pop(0)))

        sample = Sample()
        sample.count = 2
        async with mocked(handle) as api:
            old = await ready(sample, api, 'mock')
            await act(old, 'next')
            self.assertFalse(old.state()['errors'])
            stale = list(sent[0][0]['fragments'])[1]
            reader = await ready(sample, api, 'mock')
            await read_pages(reader)
            first, second = [list(s['fragments'])[1] for s in (sent[1][0], sent[2][0])]
            self.assertEqual(len({stale, first, second}), 3)
            self.assertEqual(reader.state()['evidence'][1]['quotes'], [citation(1)['quote']])
            self.assertEqual(reader.state()['evidence'][1]['omitted'], 1)
            results.append(paths([1, 2]))
            await act(reader, 'next')
            guided = lesson(2)['lesson']
            results.append(dict(lesson=dict(guided, citations=[stale, first, second, second, 'unverified'])))
            await act(reader, 'lesson', step=2)
            self.assertEqual(reader.state()['lessons'][2], dict(citations=guided['citations'], omitted=3))
            self.assertEqual(sent[-1]['sources'][0]['fragments'], sent[2][0]['fragments'])
            self.assertEqual(sent[-1]['sources'][0]['evidence']['quotes'], [second])
            results.append(dict(wire(), citations=[first, stale, 'unverified']))
            self.assertEqual((await act(reader, 'ask', page=1, question='方法'))['answer'], dict(citations=[citation(1)], omitted=2))
            results.append(dict(wire(), citations=[stale]))
            failed = await act(reader, 'ask', page=1, question='舊文件')
            self.assertEqual(failed['error']['code'], 'SOURCE_ID')
            self.assertNotIn('unverified', str(reader.state()))
            self.assertEqual((reader.state()['used'], len(sent)), (7, 8))

    async def test_retry_keeps_page_ids_and_full_tokens_but_rejects_a_different_page_id(self):
        class Dense(Sample):
            count = 2

            async def pair(self, n):
                text = ('x' * 360 + ' non-\nsignificant.\n' + 'y' * 360 + ' −1 234.5 %.\nEnd.')
                return text, 'aW1hZ2U='

        sent = []

        def handle(req):
            msg = json.loads(req.content)['messages'][1]['content']
            sent.extend(json.loads(item['text'])['fragments'] for item in msg[::2])
            if len(sent) <= 2:
                return respond(req, [dict(evidence(1), quotes=list(sent[0]))])
            return respond(req, dict(evidence(1), quotes=list(sent[2])))

        async with mocked(handle) as api:
            doc = Dense()
            reader = await ready(doc, api, 'mock')
            await act(reader, 'next')
            await act(reader, 'next')
            self.assertEqual(reader.state()['errors'][2]['code'], 'SOURCE_ID')
            self.assertNotIn(2, reader.state()['evidence'])
            await act(reader, 'retry', page=2)
            self.assertEqual(sent[1], sent[2])
            self.assertEqual(''.join(sent[2].values()), (await doc.pair(2))[0])
            quotes = reader.state()['evidence'][2]['quotes']
            self.assertIn('non-\nsignificant.', quotes)
            self.assertIn('−1 234.5 %.', quotes)
            self.assertEqual((reader.state()['used'], len(sent)), (3, 3))

    async def test_punctuation_ids_and_bad_literals_are_omitted_in_all_stages(self):
        class Page(Sample):
            count = 1

            async def pair(self, n):
                return '.\n\nA 1/2 reduction.', 'aW1hZ2U='

        replies = []

        def handle(req):
            msg = json.loads(req.content)['messages'][1]['content']
            if isinstance(msg, list) and 'fragments' in json.loads(msg[0]['text']):
                dot, full = json.loads(msg[0]['text'])['fragments']
                refs = [dot, dict(page=1, quote='.'), dict(page=1, quote='2 reduction.'), full]
                replies.extend([paths([1]), dict(lesson=dict(lesson()['lesson'], citations=refs)),
                                dict(wire(), citations=refs), dict(wire(), citations=[dot])])
                return respond(req, [dict(evidence(1), quotes=[dot, '.', '2 reduction.', full])])
            return reply(json.dumps(replies.pop(0)))

        async with mocked(handle) as api:
            reader = await ready(Page(), api, 'mock')
            await act(reader, 'next')
            self.assertEqual(reader.state()['evidence'][1]['quotes'], ['A 1/2 reduction.'])
            self.assertEqual(reader.state()['evidence'][1]['omitted'], 3)
            await act(reader, 'next')
            await act(reader, 'lesson', step=1)
            result = (await act(reader, 'ask', page=1, question='比例'))['answer']
            for data in (reader.state()['lessons'][1], result):
                self.assertEqual(data['citations'], [dict(page=1, quote='A 1/2 reduction.')])
                self.assertEqual(data['omitted'], 3)
            failed = await act(reader, 'ask', page=1, question='只有句點')
            self.assertEqual(failed['error']['code'], 'SOURCE_QUOTE')
            self.assertEqual(reader.state()['used'], 5)

    async def test_bad_reference_shapes_do_not_taint_verified_siblings(self):
        sample = Sample()
        sample.count = 1
        bad = [None, '', 7, {}, {'page': True, 'quote': 'private-data'}]
        results = iter([[dict(evidence(1), quotes=[*bad, *evidence(1)['quotes']])],
                        dict(wire(), citations=[citation(1), *bad, dict(citation(1), id='@invalid')])])
        async with mocked(lambda req: respond(req, next(results))) as api:
            reader = await ready(sample, api, 'mock')
            await act(reader, 'next')
            self.assertEqual(reader.state()['evidence'][1]['omitted'], 5)
            self.assertEqual(reader.state()['evidence'][1]['quotes'], evidence(1)['quotes'])
            result = (await act(reader, 'ask', page=1, question='方法'))['answer']
            self.assertEqual(result, dict(citations=[citation(1)], omitted=6))

    async def test_lazy_cache_rebuild_quota_and_sources(self):
        plan = paths([1, 2])
        plan['steps'][0]['pages'] = [1, 2]
        rebuilt = paths([1, 2])
        rebuilt['steps'][0].update(pages=[1, 2], hurdle='重建後須重新核對兩頁')
        results = iter([*sequential([evidence(1), evidence(2), evidence(1)]), plan, lesson(1, 2), evidence(3), merged, rebuilt,
                        lesson(3), dict(lesson=None)])
        requests = []

        def handle(req):
            requests.append(json.loads(req.content)['messages'][1]['content'])
            data = next(results)
            if data == evidence(3):
                data = whole(req, [data])['pages'][0]['note']
            return respond(req, data)

        async with mocked(handle) as api:
            reader = await ready(Sample(), api, 'mock', limit=6)
            for _ in range(6):
                await act(reader, 'next')
            revision = reader.state()['revision']
            with self.assertRaises(ValueError):
                await act(reader, 'lesson', step=1, revision=revision)
            self.assertEqual(len(requests), 6)
            await act(reader, 'lesson', step=1, revision=revision, allow=True)
            with self.assertRaises(ValueError):
                await act(reader, 'lesson', step=1, revision=revision)
            revision = reader.state()['revision']
            await act(reader, 'lesson', step=1, revision=revision)
            self.assertEqual(reader.state()['used'], 7)
            self.assertEqual(len(requests), 7)
            context = json.loads(requests[-1][0]['text'])
            self.assertEqual(requests[-1][1:], [dict(type='image_url', image_url=dict(url='data:image/png;base64,aW1hZ2U='))] * 2)
            self.assertEqual([''.join(s['fragments'].values()) for s in context['sources']], TEXT[:2])
            self.assertEqual(context['overview'], reader.state()['overview'])
            self.assertEqual(set(context), {'overview', 'question', 'hurdle', 'sources', 'prerequisites'})
            self.assertNotIn('basic', requests[-1][0]['text'])
            self.assertEqual(reader.state()['lessons'][1], lesson(1, 2)['lesson'])
            await act(reader, 'retry', page=3, allow=True)
            self.assertFalse(reader.state()['lessons'])
            await act(reader, 'next', allow=True)
            await act(reader, 'next', allow=True)
            with self.assertRaises(ValueError):
                await act(reader, 'lesson', step=1, revision=revision, allow=True)
            await act(reader, 'lesson', step=1, allow=True)
            self.assertEqual(reader.state()['lesson_errors'][1]['code'], 'SOURCE_PAGE')
            await act(reader, 'lesson', step=1, allow=True, attempt=1)
            await act(reader, 'lesson', step=1)
            self.assertIsNone(reader.state()['lessons'][1])
            self.assertEqual(reader.state()['used'], 12)
            self.assertEqual(len(requests), 12)
            self.assertFalse(Reader(Sample(), api, 'mock').state()['lessons'])


class Questions(unittest.IsolatedAsyncioTestCase):
    async def test_413_requires_new_preview_for_text_only_and_keeps_citation_checks(self):
        calls = []
        visual = dict(page=2, location='圖 1', units='件', clarity='趨勢', reading='上升')
        replies = iter([*sequential([evidence(1), evidence(2)]), wire(2), None,
                        wire(1), dict(wire(2), visuals=[visual]), wire(2), None])
        def handle(req):
            calls.append(req.content)
            result = next(replies)
            return httpx.Response(413, text='private') if result is None else respond(req, result)
        doc = Sample()
        doc.count = 2
        async with mocked(handle) as api:
            reader = await ready(doc, api, 'mock', limit=5)
            await read_pages(reader)
            await act(reader, 'ask', page=2, question='先前問答')
            args = dict(page=2, question='實驗如何切分？')
            failed = await act(reader, 'ask', **args)
            self.assertEqual((len(calls), failed['used'], failed['error']['code']), (5, 5, 'HTTP_413'))
            self.assertIn('精簡文字', failed['error']['action'])
            self.assertNotIn('private', str(failed))
            normal = await act(reader, 'preview', **args)
            self.assertTrue(normal['history'])
            args['text_only'] = True
            plan = await act(reader, 'preview', **args)
            self.assertEqual((plan['pages'], plan['history'], plan['text_only']), ([2], [], True))
            self.assertLess(plan['request_bytes'], normal['request_bytes'])
            with self.assertRaises(ValueError):
                await act(reader, 'ask', **args, approval=normal['approval'], allow=True)
            with self.assertRaises(ValueError):
                await act(reader, 'ask', **args)
            with self.assertRaises(ValueError):
                await act(reader, 'preview', **dict(args, text_only='true'))
            both = await act(reader, 'preview', **dict(args, question='比較第1、2頁'))
            self.assertEqual(both['pages'], [2, 1])
            self.assertIn('error', await act(reader, 'preview', **dict(args, question='比較第2、3頁')))
            reader.MAX_BYTES = plan['request_bytes'] - 1
            self.assertEqual((await act(reader, 'preview', **args))['error']['code'], 'INPUT_CAPACITY')
            reader.MAX_BYTES += 1
            self.assertEqual(len(calls), 5)
            for code in ('SOURCE_PAGE', 'SOURCE_PAGE'):
                self.assertEqual((await act(reader, 'ask', **args, allow=True))['error']['code'], code)
            self.assertEqual((await act(reader, 'ask', **args, allow=True))['answer'], answer(2))
            again = await act(reader, 'ask', **args, allow=True)
            self.assertEqual((len(calls), again['used'], again['error']['code']), (9, 9, 'HTTP_413'))
            self.assertIn('服務', again['error']['action'])
            for request in calls[5:]:
                messages = json.loads(request)['messages']
                self.assertIn('沒有圖片', messages[0]['content'])
                content, = messages[1]['content']
                context = json.loads(content['text'])
                self.assertNotIn('先前問答', str(context))
                source, = context['sources']
                self.assertEqual(set(source), {'page', 'fragments'})
                self.assertEqual((source['page'], ''.join(source['fragments'].values())), (2, TEXT[1]))

    async def test_legacy_quote_must_include_per_mille(self):
        class Rates(Sample):
            count = 1

            async def pair(self, n):
                return TEXT[0] + '\nThe rate was 1.5‰.', 'aW1hZ2U='

        partial = dict(wire(), citations=[dict(page=1, quote='The rate was 1.5')])
        complete = dict(answer(), citations=[dict(page=1, quote='The rate was 1.5‰')])
        replies = iter([[evidence(1)], partial, dict(complete, intent='other', targets=[])])
        async with mocked(lambda req: respond(req, next(replies))) as api:
            reader = await ready(Rates(), api, 'mock')
            await act(reader, 'next')
            failed = await act(reader, 'ask', page=1, question='比率？')
            self.assertEqual(failed.get('error', {}).get('code'), 'SOURCE_QUOTE')
            self.assertEqual((await act(reader, 'ask', page=1, question='完整比率？'))['answer'], complete)
            self.assertEqual(reader.state()['used'], 3)

    async def test_premature_overage_cannot_be_replayed_after_last_included_lesson(self):
        sample = Sample()
        sample.count = 1
        replies = iter([[evidence(1)], paths([1]), lesson(1), wire(1)])
        async with mocked(lambda req: respond(req, next(replies))) as api:
            reader = await ready(sample, api, 'mock', limit=3)
            await act(reader, 'next')
            await act(reader, 'next')
            revision = reader.state()['revision']
            with self.assertRaises(ValueError):
                await act(reader, 'ask', page=1, question='問題', revision=revision, allow=True)
            await act(reader, 'lesson', step=1, revision=revision)
            with self.assertRaises(ValueError):
                await act(reader, 'ask', page=1, question='問題', revision=revision, allow=True)
            self.assertEqual((reader.state()['used'], reader.state()['limit']), (3, 3))

    async def test_qa_and_lessons_share_single_use_overages_even_after_errors(self):
        sent = []
        replies = iter([[evidence(1)], paths([1]), lesson(1), wire(3), wire(1)])

        def handle(req):
            sent.append(req)
            return respond(req, next(replies))

        sample = Sample()
        sample.count = 1
        async with mocked(handle) as api:
            reader = await ready(sample, api, 'mock', limit=2)
            await act(reader, 'next')
            await act(reader, 'next')
            before = reader.state()['revision']
            with self.assertRaises(ValueError):
                await act(reader, 'ask', page=1, question='方法', revision=before)
            await act(reader, 'lesson', step=1, revision=before, allow=True)
            with self.assertRaises(ValueError):
                await act(reader, 'ask', page=1, question='方法', revision=before, allow=True)
            after = reader.state()['revision']
            with self.assertRaises(ValueError):
                await act(reader, 'ask', page=1, question='  ', revision=after, allow=True)
            self.assertEqual((reader.state()['used'], reader.state()['limit'], len(sent)), (3, 3, 3))
            failed = await act(reader, 'ask', page=1, question='錯誤', revision=after, allow=True)
            self.assertEqual(failed['error']['code'], 'SOURCE_PAGE')
            for rev, allow in ((after, True), (reader.state()['revision'], False), (reader.state()['revision'], 1)):
                with self.assertRaises(ValueError):
                    await act(reader, 'ask', page=1, question='錯誤', revision=rev, allow=allow)
            self.assertEqual((reader.state()['used'], reader.state()['limit'], len(sent)), (4, 4, 4))
            result = (await act(reader, 'ask', page=1, question='方法', allow=True))['answer']
            self.assertEqual(result, answer(1))
            self.assertEqual((reader.state()['used'], reader.state()['limit'], len(sent)), (5, 5, 5))

    async def test_qa_rejects_missing_stale_and_cross_document_revision_without_step(self):
        requests = []
        responses = iter(sequential([evidence(1), evidence(2), evidence(3)]) * 2 + [paths([2])])

        def handle(req):
            requests.append(req)
            return respond(req, next(responses))

        async with mocked(handle) as client:
            old, new = await ready(Sample(), client, 'mock'), await ready(Sample(), client, 'mock')
            await read_pages(old)
            await read_pages(new)
            for stale in (None, old.state()['revision']):
                with self.assertRaises(ValueError):
                    await act(new, 'ask', page=1, question='過期追問', revision=stale)
            previous = new.state()['revision']
            await act(new, 'next')
            with self.assertRaises(ValueError):
                await act(new, 'ask', page=1, question='舊版本', revision=previous)
            self.assertEqual(len(requests), 11)

    async def test_merged_concept_preserves_all_seven_pages_for_teaching_and_question(self):
        doc = Sample()
        doc.count = 7
        plan = paths([1, 7])
        plan['steps'][0]['pages'] = [1, 2, 3, 4, 5, 6]
        plan['steps'][1]['question'] = plan['steps'][0]['question']
        all_pages = list(range(1, 8))
        notes = [evidence((n - 1) % 3 + 1) for n in all_pages]
        data = lesson()
        data['lesson']['citations'] = [dict(page=n, quote=notes[n - 1]['quotes'][0]) for n in all_pages]
        both = dict(answer(1), citations=[data['lesson']['citations'][i] for i in (0, 6)])
        replies = iter([*sequential(notes), plan, data, dict(answer(1), intent='compare', targets=[1, 7]),
                        dict(answer(1, 2), intent='compare', targets=[1, 2]), dict(both, intent='compare', targets=[1, 7])])
        sent = []
        def handle(req):
            sent.append(json.loads(req.content)['messages'][1]['content'])
            return respond(req, next(replies))
        async with mocked(handle) as client:
            reader = await ready(doc, client, 'mock')
            await read_pages(reader)
            await act(reader, 'next')
            done = await act(reader, 'batch', step=1)
            self.assertEqual(done['lessons'][1]['citations'], data['lesson']['citations'])
            args = dict(page=1, step=1, question='如何比較？')
            self.assertEqual((await act(reader, 'preview', **args))['pages'], all_pages)
            incomplete = await act(reader, 'ask', **args)
            self.assertIsNone(incomplete['answer'])
            self.assertFalse((await act(reader, 'preview', **args))['history'])
            self.assertEqual(len(sent), 16)
            args['question'] = '比較第 1 頁和第 7 頁的差異'
            self.assertIsNone((await act(reader, 'ask', **args))['answer'])
            self.assertFalse((await act(reader, 'preview', **args))['history'])
            self.assertEqual((await act(reader, 'ask', **args))['answer'], both)
            self.assertEqual(len((await act(reader, 'preview', **args))['history']), 1)
            self.assertEqual(len(sent), 18)
            for content in sent[14:16]:
                self.assertEqual(len(content), 8)
                self.assertEqual([s['page'] for s in json.loads(content[0]['text'])['sources']], all_pages)

    async def test_comparison_followup_rejects_unrelated_sides_in_page_and_single_concept(self):
        doc = Sample()
        doc.count = 9
        both = dict(answer(), citations=[dict(page=n, quote=citation(n - 6)['quote']) for n in (8, 9)])
        wrong = dict(answer(1, 2), intent='continue', targets=[1, 2])
        series = [dict(both, intent='compare', targets=[8, 9]), wrong,
                  *[dict(both, intent='continue', targets=[8, 9])] * 4, wrong]
        replies = iter([*sequential([evidence(n) for n in (1, 2, 3) * 3]), paths([1]), *series, *series])
        async with mocked(lambda req: respond(req, next(replies))) as client:
            reader = await ready(doc, client, 'mock')
            await read_pages(reader)
            await act(reader, 'next')
            for step in (None, 1):
                with self.subTest(step=step):
                    start = dict(page=1, step=step, question='比較第8頁和第9頁')
                    self.assertEqual((await act(reader, 'ask', **start))['answer'], both)
                    follow = dict(start, question='這兩頁差異呢？')
                    self.assertTrue({8, 9} <= set((await act(reader, 'preview', **follow))['pages']))
                    result = await act(reader, 'ask', **follow)
                    history = (await act(reader, 'preview', **follow))['history']
                    good = await act(reader, 'ask', **follow)
                    self.assertIsNone(result['answer'])
                    self.assertEqual([turn['question'] for turn in history], [start['question']])
                    self.assertEqual(history[0]['pair'], [8, 9])
                    self.assertEqual(good['answer'], both)
                    for _ in range(3):
                        self.assertEqual((await act(reader, 'ask', **follow))['answer'], both)
                    # The named question has aged out; its most recent checked comparison remains.
                    self.assertIsNone((await act(reader, 'ask', **follow))['answer'])

    async def test_page_reference_next_to_chinese_but_not_inside_p2p(self):
        replies = iter([*sequential([evidence(1), evidence(2), evidence(3)]), *[wire(1)] * 4])
        async with mocked(lambda req: respond(req, next(replies))) as client:
            reader = await ready(Sample(), client, 'mock')
            await read_pages(reader)
            for text_only in (False, True):
                for question, pages, expected in (('P2P 是什麼？', [1], answer(1)), ('請看p.2的結果？', [1, 2], None)):
                    with self.subTest(question=question, text_only=text_only):
                        query = dict(page=1, question=question, text_only=text_only)
                        preview = await act(reader, 'preview', **query)
                        if text_only:
                            self.assertEqual(preview['pages'], pages)
                        result = await act(reader, 'ask', approval=preview['approval'], **query)
                        self.assertEqual(result['answer'], expected)
    async def test_other_requires_a_citation_from_the_single_named_page(self):
        replies = iter([*sequential([evidence(1), evidence(2)]), *[wire(1), wire(), wire(2)] * 2])
        doc = Sample()
        doc.count = 2
        async with mocked(lambda req: respond(req, next(replies))) as client:
            reader = await ready(doc, client, 'mock')
            await read_pages(reader)
            for text_only in (False, True):
                query = dict(page=1, question='第 2 頁的結果？', text_only=text_only)
                for expected in (None, None, answer(2)):
                    self.assertEqual((await act(reader, 'ask', **query))['answer'], expected)
            self.assertEqual(len((await act(reader, 'preview', page=1, question='？'))['history']), 2)

    async def test_repeated_ordinals_with_one_page_suffix_require_both_named_pages(self):
        doc = Sample()
        doc.count = 9
        sides = [dict(page=n, quote=citation(n - 6)['quote']) for n in (8, 9)]
        both = dict(answer(), citations=sides)
        replies = iter([*sequential([evidence(n) for n in (1, 2, 3) * 3]),
                        dict(both, intent='compare', targets=[1, 9], citations=[citation(1), sides[1]]),
                        dict(both, intent='compare', targets=[8, 9])])
        async with mocked(lambda req: respond(req, next(replies))) as client:
            reader = await ready(doc, client, 'mock')
            await read_pages(reader)
            query = dict(page=1, question='比較第8和第9頁')
            self.assertIsNone((await act(reader, 'ask', **query))['answer'])
            preview = await act(reader, 'preview', **query)
            self.assertEqual(preview['history'], [])
            self.assertEqual(preview['pages'][:3], [1, 8, 9])
            self.assertEqual((await act(reader, 'ask', approval=preview['approval'], **query))['answer'], both)
            self.assertEqual((await act(reader, 'preview', **query))['history'][0]['pair'], [8, 9])

    async def test_structured_intent_validates_both_sides_once_and_stops_after_topic_change(self):
        doc = Sample()
        doc.count = 9
        sides = [dict(page=n, quote=citation(n - 6)['quote']) for n in (8, 9)]
        both = dict(answer(), citations=[citation(1), *sides])
        replies = sequential([evidence(n) for n in (1, 2, 3) * 3])
        sent = []
        def handle(req):
            sent.append(json.loads(req.content)['messages'])
            return respond(req, replies.pop(0))
        async with mocked(handle) as client:
            reader = await ready(doc, client, 'mock')
            await read_pages(reader)
            async def ask(question, wire):
                preview = await act(reader, 'preview', page=1, question=question)
                before = len(sent)
                replies.append(wire)
                result = await act(reader, 'ask', page=1, question=question, approval=preview['approval'])
                self.assertEqual((len(sent), reader.state()['used']), (before + 1, before + 1))
                content = sent[-1][1]['content']
                self.assertEqual(json.loads(content[0]['text'])['history'], preview['history'])
                self.assertEqual(len(content), 1 + len(preview['pages']))
                return result
            first = await ask('比較第8、9頁', dict(both, intent='compare', targets=[8, 9]))
            self.assertEqual(first.get('answer'), both, first)
            self.assertIn('targets', sent[-1][0]['content'])
            for question in ('第8頁為何較高？', '這兩頁的兩組數據有何差異？'):
                for refs in ([citation(1)], [citation(1), sides[0]]):
                    with self.subTest(question=question, refs=refs):
                        result = await ask(question, dict(both, intent='continue', targets=[8, 9], citations=refs))
                        self.assertIsNone(result['answer'])
                good = await ask(question, dict(both, intent='continue', targets=[8, 9]))
                self.assertEqual(good['answer'], both)
            for intent, targets in [('continue', [1, 8]), ('compare', [8, 8]), ('unclear', []),
                                    ('same_page', [1, 8]), ('other', [8]), ('compare', [8, 10])]:
                result = await ask('為何？', dict(both, intent=intent, targets=targets))
                self.assertIsNone(result['answer'], (intent, targets))
            self.assertEqual(len((await act(reader, 'preview', page=1, question='？'))['history']), 3)
            new = await ask('換個話題，研究動機？', dict(answer(1), intent='other', targets=[]))
            self.assertEqual(new['answer'], answer(1))
            stale = await ask('為何？', dict(both, intent='continue', targets=[8, 9]))
            self.assertIsNone(stale['answer'])
            for bad in (answer(1), dict(answer(1), intent='other'), dict(answer(1), targets=[]),
                        dict(answer(1), intent='compare', targets=[True, 2]), dict(answer(1), intent='bad', targets=[])):
                result = await ask('換個話題', bad)
                self.assertEqual(result['error']['code'], 'MODEL_FIELDS')
            self.assertEqual((await act(reader, 'preview', page=1, question='？'))['history'][-1]['question'], '換個話題，研究動機？')
    async def test_continuation_needs_the_pair_in_the_actual_sent_history(self):
        replies = iter([*sequential([evidence(1), evidence(2), evidence(3)]), dict(answer(1, 2), intent='compare', targets=[1, 2]),
                        dict(answer(1, 2), intent='continue', targets=[1, 2])])
        sent = []
        def handle(req):
            sent.append(json.loads(req.content)['messages'][1]['content'])
            return respond(req, next(replies))
        async with mocked(handle) as client:
            reader = await ready(Sample(), client, 'mock')
            await read_pages(reader)
            await act(reader, 'ask', page=1, question='比較第1、2頁')
            query = dict(page=1, question='哪個多？')
            full = await act(reader, 'preview', **query)
            self.assertEqual(full['history'][-1]['pair'], [1, 2])
            reader.MAX_BYTES = full['request_bytes'] - 1
            reduced = await act(reader, 'preview', **query)
            self.assertEqual(reduced['history'], [])
            result = await act(reader, 'ask', approval=reduced['approval'], **query)
            self.assertEqual(json.loads(sent[-1][0]['text'])['history'], [])
            self.assertIsNone(result['answer'])
            del reader.MAX_BYTES
            self.assertEqual((await act(reader, 'preview', **query))['history'], full['history'])
            self.assertEqual((reader.state()['used'], len(sent)), (7, 7))
    async def test_followup_targets_are_independent_of_viewport_and_extra_background_citations(self):
        doc = Sample()
        doc.count = 9
        sides = [dict(page=n, quote=citation(n - 6)['quote']) for n in (8, 9)]
        supported = dict(answer(), citations=[citation(1), *sides])
        wrong = dict(answer(), citations=[citation(1), sides[0]], intent='continue', targets=[8, 9])
        sent = []
        series = [dict(supported, intent='compare', targets=[8, 9]), wrong, wrong,
                  *[dict(supported, intent='continue', targets=[8, 9])] * 4, wrong,
                  dict(answer(1), intent='same_page', targets=[1])]
        replies = iter([*sequential([evidence(n) for n in (1, 2, 3) * 3]), paths([1]), *series, *series])
        def handle(req):
            sent.append(json.loads(req.content)['messages'][1]['content'])
            return respond(req, next(replies))
        async with mocked(handle) as client:
            reader = await ready(doc, client, 'mock')
            await read_pages(reader)
            await act(reader, 'next')
            for step in (None, 1):
                scope = dict(page=1, step=step)
                start = '比較第8、9頁'
                self.assertEqual((await act(reader, 'ask', **scope, question=start))['answer'], supported)
                for question in ('這兩頁中，第8頁為何較高？', '那差異呢？'):
                    with self.subTest(step=step, question=question):
                        result = await act(reader, 'ask', **scope, question=question)
                        self.assertIsNone(result['answer'])
                        self.assertEqual([t['question'] for t in (await act(reader, 'preview', **scope, question=question))['history']], [start])
                for _ in range(4):
                    result = await act(reader, 'ask', **scope, question='那差異呢？')
                    self.assertEqual(result['answer'], supported)
                follow = dict(scope, question='這兩頁差異呢？')
                plan = await act(reader, 'preview', **follow)
                result = await act(reader, 'ask', **follow)
                with self.subTest(step=step, aged=True):
                    self.assertEqual([t.get('pair') for t in plan['history']], [[8, 9]] * 4)
                    self.assertEqual(json.loads(sent[-1][0]['text'])['history'], plan['history'])
                    self.assertIsNone(result['answer'])
                with self.subTest(step=step, single=True):
                    single = await act(reader, 'ask', **scope, question='同頁第1組和第2組，這兩者差異？')
                    self.assertEqual(single['answer'], answer(1))

    async def test_unnamed_page_comparison_needs_viewport_and_two_sources(self):
        replies = iter([*sequential([evidence(1), evidence(2), evidence(3)]), dict(answer(2, 3), intent='compare', targets=[1, 3]),
                        dict(answer(1), intent='compare', targets=[1, 2]), wire(1, 3)])
        async with mocked(lambda req: respond(req, next(replies))) as client:
            reader = await ready(Sample(), client, 'mock')
            await read_pages(reader)
            for question in ('這兩頁差在哪？', 'Compare the values'):
                with self.subTest(question=question):
                    self.assertIsNone((await act(reader, 'ask', page=1, question=question))['answer'])
            await act(reader, 'ask', page=1, question='背景？')
            plan = await act(reader, 'preview', page=1, question='結果？')
            self.assertNotIn('pair', plan['history'][-1])

    async def test_named_comparison_sides_and_two_groups_on_one_page(self):
        doc = Sample()
        doc.count = 9
        both = dict(answer(), citations=[dict(page=n, quote=citation(n - 6)['quote']) for n in (8, 9)])
        wrong = dict(answer(1), citations=[citation(1), both['citations'][0]], intent='compare', targets=[8, 9])
        replies = iter([*sequential([evidence(n) for n in (1, 2, 3) * 3]), wrong, wrong,
                        dict(both, intent='compare', targets=[8, 9]), *[dict(answer(2), intent='same_page', targets=[2])] * 3])
        async with mocked(lambda req: respond(req, next(replies))) as client:
            reader = await ready(doc, client, 'mock')
            await read_pages(reader)
            for question in ('第8頁和第9頁哪個更高？', '比較第8、9頁'):
                with self.subTest(question=question):
                    plan = await act(reader, 'preview', page=1, question=question)
                    result = await act(reader, 'ask', page=1, question=question)
                    self.assertTrue({8, 9} <= set(plan['pages']), plan['pages'])
                    self.assertIsNone(result['answer'])
            plan = await act(reader, 'preview', page=1, question='比較第8、9頁')
            self.assertFalse(plan['history'])
            self.assertEqual((await act(reader, 'ask', page=1, question='比較第8、9頁'))['answer'], both)
            for question in ('比較第2頁的 A 和 B 兩組', '這一頁兩組的差異？', '比較同頁第1組和第2組'):
                with self.subTest(question=question):
                    self.assertEqual((await act(reader, 'ask', page=2, question=question))['answer'], answer(2))

    async def test_qa_followup_retrieves_prior_evidence_images_and_sheds_oldest_context(self):
        class LongPaper(Sample):
            count = 9
            async def pair(self, n):
                return TEXT[0] + f'\nPage{n}.', base64.b64encode(bytes([n])).decode()
        notes = [evidence(1)] * 9
        replies = iter([*sequential(notes), *(dict(wire(), citations=[dict(page=n, quote=f'Page{n}.')]) for n in (8, 9, 9))])
        sent = []
        def handle(req):
            sent.append(req.content)
            return respond(req, next(replies))
        async with mocked(handle) as client:
            reader = await ready(LongPaper(), client, 'mock')
            await read_pages(reader)
            await act(reader, 'ask', page=1, question='第 8 頁呢？')
            follow = dict(page=1, question='為什麼？')
            preview = await act(reader, 'preview', **follow)
            self.assertIn(8, preview['pages'])
            self.assertEqual([t['question'] for t in preview['history']], ['第 8 頁呢？'])
            await act(reader, 'ask', page=1, question='第 9 頁呢？')
            reader.MAX_IMAGES = 7  # Six sources for this question plus one prior turn's original.
            reduced = await act(reader, 'preview', **follow)
            self.assertEqual(reduced['pages'], [1, 2, 3, 4, 5, 6, 9])
            self.assertEqual([t['question'] for t in reduced['history']], ['第 9 頁呢？'])
            actual = await act(reader, 'ask', **follow, approval=reduced['approval'])
            self.assertEqual(actual['answer']['citations'], [dict(page=9, quote='Page9.')])
            self.assertEqual(len(sent[-1]), reduced['request_bytes'])
            content = json.loads(sent[-1])['messages'][1]['content']
            ctx = json.loads(content[0]['text'])
            self.assertEqual(ctx['history'], reduced['history'])
            self.assertEqual([s['page'] for s in ctx['sources']], reduced['pages'])
            self.assertIn('Page9.', ''.join(ctx['sources'][-1]['fragments'].values()))
            self.assertEqual([base64.b64decode(p['image_url']['url'].split(',')[1])[0] for p in content[1:]], reduced['pages'])
            reader.MAX_IMAGES = 1
            blocked = await act(reader, 'preview', page=1, question='第 8 頁呢？')
            self.assertEqual(blocked['error']['code'], 'INPUT_CAPACITY')
            self.assertEqual((len(sent), reader.state()['used']), (20, 20))
    async def test_qa_finds_original_beyond_first_six_pages(self):
        class LongPaper(Sample):
            count = 9

            async def pair(self, n):
                suffix = ' RareMarker was not in the notes.' if n == 9 else ''
                return TEXT[0] + suffix, 'aW1hZ2U='

        sent = []

        def handle(req):
            content = json.loads(req.content)['messages'][1]['content']
            if isinstance(content, str):
                return respond(req, merged)
            context = json.loads(content[0]['text'])
            if 'fragments' in context:
                return respond(req, [evidence(1)])
            sent.append(context)
            return reply(json.dumps(dict(wire(), citations=[dict(page=9, quote='RareMarker was not in the notes.'),
                                                           dict(page=8, quote=citation(1)['quote'])])))

        async with mocked(handle) as client:
            reader = await ready(LongPaper(), client, 'mock')
            await read_pages(reader)
            result = (await act(reader, 'ask', page=1, question='RareMarker 是什麼？也請看第 8 頁'))['answer']
            sources = {s['page']: ''.join(s['fragments'].values()) for s in sent[0]['sources']}
            self.assertLessEqual(len(sources), 6)
            self.assertTrue({1, 8, 9} <= sources.keys())
            self.assertEqual([ref['page'] for ref in result['citations']], [9, 8])

    async def test_qa_rejects_unknown_ids_and_suppresses_unsupported_claims(self):
        requests = []
        supported = answer(1, 2)
        forged = dict(wire(), citations=[dict(page=1, quote='fabricated')])
        results = iter([*sequential([evidence(1), evidence(2)]), dict(supported, intent='compare', targets=[1, 2]), wire(3), forged, wire()])

        def handle(req):
            requests.append(json.loads(req.content))
            return respond(req, next(results))

        async with mocked(handle) as client:
            sample = Sample()
            sample.count = 2
            reader = await ready(sample, client, 'mock')
            await read_pages(reader)
            self.assertEqual((await act(reader, 'ask', page=2, question='兩頁的關係？'))['answer'], supported)
            failed = await act(reader, 'ask', page=1, question='假引文')
            self.assertEqual(failed['error']['code'], 'SOURCE_PAGE')
            failed = await act(reader, 'ask', page=1, question='假內容')
            self.assertEqual(failed['error']['code'], 'SOURCE_QUOTE')
            self.assertIsNone((await act(reader, 'ask', page=1, question='沒有資料'))['answer'])
            self.assertEqual(reader.state()['used'], 7)
            self.assertEqual(len(requests), 7)
            sources = json.loads(requests[3]['messages'][1]['content'][0]['text'])['sources']
            self.assertEqual({s['page']: ''.join(s['fragments'].values()) for s in sources}, {1: TEXT[0], 2: TEXT[1]})
            self.assertNotIn('假引文', requests[-1]['messages'][1]['content'][0]['text'])
            self.assertIn('兩頁的關係？', requests[3]['messages'][1]['content'][0]['text'])
