"""Local question planning and actual synthetic SDK traffic, without any private Reader seam."""
import json
import unittest

from paperstep.conversation import Conversation
from tests.test_reader import Sample, TEXT, act, evidence, mocked, paths, read_pages, ready, respond, sequential, wire


class QuestionRequests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.replies = sequential([evidence(1), evidence(2)])

        def handle(req):
            self.calls.append(req.content)
            return respond(req, self.replies.pop(0))

        api = await self.enterAsyncContext(mocked(handle))
        sample = Sample()
        sample.count = 2
        self.reader = await ready(sample, api, 'mock')
        await read_pages(self.reader)

    async def preview(self):
        return await act(self.reader, 'preview', page=2, question='這裡呢？')

    async def test_reader_rebuilds_and_clears_only_matching_checked_conversation(self):
        visual = dict(page=2, location='圖 1 橫軸 B 組', units='同觀察期，縱軸件數', clarity='確值', reading='6 件')
        self.replies.extend([wire(2), paths([1, 2]), dict(wire(2), visuals=[visual]),
                             dict(wire(2), visuals=[dict(visual, page=1)]),
                             dict(wire(2), visuals=[dict(visual, clarity='趨勢')]),
                             dict(wire(2), citations=[dict(page=2, quote='實驗資料')])])
        await act(self.reader, 'ask', page=2, question='建圖前')
        self.assertEqual((await self.preview())['history'][0]['question'], '建圖前')
        await act(self.reader, 'next')
        self.assertFalse((await self.preview())['history'])
        result = await act(self.reader, 'ask', page=2, step=1, question='第一題')
        self.assertEqual(result['answer']['visuals'], [visual])
        follow = dict(page=1, step=1, question='為什麼？')
        plan = await act(self.reader, 'preview', **follow)
        self.assertEqual([t['question'] for t in plan['history']], ['第一題'])
        self.assertFalse((await act(self.reader, 'preview', **dict(follow, step=2)))['history'])
        self.assertFalse((await self.preview())['history'])
        for code in ('SOURCE_PAGE', 'SOURCE_PAGE', 'SOURCE_QUOTE'):
            # Prior answers cannot supply author evidence, even verbatim.
            result = await act(self.reader, 'ask', **follow)
            self.assertEqual(result['error']['code'], code)
            sent = json.loads(json.loads(self.calls[-1])['messages'][1]['content'][0]['text'])
            self.assertEqual(sent['history'], plan['history'])
        before = self.reader.state()
        cleared = await act(self.reader, 'clear')
        self.assertEqual((cleared['used'], len(self.calls)), (9, 9))
        self.assertEqual(self.reader.state()['paths'], before['paths'])
        self.assertFalse((await act(self.reader, 'preview', **follow))['history'])
        with self.assertRaises(ValueError):
            await act(self.reader, 'ask', approval=plan['approval'], **follow)

    async def test_required_input_and_output_overflow_stop_locally_and_preserve_turns(self):
        base = await self.preview()
        self.replies.append(wire(2))
        await act(self.reader, 'ask', page=2, question='保留')
        for key, limit, reason in [('MAX_IMAGES', 1, '圖片'), ('MAX_BYTES', base['request_bytes'] - 1, '位元組'),
                                   ('CONTEXT', base['tokens'] + base['reserve'] - 1, '輸入'),
                                   ('MAX_OUTPUT', base['reserve'] - 1, '輸出預留')]:
            with self.subTest(key=key):
                setattr(self.reader, key, limit)
                stopped = (await self.preview())['error']
                self.assertIn(reason, stopped['message'])
                self.assertEqual(stopped['code'], 'INPUT_CAPACITY')
                self.assertFalse(stopped['retryable'])
                delattr(self.reader, key)
                self.assertEqual((await self.preview())['history'][0]['question'], '保留')
        self.assertEqual((self.reader.state()['used'], len(self.calls)), (4, 4))

    async def test_exact_wire_budget_sheds_oldest_turn_first_not_required_sources_or_images(self):
        self.replies.extend([wire(2)] * 3)
        for question in ('前一題', '最近「中文」與 "引號"\n續行'):
            await act(self.reader, 'ask', page=2, question=question)
        preview = await self.preview()
        size = preview['request_bytes']
        self.reader.MAX_BYTES = size
        self.assertEqual(len((await self.preview())['history']), 2)
        self.reader.MAX_BYTES -= 1
        reduced = await self.preview()
        self.assertEqual(reduced['history'], preview['history'][1:])
        self.reader.MAX_BYTES = reduced['request_bytes'] - 1
        self.assertEqual((await self.preview())['history'], [])
        self.reader.MAX_BYTES = size
        self.assertEqual((await self.preview())['history'], preview['history'])
        self.reader.MAX_BYTES -= 1
        await act(self.reader, 'ask', page=2, question='這裡呢？', approval=reduced['approval'])
        self.assertEqual(len(self.calls[-1]), reduced['request_bytes'])
        content = json.loads(self.calls[-1])['messages'][1]['content']
        self.assertEqual(len(content), 3)
        context = json.loads(content[0]['text'])
        for field in ('question', 'history'):
            self.assertEqual(context[field], reduced[field])
        self.assertEqual([s['page'] for s in context['sources']], reduced['pages'])
        self.assertEqual([''.join(s['fragments'].values()) for s in context['sources']], TEXT[1::-1])
        self.assertEqual([part['image_url']['url'] for part in content[1:]], ['data:image/png;base64,aW1hZ2U='] * 2)
        self.assertEqual((self.reader.state()['used'], len(self.calls)), (6, 6))


class Questions(unittest.TestCase):
    def setUp(self):
        self.chat = Conversation()
        self.sources = [dict(page=n, fragments={f'@sample:{n}:1': f'範例 "{n}"\n'}) for n in (2, 1)]
        self.answer = dict(author='作者', explain='例子', inference='限制', citations=[dict(page=2, quote='範例')])

    def plan(self, question='這裡呢？', step=1, page=2):
        return self.chat.plan(page=page, step=step, question=question, focus='讀圖' if step else None,
                              pages=[2, 1], sources={s['page']: s for s in self.sources}, sizes={2: (0, 8), 1: (0, 4)},
                              capacity=lambda *_: dict(reason=''))

    def test_only_four_latest_complete_turns_are_kept_and_preview_is_detached(self):
        for n in range(6):
            self.chat.finish(self.plan(str(n))[2], self.answer)
        history = self.plan()[0]['history']
        self.assertEqual([turn['question'] for turn in history], ['2', '3', '4', '5'])
        history[0]['answer']['author'] = '非作者'
        self.assertEqual(self.plan()[0]['history'][0]['answer']['author'], '作者')

    def test_errors_and_answers_without_complete_evidence_are_not_history(self):
        for result in (None, dict(citations=self.answer['citations'], omitted=1), dict(self.answer, citations=[])):
            ticket = self.plan('錯誤或缺證')[2]
            self.assertTrue(self.chat.finish(ticket, result))
            self.assertFalse(self.chat.finish(ticket, self.answer))
        self.assertEqual(self.plan()[0]['history'], [])

    def test_clear_or_rebuild_rejects_late_answers_errors_and_other_readers(self):
        ticket = self.plan('已送')[2]
        self.assertFalse(Conversation().finish(ticket, self.answer))
        self.assertTrue(self.chat.finish(ticket, self.answer))
        self.assertFalse(self.chat.finish(ticket, self.answer))
        late = self.plan()[2]
        self.chat.clear()
        self.assertFalse(self.chat.finish(late, self.answer))
        self.assertFalse(self.chat.finish(late, None))
        self.assertEqual(self.plan()[0]['history'], [])
        self.assertEqual(self.sources[0]['fragments'], {'@sample:2:1': '範例 "2"\n'})

    def test_concept_across_pages_or_page_alone_never_an_unrelated_concept(self):
        self.chat.finish(self.plan('概念')[2], self.answer)
        self.assertFalse(self.plan(step=2)[0]['history'])
        self.assertFalse(self.plan(step=None)[0]['history'])
        self.chat.finish(self.plan('單頁', step=None)[2], self.answer)
        self.assertFalse(self.plan(step=None, page=1)[0]['history'])
        self.assertEqual([t['question'] for t in self.plan(step=None)[0]['history']], ['單頁'])
        self.assertEqual([t['question'] for t in self.plan(page=1)[0]['history']], ['概念'])

    def test_only_completed_turns_in_preview_match_model_context_not_sources(self):
        self.plan('未送草稿')
        preview, _, ticket = self.plan('  第一題  ')
        self.assertEqual((preview['question'], preview['pages'], preview['history']), ('第一題', [2, 1], []))
        self.assertTrue(self.chat.finish(ticket, self.answer))
        preview, content, _ = self.plan()
        context = json.loads(content[0]['text'])
        expected = [dict(question='第一題', answer=dict(author='作者', explain='例子', inference='限制'))]
        self.assertEqual(preview['history'], expected)
        self.assertEqual(context, dict(current=2, question='這裡呢？', focus='讀圖', sources=self.sources, history=expected))
