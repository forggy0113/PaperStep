"""Durable Reader behavior. All stores and all inputs are synthetic."""
import json
from pathlib import Path
import tempfile
import unittest

from paperstep.reader import Reader
from tests.test_reader import Sample, act, evidence, lesson, mocked, paths, respond, read_pages, sequential, merged


class Single(Sample):
    count = 1


class MissingOnce(Sample):
    missing = True

    async def pair(self, n):
        if n == 2 and self.missing:
            self.missing = False
            raise TimeoutError
        return await super().pair(n)


class OnlyTwo(Sample):
    async def pair(self, n):
        if n != 2:
            raise TimeoutError
        return await super().pair(n)


class ChangedPage(Sample):
    def __init__(self, page):
        self.page = page

    async def pair(self, n):
        text, image = await super().pair(n)
        return text, image + ('new' if n == self.page else '')


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.calls = []
        self.results = iter([*sequential([evidence(n) for n in (1, 2, 3)]), paths([1]), lesson(1)])

    def handle(self, request):
        self.calls.append(json.loads(request.content)['messages'][1]['content'])
        return respond(request, next(self.results))

    async def reopen(self, api, *, content=b'paper', model='mock', doc=None):
        reader = Reader(doc or Sample(), api, model, cache_dir=self.folder, content=content)
        while not reader.state()['estimate']:
            await act(reader, 'preflight')
        return reader

    async def test_auth_stop_on_reopen_needs_consent_and_manual_retry(self):
        import httpx
        from paperstep.reader import connect

        async with mocked(lambda req: httpx.Response(401)) as api:
            reader = await self.reopen(api, doc=Single())
            await act(reader, 'consent', limit=3)
            view = await act(reader, 'next')
            self.assertEqual(view['errors'][-1]['code'], 'HTTP_401')
            self.assertFalse(view['errors'][-1]['retryable'])
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-1)
        async with connect('https://unit.invalid/v1', 'new-test-only', httpx.MockTransport(self.handle)) as api:
            reader = await self.reopen(api, doc=Single())
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-1)
            view = await act(reader, 'consent', limit=3)
            self.assertIsNone(view['pending'])
            self.assertEqual((view['used'], view['attempts'][-1], self.calls), (1, 1, []))
            self.assertTrue(view['errors'][-1]['retryable'])
            view = await act(reader, 'retry', page=-1)
            self.assertEqual((view['used'], view['attempts'][-1], len(self.calls)), (2, 2, 1))
            self.assertTrue(view['overview'])

    async def test_reopen_is_read_only_and_charges_survive_incompatible_results(self):
        async with mocked(self.handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=7)
            await read_pages(reader)
            await act(reader, 'next')
            done = await act(reader, 'batch', step=1)
        async with mocked(self.handle) as api:
            other = await self.reopen(api, content=b'other')
            self.assertEqual((other.state()['used'], other.state()['estimate']['hits']), (0, 0))
            changed = await self.reopen(api, model='different')
            self.assertEqual((changed.state()['used'], changed.state()['estimate']['hits']), (7, 0))
            reopened = await self.reopen(api)
            view = reopened.state()
            self.assertEqual((view['used'], view['estimate']['hits'], view['estimate']['remaining_max']), (7, 7, 0))
            self.assertFalse(view['consented'])
            self.assertNotEqual(view['revision'], done['revision'])
            for field in ('overview', 'evidence', 'paths', 'lessons'):
                self.assertEqual(view[field], done[field])
            self.assertEqual((await act(reopened, 'route', level='basic', goal='method', selected=[1], current=1))['ids'], [1])
            with self.assertRaises(ValueError):
                await act(reopened, 'preview', page=1, question='問題')
            approved = await act(reopened, 'consent', limit=1)
            self.assertTrue(approved['needs_allow'])
            self.assertEqual(len(self.calls), 7)

    async def test_destination_version_source_and_damaged_storage(self):
        from contextlib import closing
        import sqlite3
        from unittest.mock import patch
        import httpx
        from paperstep.reader import connect

        class Changed(Sample):
            async def pair(self, n):
                text, image = await super().pair(n)
                return text, image + ('changed' if n == 1 else '')

        async with mocked(self.handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=5)
            await act(reader, 'next')
            path, = self.folder.glob('*.sqlite3')
            self.assertNotIn(b'test-only', path.read_bytes())
            self.assertNotIn(b'unit.invalid', path.read_bytes())
            for version in ('FORMAT_VERSION', 'TEACHING_VERSION'):
                with patch.object(Reader, version, 'changed'):
                    self.assertEqual((await self.reopen(api)).state()['estimate']['hits'], 0)
            self.assertEqual((await self.reopen(api, doc=Changed())).state()['estimate']['hits'], 0)
            async with connect('https://different.invalid/v1', 'test-only', httpx.MockTransport(self.handle)) as other:
                self.assertEqual((await self.reopen(other)).state()['estimate']['hits'], 0)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE results SET data='damaged'")
            view = (await self.reopen(api)).state()
            self.assertEqual((view['estimate']['hits'], view['used']), (0, 1))
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE account SET data='damaged'")
            reader = await self.reopen(api)
            self.assertTrue(reader.state()['cache_error'])
            with self.assertRaises(ValueError):
                await act(reader, 'consent', limit=5)
            self.assertEqual(len(self.calls), 1)

    async def test_empty_existing_store_must_not_reset_usage(self):
        async with mocked(self.handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=5)
            await act(reader, 'next')
            await act(reader, 'purge', confirm=True)
            path, = self.folder.glob('*.sqlite3')
            path.write_bytes(b'')  # Simulate a truncated synthetic ledger after clearing results.
            reader = await self.reopen(api)
            self.assertTrue(reader.state()['cache_error'])
            with self.assertRaises(ValueError):
                await act(reader, 'consent', limit=5)

    async def test_lesson_retry_limit_and_no_evidence_survive_reopen(self):
        self.results = iter([*sequential([evidence(n) for n in (1, 2, 3)]), paths([1, 2]), dict(lesson=None), {}, {}, {}])
        async with mocked(self.handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=50)
            await read_pages(reader)
            await act(reader, 'next')
            await act(reader, 'lesson', step=1)
            await act(reader, 'lesson', step=2)
            for count in range(1, 4):
                reader = await self.reopen(api)
                view = await act(reader, 'consent', limit=50)
                self.assertEqual(view['lessons'], {1: None})
                self.assertIsNone(view['pending_lesson'])
                self.assertEqual(view['lesson_attempts'][2], count)
                self.assertEqual(view['lesson_errors'][2]['retryable'], count < 3)
                if count < 3:
                    await act(reader, 'lesson', step=2, attempt=count)
            with self.assertRaises(ValueError):
                await act(reader, 'lesson', step=2, attempt=3)
            self.assertEqual(len(self.calls), 10)

    async def test_interrupted_request_never_automatically_replays(self):
        import asyncio
        started = asyncio.Event()

        async def interrupt(req):
            started.set()
            await asyncio.Event().wait()

        async with mocked(interrupt) as api:
            reader = await self.reopen(api, doc=Single())
            await act(reader, 'consent', limit=5)
            send = asyncio.create_task(act(reader, 'next'))
            await asyncio.wait_for(started.wait(), 3)
            send.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await send
            view = (await self.reopen(api, doc=Single())).state()
            self.assertEqual((view['used'], view['pending']), (1, None))
            self.assertEqual(view['errors'][-1]['code'], 'INTERRUPTED')

    async def test_complete_overview_keeps_its_own_notes_and_map_after_another_repair(self):
        from unittest.mock import patch
        from tests.test_reader import whole

        def handle(req):
            if len(self.calls) == 7:
                self.calls.append('repair')
                note = dict(evidence(2), question='另一份合讀補回的新問題')
                return respond(req, whole(req, [note])['pages'][0]['note'])
            return self.handle(req)

        self.results = iter([*sequential([evidence(1), evidence(2), evidence(3)]), paths([1]), merged, paths([2])])
        async with mocked(handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=10)
            await read_pages(reader)
            first = await act(reader, 'next')
            self.assertEqual(first['overview']['pages'], [1, 2, 3])
            with patch.object(Reader, 'MAX_IMAGES', 2):
                reader = await self.reopen(api, doc=MissingOnce())
                await act(reader, 'consent', limit=10)
                await act(reader, 'next')
                repair = await act(reader, 'prepare', page=2, retry=True)
                await act(reader, 'retry', page=2, approval=repair['approval'])
                second = await act(reader, 'next')
                self.assertEqual(second['overview']['pages'], [1, 3])
                self.assertNotEqual(first['evidence'][2], second['evidence'][2])
                self.assertNotEqual(first['paths'], second['paths'])
                reader = await self.reopen(api)
                view = reader.state()
                self.assertEqual(view['estimate']['strategy'], 'split')
                self.assertEqual((view['pending'], view['evidence'][2]['question']),
                                 (None, first['evidence'][2]['question']))
                for field in ('overview', 'evidence', 'paths', 'attempts'):
                    self.assertEqual(view[field], first[field])
                self.assertEqual((view['estimate']['hits'], view['used'], view['consented']), (6, 9, False))
                self.assertIsNone((await act(reader, 'consent', limit=10))['pending'])
                with self.assertRaises(ValueError):
                    await act(reader, 'next', page=0)
                for page in (1, 2):
                    changed = (await self.reopen(api, doc=ChangedPage(page))).state()
                    self.assertFalse(changed['overview'])
                    self.assertFalse(changed['paths'])
                    self.assertNotIn(page, changed['evidence'])
                self.assertEqual(len(self.calls), 9)

    async def test_repaired_preflight_gap_reopens_without_repaying_for_whole(self):
        from unittest.mock import patch
        from tests.test_reader import whole

        def handle(req):
            self.calls.append(json.loads(req.content)['messages'][1]['content'])
            if len(self.calls) == 1:
                return respond(req, {})
            if len(self.calls) in (2, 3):
                return respond(req, [evidence(1 if len(self.calls) == 2 else 3)])
            if len(self.calls) == 4:
                return respond(req, merged)
            if len(self.calls) == 5:
                return respond(req, whole(req, [evidence(2)])['pages'][0]['note'])
            return respond(req, paths([2]))

        async with mocked(handle) as api:
            with patch.object(Reader, 'MAX_IMAGES', 2):
                reader = await self.reopen(api, doc=MissingOnce())
            self.assertEqual(reader.state()['estimate']['strategy'], 'split')
            await act(reader, 'consent', limit=6)
            await act(reader, 'next')
            await act(reader, 'retry', page=-2)
            await read_pages(reader)
            repair = await act(reader, 'prepare', page=2, retry=True)
            await act(reader, 'retry', page=2, approval=repair['approval'])
            done = await act(reader, 'next')
            self.assertEqual(done['overview']['pages'], [1, 3])
            self.assertEqual(set(done['evidence']), {1, 2, 3})
            reader = await self.reopen(api)
            view = reader.state()
            self.assertIsNone(view['pending'])
            self.assertEqual((view['used'], view['estimate']['hits']), (6, 5))
            for field in ('evidence', 'overview', 'paths', 'attempts'):
                self.assertEqual(view[field], done[field])
            self.assertEqual(view['attempts'][2], 2)
            self.assertEqual(view['pending_lesson'], 1)
            self.assertFalse(view['consented'])
            with patch.object(Reader, 'MAX_IMAGES', 2):
                split = await self.reopen(api)
                restored = split.state()
                self.assertEqual(restored['estimate']['strategy'], 'split')
                self.assertIn('圖片超過 2 張', restored['estimate']['reason'])
                self.assertIsNone(restored['pending'])
                for field in ('evidence', 'overview', 'paths', 'attempts', 'used', 'pending_lesson', 'consented'):
                    self.assertEqual(restored[field], view[field])
                self.assertEqual(restored['estimate']['hits'], 5)
                self.assertEqual((await act(split, 'consent', limit=6))['pending_lesson'], 1)
                with self.assertRaises(ValueError):
                    await act(split, 'next', page=-2)
                changed = (await self.reopen(api, doc=ChangedPage(2))).state()
                self.assertEqual(changed['estimate']['strategy'], 'split')
                self.assertEqual(changed['pending'], -3)
                self.assertFalse(changed['overview'])
            for page in (1, 2):
                other = (await self.reopen(api, doc=ChangedPage(page))).state()
                self.assertNotIn(page, other['evidence'])
                self.assertFalse(other['paths'])
                self.assertFalse(other['overview'])
            self.assertEqual(len(self.calls), 6)

    async def test_local_page_failures_cannot_regain_retries(self):
        class Missing(Sample):
            async def pair(self, n):
                if n == 2:
                    raise TimeoutError
                return await super().pair(n)

        self.results = iter([[evidence(1)]])
        async with mocked(self.handle) as api:
            for count in range(1, 4):
                reader = await self.reopen(api, doc=Missing())
                view = await act(reader, 'consent', limit=5)
                if count == 1:
                    view = await act(reader, 'next')
                self.assertEqual(view['attempts'][2], count)
                self.assertEqual(view['errors'][2]['retryable'], count < 3)
                if count < 3:
                    await act(reader, 'retry', page=2)
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=2)
            self.assertEqual(len(self.calls), 1)

    async def test_local_timeout_after_purge_never_grants_a_fourth_attempt(self):
        class Unstable(Single):
            fail = False

            async def pair(self, n):
                if self.fail:
                    raise TimeoutError
                return await super().pair(n)

        whole = [evidence(1)]
        for teaching in (True, False):
            with self.subTest(teaching=teaching):
                content = b'lesson' if teaching else b'paper'
                plan = [whole, paths([1])]
                # Leave one analysis attempt for the local timeout after purge.
                self.results = iter([*plan, {}, {}, lesson(1), *plan] if teaching else [{}, whole])
                async with mocked(self.handle) as api:
                    reader = await self.reopen(api, content=content, doc=Single())
                    await act(reader, 'consent', limit=10)
                    if teaching:
                        await act(reader, 'next')
                        await act(reader, 'next')
                        for attempt in range(3):
                            done = await act(reader, 'lesson', step=1, attempt=attempt)
                        self.assertTrue(done['lessons'][1])
                    else:
                        await act(reader, 'next')
                        done = await act(reader, 'retry', page=-1)
                        self.assertTrue(done['overview'])
                    await act(reader, 'purge', confirm=True)
                    doc = Unstable()
                    reader = await self.reopen(api, content=content, doc=doc)
                    await act(reader, 'consent', limit=10)
                    if teaching:
                        await act(reader, 'next')
                        await act(reader, 'next')
                    doc.fail = True
                    used = reader.state()['used']
                    view = await act(reader, 'lesson', step=1) if teaching else await act(reader, 'next')
                    error = view['lesson_errors'][1] if teaching else view['errors'][-1]
                    self.assertEqual((error['code'], view['used']), ('PDF_TIMEOUT', used))
                    self.assertFalse(error['retryable'])
                    doc.fail = False
                    with self.assertRaises(ValueError):
                        if teaching:
                            await act(reader, 'lesson', step=1, attempt=3)
                        else:
                            await act(reader, 'retry', page=-1)
                    self.assertEqual(reader.state()['used'], used)

    async def test_third_analysis_with_bad_note_leaves_no_repair_even_after_reopen(self):
        async with mocked(self.handle) as api:
            for doc, work in ((Sample, -2), (Single, -1)):
                with self.subTest(doc=doc):
                    self.calls.clear()
                    content = doc.__name__.encode()
                    self.results = iter([{}, {}, [evidence(2)]])
                    reader = await self.reopen(api, doc=doc(), content=content)
                    await act(reader, 'consent', limit=10)
                    await act(reader, 'next')
                    await act(reader, 'retry', page=work)
                    await act(reader, 'retry', page=work)
                    for reopen in (False, True):
                        if reopen:
                            reader = await self.reopen(api, doc=doc(), content=content)
                            await act(reader, 'consent', limit=10)
                        view = reader.state()
                        self.assertEqual(view['errors'][1]['code'], 'SOURCE_ID')
                        self.assertEqual(view['attempts'], {work: 3, 1: 3})
                        self.assertFalse(view['errors'][1]['retryable'])
                        for intent in ('prepare', 'retry'):
                            with self.assertRaises(ValueError):
                                await act(reader, intent, page=1, retry=True, allow=True)
                        self.assertEqual((reader.state()['used'], len(self.calls)), (3, 3))

    async def test_purge_and_reanalysis_cannot_renew_page_retry_limit(self):
        bad = [[evidence(1)], [evidence(1)]]
        self.results = iter([*bad, {}, {}, [evidence(1)], [evidence(3)]])
        async with mocked(self.handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=6)
            await act(reader, 'next')
            await act(reader, 'next')
            for _ in range(2):
                failed = await act(reader, 'retry', page=2)
            self.assertEqual(failed['attempts'][2], 3)
            self.assertFalse(failed['errors'][2]['retryable'])
            await act(reader, 'purge', confirm=True)
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=6)
            view = await act(reader, 'next')
            self.assertEqual(view['groups'][view['pending']]['pages'], [3])
            view = await act(reader, 'next')
            self.assertEqual(sorted(view['evidence']), [1, 3])
            self.assertIsNone(view['pending'])
            self.assertEqual(view['attempts'][-3], 3)
            self.assertFalse(view['errors'][-3]['retryable'])
            for page in (2, -3):
                with self.assertRaises(ValueError):
                    await act(reader, 'retry', page=page)
            self.assertEqual(len(self.calls), 6)

    async def test_successful_reanalysis_still_spends_the_same_pair_budget(self):
        async with mocked(self.handle) as api:
            for doc, work in ((Sample, -2), (Single, -1)):
                with self.subTest(doc=doc):
                    self.calls.clear()
                    content = doc.__name__.encode()
                    self.results = iter([[evidence(1)]] * 4)
                    for count in (1, 2, 3):
                        reader = await self.reopen(api, doc=doc(), content=content)
                        await act(reader, 'consent', limit=10)
                        await act(reader, 'prepare', page=work)
                        done = await act(reader, 'batch', page=work)
                        self.assertEqual(done['attempts'], {work: count, 1: count})
                        await act(reader, 'purge', confirm=True)
                    reader = await self.reopen(api, doc=doc(), content=content)
                    view = await act(reader, 'consent', limit=10)
                    self.assertNotEqual(view['pending'], work)
                    self.assertEqual(view['attempts'][work], 3)
                    self.assertFalse(view['errors'][work]['retryable'])
                    for intent in ('next', 'prepare', 'batch', 'retry'):
                        with self.assertRaises(ValueError):
                            await act(reader, intent, page=work)
                    self.assertEqual((reader.state()['used'], len(self.calls)), (3, 3))
                    changed = ChangedPage(1)
                    changed.count = doc.count
                    reader = await self.reopen(api, doc=changed, content=content)
                    await act(reader, 'consent', limit=10)
                    view = await act(reader, 'next')
                    self.assertEqual((view['attempts'][work], view['used'], len(self.calls)), (1, 4, 4))

    async def test_reopens_and_purge_never_grant_extra_retries_or_quota(self):
        self.results = iter([{}, {}, {}])
        async with mocked(self.handle) as api:
            for count in range(3):
                reader = await self.reopen(api, doc=Single())
                view = await act(reader, 'consent', limit=0)
                self.assertEqual(view['used'], count)
                if count:
                    self.assertIsNone(view['pending'])
                    self.assertEqual(view['attempts'][-1], count)
                    self.assertTrue(view['errors'][-1]['retryable'])
                view = await act(reader, 'retry' if count else 'next', page=-1, allow=True)
                self.assertEqual(view['used'], count + 1)
            with self.assertRaises(ValueError):
                await act(reader, 'purge')
            await act(reader, 'purge', confirm=True)
            reader = await self.reopen(api, doc=Single())
            view = await act(reader, 'consent', limit=0)
            self.assertFalse(view['errors'][-1]['retryable'])
            self.assertEqual((view['attempts'][-1], view['used'], view['estimate']['remaining_max']), (3, 3, 0))
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-1, allow=True)
            self.assertEqual(len(self.calls), 3)

    async def test_exhausted_merge_reopens_as_verified_notes_then_builds_map(self):
        from tests.test_reader import chapter_response
        class Fifteen(Sample):
            count = 15
        def handle(req):
            body = json.loads(req.content)['messages'][1]['content']
            data = chapter_response(req)
            if isinstance(body, list):
                self.calls.append('leaf')
            else:
                ctx = json.loads(body)
                if 'groups' not in ctx:
                    self.calls.append('map')
                    return respond(req, {} if self.calls.count('map') < 2 else paths([13, 14]))
                self.calls.append(ctx)
                if data['pages'] == [13, 14]:
                    data['overview']['limits'] = data['overview']['question']  # Only page 13 cited.
                    data['overview']['question']['text'] = 'DO NOT TRUST'
            return respond(req, data)
        async with mocked(handle) as api:
            reader = await self.reopen(api, doc=Fifteen())
            await act(reader, 'consent', limit=24)
            view = await read_pages(reader)
            n = view['page_retry']
            self.assertEqual(n, -23)
            self.assertEqual(view['errors'][n]['code'], 'SOURCE_PAGE')
            reader = await self.reopen(api, doc=Fifteen())
            self.assertEqual(reader.state()['estimate']['retries'], {n: 2})
            await act(reader, 'consent', limit=24)
            await act(reader, 'retry', page=n)
            view = await act(reader, 'retry', page=n)
            self.assertEqual(view['groups'][n]['overview']['fallback'], 'SOURCE_PAGE')
            self.assertEqual(view['attempts'][n], 3)
            self.assertNotIn(n, view['errors'])
            self.assertEqual(view['used'], 24)
            # Same ledger as before fallback support: no replacement summary, three failed sends.
            self.assertNotIn(reader._work(n), reader.saved)
            reader = await self.reopen(api, doc=Fifteen())
            reopened = reader.state()
            self.assertEqual(reopened['groups'][n], view['groups'][n])
            self.assertEqual(reopened['evidence'], view['evidence'])
            self.assertEqual(len(self.calls), 24)
            with self.assertRaises(ValueError):
                await act(reader, 'next')
            await act(reader, 'consent', limit=24)
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=n, allow=True)
            with self.assertRaises(ValueError):
                await act(reader, 'next')
            await act(reader, 'budget', limit=50)
            self.assertEqual((await read_pages(reader))['pending'], 0)
            parent = next(c for c in self.calls if isinstance(c, dict) and list(c['fragments']) == ['13', '14', '15'])
            self.assertNotIn('DO NOT TRUST', str(parent))
            for page, note in zip((13, 14), parent['notes']):
                self.assertEqual(note['page'], page)
                self.assertEqual([parent['fragments'][str(page)][k].strip() for k in note['quotes']],
                                 view['evidence'][page]['quotes'])
            self.assertEqual((await act(reader, 'next'))['page_retry'], 0)
            reader = await self.reopen(api, doc=Fifteen())
            self.assertEqual(reader.state()['estimate']['retries'], {0: 2})
            await act(reader, 'consent', limit=50)
            self.assertTrue((await act(reader, 'retry', page=0))['paths'])
            self.assertEqual(self.calls.count('leaf'), 15)
            self.assertEqual(sum(isinstance(c, dict) and list(c['fragments']) == ['13', '14'] for c in self.calls), 3)
            self.assertTrue((await self.reopen(api, doc=Fifteen())).state()['paths'])
    async def test_merge_fallback_requires_two_verified_sides_and_retryable_failure(self):
        import httpx
        from tests.test_reader import chapter_response
        class Pair(Sample):
            count = 2
        for mode in ('gap', 'auth', 'capacity'):
            def handle(req):
                self.calls.append(req)
                if len(self.calls) <= 2:
                    result = chapter_response(req)
                    if len(self.calls) == 2 and mode == 'gap':
                        result['pages'][0]['note']['quotes'] = ['unverified']
                    return respond(req, result)
                return httpx.Response(403) if len(self.calls) == 5 and mode == 'auth' else respond(req, {})
            self.calls.clear()
            async with mocked(handle) as api:
                reader = await self.reopen(api, content=mode.encode(), doc=Pair())
                await act(reader, 'consent', limit=5)
                await read_pages(reader)
                await act(reader, 'retry', page=-4)
                view = await act(reader, 'retry', page=-4)
                if mode == 'capacity':
                    self.assertEqual(view['overview']['fallback'], 'MODEL_FIELDS')
                    reader.MAX_BYTES = 1
                    self.assertFalse(reader.state()['pending_billable'])
                    view = await act(reader, 'next')
                    self.assertEqual(view['errors'][0]['code'], 'INPUT_CAPACITY')
                else:
                    reopened = await self.reopen(api, content=mode.encode(), doc=Pair())
                    for state in (view, reopened.state()):
                        self.assertIsNone(state['overview'])
                        self.assertFalse(state['errors'][-4]['retryable'])
                        self.assertIsNone(state['pending'])
                        if mode == 'gap':
                            self.assertIn('無法備援', state['errors'][-4]['action'])
                        else:
                            self.assertEqual(state['errors'][-4]['code'], 'HTTP_403')
                self.assertEqual(len(self.calls), 5)

    async def test_rebuilt_dependencies_do_not_replay_failed_map_or_merge(self):
        from unittest.mock import patch
        import httpx
        from tests.test_reader import chapter_response

        for work, status in ((0, None), (-4, None), (0, 401), (-4, 403)):
            with self.subTest(work=work, status=status), patch.object(Reader, 'MAX_IMAGES', 2 if work else 3):
                content = f'{work}:{status}'.encode()
                sent = []

                def handle(req):
                    body = json.loads(req.content)['messages'][1]['content']
                    if isinstance(body, list):
                        return respond(req, [evidence(json.loads(item['text'])['page']) for item in body[::2]])
                    if not work and 'groups' in json.loads(body):
                        return respond(req, merged)
                    sent.append(work)
                    if status:
                        if len(sent) == 1:
                            return httpx.Response(status)
                        return respond(req, chapter_response(req) if work else paths([1]))
                    return respond(req, {})

                async with mocked(handle) as api:
                    for rebuild in (False, True):
                        doc = Sample()
                        doc.count = 2
                        reader = await self.reopen(api, content=content, doc=doc)
                        await act(reader, 'consent', limit=50)
                        for _ in range(2 if work else 3):
                            view = await act(reader, 'next')
                        if not rebuild:
                            self.assertEqual(view['pending'], work)
                            view = await act(reader, 'next')
                            if not status:
                                for _ in range(2):
                                    view = await act(reader, 'retry', page=work)
                            if work and not status:
                                self.assertEqual(view['overview']['fallback'], 'MODEL_FIELDS')
                            else:
                                self.assertFalse(view['errors'][work]['retryable'])
                            await act(reader, 'purge', confirm=True)
                    count = 1 if status else 3
                    if view['pending'] == work:
                        await act(reader, 'next')
                    self.assertEqual(len(sent), count, 'automatic replay after rebuilding dependencies')
                    self.assertEqual(view['attempts'][work], count)
                    if work and not status:
                        self.assertEqual(view['pending'], 0)
                        self.assertEqual(view['overview']['fallback'], 'MODEL_FIELDS')
                        self.assertNotIn(work, view['errors'])
                    else:
                        self.assertIsNone(view['pending'])
                        self.assertEqual(view['errors'][work]['retryable'], bool(status))
                    with self.assertRaises(ValueError):
                        await act(reader, 'next', page=work)
                    if status:
                        done = await act(reader, 'retry', page=work)
                        self.assertTrue(done['overview'] if work else done['paths'])
                        self.assertEqual(len(sent), 2)
                    else:
                        with self.assertRaises(ValueError):
                            await act(reader, 'retry', page=work)
                        self.assertEqual(len(sent), 3)

    async def test_single_leaf_survives_other_page_timeout(self):
        import httpx

        class Two(Sample):
            count = 2

        class MissingSecond(MissingOnce):
            count = 2

        def handle(req):
            self.calls.append(req)
            result = next(self.results)
            return result if isinstance(result, httpx.Response) else respond(req, result)

        async with mocked(handle) as api:
            for name, replies in [('success', [[evidence(1)]]), ('413', [httpx.Response(413)]),
                                  ('exhausted', [{}, {}, {}])]:
                with self.subTest(name=name):
                    self.calls.clear()
                    self.results = iter(replies)
                    content = name.encode()
                    reader = await self.reopen(api, doc=Two(), content=content)
                    await act(reader, 'consent', limit=10)
                    first = await act(reader, 'next')
                    for _ in replies[1:]:
                        first = await act(reader, 'retry', page=-2)
                    reader = await self.reopen(api, doc=MissingSecond(), content=content)
                    view = await act(reader, 'consent', limit=10)
                    self.assertEqual(view['evidence'], first['evidence'])
                    self.assertIn(2, view['errors'])
                    if name == 'success':
                        self.assertEqual(view['pending'], 0)
                        self.assertEqual(view['overview']['gaps'], [2])
                    else:
                        self.assertIsNone(view['pending'])
                        self.assertEqual(view['attempts'][-2], len(replies))
                        self.assertFalse(view['errors'][-2]['retryable'])
                        with self.assertRaises(ValueError):
                            await act(reader, 'retry', page=-2)
                    self.assertEqual((view['used'], len(self.calls)), (len(replies), len(replies)))

    async def test_changed_page_does_not_turn_a_known_failed_leaf_into_an_unknown_legacy_group(self):
        self.results = iter([[evidence(1)], {}, [evidence(2)]])
        async with mocked(self.handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=10)
            await act(reader, 'next')
            original = await act(reader, 'next')
            self.assertIn(-3, original['errors'])
            reader = await self.reopen(api, doc=ChangedPage(2))
            view = reader.state()
            self.assertFalse(view['cache_error'])
            self.assertEqual((view['pending'], list(view['evidence']), view['used']), (-3, [1], 2))
            await act(reader, 'consent', limit=10)
            self.assertIn(2, (await act(reader, 'next'))['evidence'])
            restored = (await self.reopen(api)).state()
            self.assertEqual(restored['errors'][-3], original['errors'][-3])
            self.assertEqual((restored['used'], len(self.calls)), (3, 3))

    async def test_missing_failed_leaf_cannot_reset_its_budget_as_a_page_repair(self):
        import httpx

        def handle(req):
            self.calls.append(req)
            result = next(self.results)
            return result if isinstance(result, httpx.Response) else respond(req, result)

        async with mocked(handle) as api:
            for name, replies in [('413', [httpx.Response(413)]), ('exhausted', [{}, {}, {}])]:
                with self.subTest(name=name):
                    self.calls.clear()
                    self.results = iter([[evidence(1)], *replies])
                    content = name.encode()
                    reader = await self.reopen(api, content=content)
                    await act(reader, 'consent', limit=10)
                    await act(reader, 'next')
                    first = await act(reader, 'next')
                    for _ in replies[1:]:
                        first = await act(reader, 'retry', page=-3)
                    self.assertFalse(first['errors'][-3]['retryable'])
                    reader = await self.reopen(api, doc=MissingOnce(), content=content)
                    view = await act(reader, 'consent', limit=10)
                    self.assertEqual(list(view['evidence']), [1])
                    self.assertEqual(view['groups'][view['pending']]['pages'], [3])
                    self.assertFalse(view['errors'][2]['retryable'])
                    self.assertEqual(view['attempts'][2], len(replies))
                    for intent in ('prepare', 'retry'):
                        with self.assertRaises(ValueError):
                            await act(reader, intent, page=2, retry=True)
                    self.assertEqual((reader.state()['used'], len(self.calls)), (len(replies)+1, len(replies)+1))

    async def test_repair_rejection_is_bound_to_the_pair_not_the_page_number(self):
        import httpx

        def handle(req):
            if len(self.calls) == 1:
                self.calls.append(req)
                return httpx.Response(413)
            return self.handle(req)

        self.results = iter([[evidence(1)], [evidence(2)]])
        async with mocked(handle) as api:
            reader = await self.reopen(api, doc=MissingOnce())
            await act(reader, 'consent', limit=10)
            await act(reader, 'next')
            repair = await act(reader, 'prepare', page=2, retry=True)
            failed = await act(reader, 'retry', page=2, approval=repair['approval'])
            self.assertEqual(failed['errors'][2]['code'], 'HTTP_413')
            reader = await self.reopen(api, doc=ChangedPage(2))
            view = await act(reader, 'consent', limit=10)
            self.assertEqual((view['pending'], view['errors'], view['used']), (-3, {}, 2))
            done = await act(reader, 'next')
            self.assertEqual(done['attempts'][-3], 1)
            self.assertIn(2, done['evidence'])
            restored = (await self.reopen(api)).state()
            self.assertEqual(restored['errors'][-3]['code'], 'HTTP_413')
            self.assertFalse(restored['errors'][-3]['retryable'])
            self.assertEqual((restored['used'], len(self.calls)), (3, 3))

    async def test_failed_page_repair_cannot_become_fresh_analysis_after_reopen(self):
        import httpx

        def handle(req):
            self.calls.append(req)
            result = next(self.results)
            return result if isinstance(result, httpx.Response) else respond(req, result)

        async with mocked(handle) as api:
            cases = [('413', [httpx.Response(413)]), ('exhausted', [{}, {}]), ('manual', [{}])]
            for name, replies, purged in [(n, r, p) for n, r in cases for p in (False, True)]:
                with self.subTest(name=name, purged=purged):
                    self.calls.clear()
                    content = f'{name}:{purged}'.encode()
                    if purged:
                        self.results = iter([[evidence(1)], [evidence(2)]])
                        reader = await self.reopen(api, content=content)
                        await act(reader, 'consent', limit=10)
                        await act(reader, 'next')
                        self.assertIn(2, (await act(reader, 'next'))['evidence'])
                        await act(reader, 'purge', confirm=True)
                    self.results = iter([[evidence(1)], [evidence(3)], *replies, [evidence(2)]])
                    reader = await self.reopen(api, doc=MissingOnce(), content=content)
                    await act(reader, 'consent', limit=10)
                    await act(reader, 'next')
                    await act(reader, 'next')
                    for _ in replies:
                        repair = await act(reader, 'prepare', page=2, retry=True)
                        before = await act(reader, 'retry', page=2, approval=repair['approval'])
                    self.assertEqual(before['attempts'][2], 1 + len(replies))
                    missing = await self.reopen(api, doc=MissingOnce(), content=content)
                    still_missing = await act(missing, 'consent', limit=10)
                    self.assertEqual(still_missing['errors'][2], before['errors'][2])
                    reader = await self.reopen(api, content=content)
                    view = await act(reader, 'consent', limit=before['used'])
                    self.assertEqual(sorted(view['evidence']), [1, 3])
                    self.assertIsNone(view['pending'])
                    self.assertEqual(view['attempts'][-3], before['attempts'][2])
                    self.assertEqual(view['errors'][-3]['code'], before['errors'][2]['code'])
                    self.assertEqual(view['errors'][-3]['retryable'], name == 'manual')
                    with self.assertRaises(ValueError):
                        await act(reader, 'next', page=-3, allow=True)
                    with self.assertRaises(ValueError):
                        await act(reader, 'retry', page=-3, allow=name != 'manual')
                    self.assertEqual((reader.state()['used'], len(self.calls)), (before['used'], before['used']))
                    if name == 'manual':
                        done = await act(reader, 'retry', page=-3, allow=True)
                        self.assertEqual(sorted(done['evidence']), [1, 2, 3])
                        self.assertEqual((done['used'], len(self.calls)), (before['used'] + 1,) * 2)
                        reopened = (await self.reopen(api, content=content)).state()
                        self.assertEqual((reopened['attempts'][-3], reopened['errors']), (3, {}))

    async def test_third_attempt_success_then_purge_cannot_renew_repair_retries(self):
        self.results = iter([[evidence(1)], {}, {}, [evidence(2)], {}])
        async with mocked(self.handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=10)
            await act(reader, 'next')
            await act(reader, 'next')
            for _ in range(2):
                done = await act(reader, 'retry', page=-3)
            self.assertEqual(done['attempts'][-3], 3)
            self.assertIn(2, done['evidence'])
            await act(reader, 'purge', confirm=True)

            missing = await self.reopen(api, doc=MissingOnce())
            await act(missing, 'consent', limit=10)
            repair = await act(missing, 'prepare', page=2, retry=True)
            self.assertNotIn('approval', repair)
            failed = await act(missing, 'retry', page=2)
            self.assertEqual((failed['used'], len(self.calls)), (4, 4))
            complete = (await self.reopen(api)).state()
            self.assertEqual(complete['attempts'][-3], 3)
            self.assertFalse(complete['errors'][-3]['retryable'])
            missing = await self.reopen(api, doc=MissingOnce())
            restored = await act(missing, 'consent', limit=10)
            for intent in ('prepare', 'retry'):
                with self.assertRaises(ValueError):
                    await act(missing, intent, page=2, retry=True)
            self.assertEqual((missing.state()['used'], len(self.calls)), (4, 4))
            for view in (failed, restored):
                self.assertEqual(view['attempts'][2], 3)
                self.assertFalse(view['errors'][2]['retryable'])

    async def test_purged_single_page_whole_keeps_its_attempts_during_repair(self):
        self.results = iter([{}, {}, [evidence(2)], {}])
        async with mocked(self.handle) as api:
            reader = await self.reopen(api, doc=OnlyTwo())
            await act(reader, 'consent', limit=10)
            await act(reader, 'next')
            await act(reader, 'retry', page=-1)
            done = await act(reader, 'retry', page=-1)
            self.assertEqual((done['attempts'][-1], done['overview']['pages']), (3, [2]))
            await act(reader, 'purge', confirm=True)

            reader = await self.reopen(api, doc=MissingOnce())
            await act(reader, 'consent', limit=10)
            repair = await act(reader, 'prepare', page=2, retry=True)
            self.assertNotIn('approval', repair)
            failed = await act(reader, 'retry', page=2)
            reader = await self.reopen(api, doc=MissingOnce())
            restored = await act(reader, 'consent', limit=10)
            for intent in ('prepare', 'retry'):
                with self.assertRaises(ValueError):
                    await act(reader, intent, page=2, retry=True)
            self.assertEqual((reader.state()['used'], len(self.calls)), (3, 3))
            for view in (failed, restored):
                self.assertEqual(view['attempts'][2], 3)
                self.assertFalse(view['errors'][2]['retryable'])

    async def test_verified_whole_count_allows_exactly_one_last_manual_repair(self):
        from paperstep.cache import Cache, digest
        from paperstep.issues import Issue, failure

        old = failure(Issue('INTERRUPTED', '中斷', '請核對用量'), '分析')
        async with mocked(self.handle) as api:
            key = digest([[-1, 3], [(2, digest(await Sample().pair(2)))]])
            cache = Cache(self.folder, b'paper', [str(api.base_url), 'mock', 1, 1])
            cache.records.update({key: [2, None], 'page:2': [1, old]})
            cache.used = 3
            cache.save()
            self.results = iter([{}])
            reader = await self.reopen(api, doc=MissingOnce())
            await act(reader, 'consent', limit=3)
            repair = await act(reader, 'prepare', page=2, retry=True)
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=2, allow=True)
            self.assertFalse(self.calls)
            view = await act(reader, 'retry', page=2, approval=repair['approval'], allow=True)
            self.assertEqual((view['attempts'][2], view['used'], len(self.calls)), (3, 4, 1))
            self.assertFalse(view['errors'][2]['retryable'])
            reader = await self.reopen(api, doc=MissingOnce())
            await act(reader, 'consent', limit=10)
            with self.assertRaises(ValueError):
                await act(reader, 'prepare', page=2, retry=True)
            self.assertEqual((reader.state()['used'], len(self.calls)), (4, 1))
            # The old unscoped failure still applies to a different pair, but the new failure does not.
            changed = (await self.reopen(api, doc=ChangedPage(2))).state()
            self.assertEqual((changed['attempts'][-3], changed['errors'][-3]['code']), (1, 'INTERRUPTED'))
            self.assertTrue(changed['errors'][-3]['retryable'])

    async def test_old_repair_conflict_is_checked_against_the_recovered_pair_before_approval(self):
        from paperstep.cache import Cache, digest
        from paperstep.issues import Issue, failure
        from tests.test_reader import whole

        old = failure(Issue('INTERRUPTED', '中斷', '請核對用量'), '分析', attempts=2)
        async with mocked(self.handle) as api:
            leaf, paper = [0, [], []], [-1, 3]
            for inputs, changed, count in ((leaf, False, 2), (leaf, True, 2), (paper, False, 1), (paper, True, 2)):
                with self.subTest(inputs=inputs, changed=changed, count=count):
                    doc = ChangedPage(2) if changed else Sample()
                    key = digest([inputs, [(2, digest(await doc.pair(2)))]])
                    content = str((inputs, changed)).encode()
                    cache = Cache(self.folder, content, [str(api.base_url), 'mock', 1, 1])
                    cache.records.update({key: [3, None], 'page:2': [count, old]})
                    cache.used = 5
                    cache.save()
                    self.calls.clear()
                    self.results = iter([lambda req: whole(req, [evidence(2)])['pages'][0]['note']])
                    missing = await self.reopen(api, doc=MissingOnce(), content=content)
                    await act(missing, 'consent', limit=5)
                    repair = await act(missing, 'prepare', page=2, retry=True)
                    self.assertEqual('approval' in repair, changed)
                    done = await act(missing, 'retry', page=2, approval=repair.get('approval'), allow=True)
                    self.assertEqual((done['used'], len(self.calls)), (6, 1) if changed else (5, 0))
                    self.assertEqual(done['attempts'][2], 3)
                    if changed:
                        self.assertIn(2, done['evidence'])
                    else:
                        self.assertFalse(done['errors'][2]['retryable'])
                        self.assertEqual(done['errors'][2]['code'], old['code'])
                        reopened = await self.reopen(api, doc=MissingOnce(), content=content)
                        view = await act(reopened, 'consent', limit=5)
                        self.assertFalse(view['errors'][2]['retryable'])
                        self.assertEqual((view['attempts'][2], view['used']), (3, 5))

    async def test_failed_repair_does_not_invalidate_verified_analysis(self):
        import httpx

        def handle(req):
            if len(self.calls) == 3:
                self.calls.append(req)
                return httpx.Response(413)
            return self.handle(req)

        async with mocked(handle) as api:
            reader = await self.reopen(api)
            await act(reader, 'consent', limit=10)
            for _ in range(3):
                before = await act(reader, 'next')
            missing = await self.reopen(api, doc=MissingOnce())
            await act(missing, 'consent', limit=10)
            repair = await act(missing, 'prepare', page=2, retry=True)
            failed = await act(missing, 'retry', page=2, approval=repair['approval'])
            self.assertEqual(failed['errors'][2]['code'], 'HTTP_413')
            restored = (await self.reopen(api)).state()
            for field in ('attempts', 'errors', 'pending', 'evidence'):
                self.assertEqual(restored[field], before[field])
            self.assertEqual((restored['used'], len(self.calls)), (4, 4))

    async def test_uncached_page_keeps_stricter_error_and_larger_count_from_either_key(self):
        from paperstep.cache import Cache, digest
        from paperstep.issues import Issue, failure

        blocked = failure(Issue('HTTP_413', '超限', '不可重送', retryable=False), '分析')
        retryable = failure(Issue('INTERRUPTED', '中斷', '請核對用量'), '分析')
        leaf = digest([[0, [], []], [(2, digest(await Sample().pair(2)))]])
        async with mocked(self.handle) as api:
            cases = [(blocked, [2, None]), (blocked, [2, retryable]), (retryable, [3, None])]
            for i, (error, other) in enumerate(cases):
                for strict, weak in ((leaf, 'page:2'), ('page:2', leaf)):
                    with self.subTest(i=i, strict=strict):
                        content = f'{i}:{strict}'.encode()
                        cache = Cache(self.folder, content, [str(api.base_url), 'mock', 1, 1])
                        cache.records.update({strict: [1, error], weak: other})
                        cache.used = 4
                        cache.save()
                        reader = await self.reopen(api, content=content)
                        view = await act(reader, 'consent', limit=10)
                        self.assertEqual(view['errors'][-3]['code'], error['code'])
                        self.assertFalse(view['errors'][-3]['retryable'])
                        self.assertEqual(view['attempts'][-3], other[0])
                        for page in (-3, 2):
                            with self.assertRaises(ValueError):
                                await act(reader, 'retry', page=page)
                        self.assertEqual((reader.state()['used'], self.calls), (4, []))

    async def test_legacy_group_keeps_stricter_leaf_rejection_and_larger_count(self):
        from paperstep.cache import Cache, digest
        from paperstep.issues import Issue, failure

        signatures = [(p, digest(await Sample().pair(p))) for p in (1, 2)]
        leaf = digest([[0, [], []], signatures[:1]])
        group = digest([[0, [], []], signatures])
        blocked = failure(Issue('HTTP_413', '超限', '不可重送', retryable=False), '分析')
        retryable = failure(Issue('INTERRUPTED', '中斷', '請核對用量'), '合讀', attempts=2)
        async with mocked(self.handle) as api:
            cache = Cache(self.folder, b'paper', [str(api.base_url), 'mock', 1, 1])
            cache.records.update({leaf: [1, blocked], group: [2, retryable]})
            cache.used = 3
            cache.save()
            reader = await self.reopen(api)
            view = await act(reader, 'consent', limit=10)
            self.assertEqual(view['attempts'][-2], 2)
            self.assertEqual(view['errors'][-2]['code'], 'HTTP_413')
            self.assertFalse(view['errors'][-2]['retryable'])
            self.assertTrue(view['errors'][-3]['retryable'])
            with self.assertRaises(ValueError):
                await act(reader, 'retry', page=-2)
            self.assertEqual((reader.state()['used'], self.calls), (3, []))

    async def test_whole_leaf_and_repair_share_the_strictest_record(self):
        from paperstep.cache import Cache, digest
        from paperstep.issues import Issue, failure

        pair = [(2, digest(await Sample().pair(2)))]
        whole, leaf = digest([[-1, 3], pair]), digest([[0, [], []], pair])
        blocked = failure(Issue('HTTP_413', '超限', '不可重送', retryable=False), '分析')
        retryable = failure(Issue('INTERRUPTED', '中斷', '請核對用量'), '分析')
        async with mocked(self.handle) as api:
            for i, strict in enumerate((leaf, whole, 'page:2', None)):
                with self.subTest(strict=strict):
                    content = str(i).encode()
                    cache = Cache(self.folder, content, [str(api.base_url), 'mock', 1, 1])
                    cache.records.update({whole: [2, retryable], leaf: [1, retryable], 'page:2': [1, retryable]})
                    if strict:
                        cache.records[strict][1] = blocked
                    cache.used = 4
                    cache.save()
                    reader = await self.reopen(api, content=content)
                    view = await act(reader, 'consent', limit=10)
                    self.assertEqual(view['attempts'][-3], 2)
                    if strict:
                        self.assertEqual(view['errors'][-3]['code'], 'HTTP_413')
                        with self.assertRaises(ValueError):
                            await act(reader, 'retry', page=-3)
                        self.assertFalse(self.calls)
                    else:
                        self.results = iter([[evidence(2)]])
                        done = await act(reader, 'retry', page=-3)
                        self.assertIn(2, done['evidence'])
                        await act(reader, 'purge', confirm=True)
                        view = (await self.reopen(api, content=content)).state()
                        self.assertEqual(view['attempts'][-3], 3)
                        self.assertFalse(view['errors'][-3]['retryable'])
                        self.assertEqual((view['used'], len(self.calls)), (5, 1))

    async def test_cached_group_identity_is_independent_of_current_root_gaps(self):
        from paperstep.cache import Cache, digest

        class Missing(Sample):
            async def pair(self, n):
                if n == absent:
                    raise TimeoutError
                return await super().pair(n)

        async with mocked(self.handle) as api:
            for pages, gaps, absent in [([1, 3], [2], 2), ([1, 2], [], 3), ([1, 3], [2], None)]:
                with self.subTest(pages=pages, absent=absent):
                    content = str(absent).encode()
                    cache = Cache(self.folder, content, [str(api.base_url), 'mock', 1, 1])
                    signatures = [(p, digest(await Sample().pair(p))) for p in pages]
                    notes = {str(p): evidence(p) for p in pages}
                    overview = dict(pages=pages, gaps=gaps, note_gaps=[], visuals=[], omitted=0,
                                    missing_core=False, question=None, method=None, result=None,
                                    difficulty=None, limits=None, critique=None)
                    cache.used = 1
                    cache.save(digest([[0, gaps, []], signatures]), dict(overview=overview, notes=notes, errors={}))
                    reader = await self.reopen(api, doc=Missing(), content=content)
                    view = await act(reader, 'consent', limit=10)
                    self.assertEqual(list(view['evidence']), pages)
                    self.assertEqual(view['overview']['gaps'], [absent or 2])
                    self.assertEqual(view['pending'], 0)
                    self.assertEqual((view['used'], self.calls), (1, []))
                    if not absent:
                        self.assertTrue(view['errors'][2]['retryable'])
                        self.assertIn('approval', await act(reader, 'prepare', page=2, retry=True))

    async def cache_group_with_gap(self, api):
        from paperstep.cache import Cache, digest

        cache = Cache(self.folder, b'paper', [str(api.base_url), 'mock', 1, 1])
        signatures = [(p, digest(await Sample().pair(p))) for p in (1, 3)]
        overview = dict(pages=[1, 3], gaps=[2], note_gaps=[], visuals=[], omitted=0,
                        missing_core=False, question=None, method=None, result=None,
                        difficulty=None, limits=None, critique=None)
        cache.used = 1
        cache.save(digest([[0, [2], []], signatures]), dict(overview=overview,
                   notes={'1': evidence(1), '3': evidence(3)}, errors={}))
        return cache

    async def test_disjoint_cached_group_and_later_single_page_only_need_a_text_merge(self):
        def in_pdf_order(req):
            result = merged(req)
            result['pages'].sort()
            return result

        self.results = iter([[evidence(2)], in_pdf_order])
        async with mocked(self.handle) as api:
            await self.cache_group_with_gap(api)
            reader = await self.reopen(api, doc=OnlyTwo())
            await act(reader, 'consent', limit=10)
            self.assertEqual(list((await act(reader, 'next'))['evidence']), [2])
            reader = await self.reopen(api)
            view = await act(reader, 'consent', limit=10)
            self.assertEqual(sorted(view['evidence']), [1, 2, 3])
            self.assertEqual((view['estimate']['hits'], view['used']), (2, 2))
            self.assertEqual(view['groups'][view['pending']]['pages'], [1, 2, 3])
            view = await act(reader, 'next')
            self.assertEqual((view['pending'], view['overview']['gaps']), (0, []))
            self.assertIsInstance(self.calls[-1], str)
            restored = (await self.reopen(api)).state()
            self.assertEqual((restored['pending'], restored['used'], len(self.calls)), (0, 3, 2))

    async def test_legacy_gap_cannot_turn_a_failed_leaf_into_a_new_repair(self):
        from paperstep.cache import digest
        from paperstep.issues import Issue, failure

        async with mocked(self.handle) as api:
            cache = await self.cache_group_with_gap(api)
            cache.used = 2
            issue = Issue('HTTP_413', '單頁超限', '不可重試', retryable=False)
            second = digest([[0, [], []], [(2, digest(await Sample().pair(2)))]])
            cache.records[second] = [1, failure(issue, '逐頁分析')]
            cache.save()
            reader = await self.reopen(api)
            view = await act(reader, 'consent', limit=10)
            self.assertEqual(sorted(view['evidence']), [1, 3])
            self.assertIsNone(view['pending'])
            self.assertFalse(any(error['retryable'] for error in view['errors'].values()))
            with self.assertRaises(ValueError):
                await act(reader, 'prepare', page=2, retry=True)
            self.assertFalse(self.calls)

    async def test_legacy_failures_require_manual_single_page_retry_with_prior_budget(self):
        from paperstep.cache import Cache, digest
        from paperstep.issues import Issue, failure

        async with mocked(self.handle) as api:
            signatures = [(p, digest(await Sample().pair(p))) for p in (1, 2, 3)]
            for mode, code, count in [('whole', 'HTTP_401', 1), ('group', 'HTTP_403', 2),
                                      ('group', 'INTERRUPTED', 1), ('whole', 'MODEL_RESPONSE', 3),
                                      ('group', 'HTTP_413', 3)]:
                with self.subTest(mode=mode, code=code):
                    self.calls.clear()
                    content = code.encode()
                    cache = Cache(self.folder, content, [str(api.base_url), 'mock', 1, 1])
                    issue = Issue(code, '測試', '請確認', retryable=code == 'INTERRUPTED')
                    key = digest([[-1, 3] if mode == 'whole' else [0, [], []], signatures])
                    cache.records[key] = [count, failure(issue, '合讀', attempts=count)]
                    cache.used = count
                    cache.save()
                    reader = await self.reopen(api, content=content)
                    view = await act(reader, 'consent', limit=count)
                    self.assertIsNone(view['pending'])
                    self.assertEqual(view['estimate']['remaining_max'], 0)
                    for n in (-2, -3, -4):
                        self.assertEqual(view['attempts'][n], count)
                        self.assertEqual(view['errors'][n]['code'], code)
                        self.assertEqual(view['errors'][n]['retryable'], count < 3)
                    with self.assertRaises(ValueError):
                        await act(reader, 'next', page=-2, allow=True)
                    with self.assertRaises(ValueError):
                        await act(reader, 'retry', page=-2)
                    self.assertEqual(self.calls, [])
                    if count == 3:
                        with self.assertRaises(ValueError):
                            await act(reader, 'retry', page=-2, allow=True)
                        continue
                    self.results = iter([[evidence(1)]])
                    view = await act(reader, 'retry', page=-2, allow=True)
                    self.assertEqual((view['used'], len(self.calls), len(self.calls[0])), (count + 1, 1, 2))
                    reader = await self.reopen(api, content=content)
                    view = reader.state()
                    self.assertEqual(list(view['evidence']), [1])
                    self.assertEqual(view['attempts'][-2], count + 1)
                    self.assertEqual(view['attempts'][-3], count)
                    self.assertIsNone(view['pending'])

    async def test_unresolved_legacy_failures_cannot_become_new_work_after_coverage_changes(self):
        from paperstep.cache import Cache, digest
        from paperstep.issues import Issue, failure

        async with mocked(self.handle) as api:
            for pages, gaps, doc in [([1, 3], [2], Sample()), ([1, 2], [], MissingOnce())]:
                for code, count in [('HTTP_401', 1), ('HTTP_403', 2), ('INTERRUPTED', 1), ('MODEL_RESPONSE', 3)]:
                    with self.subTest(pages=pages, code=code):
                        content = str((pages, code)).encode()
                        cache = Cache(self.folder, content, [str(api.base_url), 'mock', 1, 1])
                        signatures = [(p, digest(await Sample().pair(p))) for p in pages]
                        issue = Issue(code, '舊工作', '請核對')
                        cache.used = count
                        cache.records[digest([[0, gaps, []], signatures])] = [count, failure(issue, '合讀', attempts=count)]
                        cache.save()
                        reader = await self.reopen(api, content=content, doc=type(doc)())
                        view = reader.state()
                        self.assertIsNone(view['pending'])
                        self.assertEqual((view['used'], view['estimate']['remaining_max']), (count, 0))
                        self.assertTrue(view['cache_error'])
                        with self.assertRaises(ValueError):
                            await act(reader, 'consent', limit=10)
                        self.assertFalse(self.calls)

    async def test_legacy_oversized_whole_still_allows_pages_when_a_trailing_gap_recovers(self):
        from paperstep.cache import Cache, digest

        async with mocked(self.handle) as api:
            cache = Cache(self.folder, b'paper', [str(api.base_url), 'mock', 1, 1])
            signatures = [(p, digest(await Sample().pair(p))) for p in (1, 2)]
            cache.used = 2
            cache.records[digest([[-1, 3], signatures])] = [2, dict(code='HTTP_413', retryable=False)]
            cache.save()
            reader = await self.reopen(api)
            view = await act(reader, 'consent', limit=2)
            self.assertTrue(view['needs_allow'])
            self.assertEqual(view['groups'][view['pending']]['pages'], [1])
            with self.assertRaises(ValueError):
                await act(reader, 'next')
            view = await act(reader, 'next', allow=True)
            self.assertEqual((view['used'], len(self.calls), len(self.calls[0])), (3, 1, 2))

    async def test_legacy_completed_whole_and_map_remain_read_only_hits(self):
        from paperstep.cache import Cache, digest

        async with mocked(self.handle) as api:
            doc = Sample()
            cache = Cache(self.folder, b'paper', [str(api.base_url), 'mock', 1, 1])
            signatures = [(p, digest(await doc.pair(p))) for p in (1, 2, 3)]
            notes = {str(p): evidence(p) for p in (1, 2, 3)}
            claim = dict(text='已核對', citations=[dict(page=p, quote=notes[str(p)]['quotes'][0]) for p in (1, 3)])
            overview = dict(pages=[1, 2, 3], gaps=[], note_gaps=[], visuals=[], omitted=0,
                            missing_core=False, question=claim, method=claim, result=claim,
                            difficulty=None, limits=None, critique=None)
            cache.used = 2
            cache.save(digest([[-1, 3], signatures]), dict(overview=overview, notes=notes, errors={}))
            cache.save(digest([['map', overview, notes], signatures]), paths([1]))
            reader = await self.reopen(api)
            view = reader.state()
            self.assertEqual((view['used'], view['estimate']['hits'], view['pending_lesson']), (2, 2, 1))
            self.assertEqual(view['overview'], overview)
            self.assertFalse(view['consented'])
            self.assertFalse(self.calls)

    async def test_legacy_413_and_partial_groups_resume_only_unread_pages(self):
        import httpx
        from paperstep.cache import Cache, digest
        from tests.test_reader import chapter_response

        class Fifteen(Sample):
            count = 15

        def handle(req):
            body = json.loads(req.content)['messages'][1]['content']
            self.calls.append([json.loads(item['text'])['page'] for item in body[::2]] if isinstance(body, list) else [])
            return respond(req, chapter_response(req))

        async with mocked(handle) as api:
            for last in (12, 1):
                with self.subTest(last=last):
                    self.calls.clear()
                    doc = Fifteen()
                    content = str(last).encode()
                    cache = Cache(self.folder, content, [str(api.base_url), 'mock', 1, 1])
                    signatures = {p: digest(await doc.pair(p)) for p in range(1, 16)}
                    def legacy_key(pages):
                        return digest([[0, [], []], [(p, signatures[p]) for p in pages]])
                    cache.records[legacy_key(range(2, 10))] = [1, dict(code='HTTP_413', retryable=False)]
                    leaves = [[1]] if last == 1 else [[1], [2, 3], [4, 5], [6, 7, 8, 9], [10, 11, 12]]
                    cache.used = len(leaves) + 1
                    for pages in leaves:
                        notes = {str(p): evidence((p-1) % 3 + 1) for p in pages}
                        gaps = [p for p in pages if p in (4, 5)]
                        for p in gaps:
                            notes[str(p)]['omitted'] = 1
                        overview = dict(pages=pages, gaps=gaps, note_gaps=gaps, visuals=[], omitted=0,
                                        missing_core=True, question=None, method=None, result=None,
                                        difficulty=None, limits=None, critique=None)
                        cache.save(legacy_key(pages), dict(overview=overview, notes=notes, errors={}))
                    reader = await self.reopen(api, doc=doc, content=content)
                    view = reader.state()
                    self.assertEqual(list(view['evidence']), list(range(1, last+1)))
                    self.assertFalse(view['consented'])
                    self.assertEqual(view['used'], cache.used)
                    self.assertEqual(view['groups'][view['pending']]['pages'], [last+1])
                    self.assertFalse(self.calls)
                    with self.assertRaises(ValueError):
                        await act(reader, 'next')
                    await act(reader, 'consent', limit=cache.used)
                    with self.assertRaises(ValueError):
                        await act(reader, 'next')
                    view = await act(reader, 'next', allow=True)
                    self.assertEqual(view['used'], cache.used+1)
                    reader = await self.reopen(api, doc=doc, content=content)
                    view = await act(reader, 'consent', limit=50)
                    while view['pending']:
                        view = await act(reader, 'next')
                    merges = len(leaves) + 15 - last - 1
                    self.assertEqual(self.calls, [[p] for p in range(last+1, 16)] + [[]]*merges)
                    self.assertEqual(view['pending'], 0)
                    self.assertEqual(view['overview']['pages'], list(range(1, 16)))
                    self.assertEqual(view['overview']['note_gaps'], [4, 5] if last == 12 else [])
                    self.assertEqual(view['used'], cache.used + len(self.calls))
                    restored = (await self.reopen(api, doc=doc, content=content)).state()
                    self.assertEqual(restored['overview'], view['overview'])
                    self.assertEqual(restored['pending'], 0)

    async def test_single_page_413_stops_without_split_or_resend(self):
        import httpx
        def handle(req):
            content = json.loads(req.content)['messages'][1]['content']
            self.calls.append([json.loads(part['text'])['page'] for part in content[::2]])
            return httpx.Response(413)
        async with mocked(handle) as api:
            reader = await self.reopen(api)
            view = await act(reader, 'consent', limit=10)
            first = view['pending']
            await act(reader, 'prepare', page=first)
            view = await act(reader, 'batch', page=first)
            self.assertTrue(view['stopped'])
            self.assertIn('單頁', view['errors'][first]['action'])
            self.assertIn('停止', view['errors'][first]['action'])
            for intent in ('split', 'retry', 'next'):
                with self.assertRaises(ValueError):
                    await act(reader, intent, page=first, confirm=True)
            reader = await self.reopen(api)
            self.assertEqual(reader.state()['errors'], view['errors'])
            self.assertEqual(self.calls, [[1]])

    async def test_exhausted_group_blocks_only_dependent_work_in_estimate(self):
        from unittest.mock import patch

        self.results = iter([{}, {}, {}, [evidence(2)], [evidence(3)]])
        with patch.object(Reader, 'MAX_IMAGES', 2):
            async with mocked(self.handle) as api:
                reader = await self.reopen(api)
                await act(reader, 'consent', limit=50)
                first = reader.state()['pending']
                await act(reader, 'next')
                await act(reader, 'retry', page=first)
                remaining = await act(reader, 'retry', page=first)
                self.assertFalse(remaining['errors'][first]['retryable'])
                await act(reader, 'next')
                done = await act(reader, 'next')
                self.assertEqual(list(done['evidence']), [2, 3])
                view = (await self.reopen(api)).state()
                self.assertIsNone(view['pending'])
                self.assertEqual(view['used'], 5)
                for state, expected in ((view, 0), (done, 0), (remaining, 2)):
                    estimate = state['estimate']
                    self.assertEqual((estimate['remaining_min'], estimate['remaining_max']), (expected, expected))

    async def test_sibling_merge_and_verified_lesson_survive_repair_and_restart(self):
        from tests.test_reader import chapter_response, whole
        class Four(Sample):
            count = 4
        def handle(req):
            content = json.loads(req.content)['messages'][1]['content']
            self.calls.append(content)
            if isinstance(content, str) and 'groups' in json.loads(content):
                return respond(req, chapter_response(req))
            if isinstance(content, str):
                return respond(req, paths([1]))
            if 'sources' in json.loads(content[0]['text']):
                return respond(req, lesson(1))
            page = json.loads(content[0]['text'])['page']
            if page == 2 and len(self.calls) > 7:
                return respond(req, whole(req, [evidence(2)])['pages'][0]['note'])
            return respond(req, [evidence(3 if page == 3 else 1)])
        from unittest.mock import patch
        with patch.object(Reader, 'MAX_IMAGES', 1):
            async with mocked(handle) as api:
                reader = await self.reopen(api, doc=Four())
                await act(reader, 'consent', limit=50)
                for _ in range(8):
                    await act(reader, 'next')
                done = await act(reader, 'lesson', step=1)
                self.assertEqual(done['lessons'][1], lesson(1)['lesson'])
                self.assertEqual(done['overview']['note_gaps'], [2])
                reader = await self.reopen(api, doc=Four())
                self.assertEqual(reader.state()['estimate']['hits'], 9)
                await act(reader, 'consent', limit=50)
                after = await act(reader, 'retry', page=2, paused=True)
                self.assertEqual(after['used'], 10)
                self.assertEqual(after['pending'], -6)
                self.assertEqual(after['groups'][-7], done['groups'][-7])
                self.assertIsNone(after['paths'])
                self.assertIsNone(after['overview'])
                reader = await self.reopen(api, doc=Four())
                view = await act(reader, 'consent', limit=50)
                for n in (-6, -8, 0):
                    self.assertEqual(view['pending'], n)
                    view = await act(reader, 'next')
                self.assertEqual(view['overview']['note_gaps'], [])
                self.assertFalse(view['lessons'], 'overview changed: cached lesson must not be reused')
                self.assertEqual(len(self.calls), 13)

    async def test_repair_reuses_only_unchanged_concepts_even_when_renumbered(self):
        from tests.test_reader import whole
        class MissingLast(Sample):
            missing = True

            async def pair(self, n):
                if self.missing and n == 3:
                    self.missing = False
                    raise TimeoutError
                return await super().pair(n)

        plan = paths([1, 2])
        plan['steps'].reverse()
        plan['steps'][0]['hurdle'] = '新障礙'
        self.results = iter([*sequential([evidence(1), evidence(2)]), paths([1, 2]), lesson(1), lesson(2), plan])
        def handle(req):
            if len(self.calls) == 6:
                self.calls.append('repair')
                return respond(req, whole(req, [evidence(3)])['pages'][0]['note'])
            return self.handle(req)
        async with mocked(handle) as api:
            reader = await self.reopen(api, doc=MissingLast())
            await act(reader, 'consent', limit=20)
            for _ in range(4):
                await act(reader, 'next')
            await act(reader, 'lesson', step=1)
            await act(reader, 'lesson', step=2)
            repair = await act(reader, 'prepare', page=3, retry=True)
            await act(reader, 'retry', page=3, approval=repair['approval'])
            view = await act(reader, 'next')
            self.assertEqual(view['lessons'], {2: lesson(1)['lesson']})
            self.assertEqual(view['pending_lesson'], 1)
            self.assertEqual(view['used'], 8)

    async def test_http_restart_purge_during_billed_work_blocks_late_writes(self):
        import asyncio
        import httpx
        import re
        from app import service
        from tests.synthetic import pdf
        started, release = asyncio.Event(), asyncio.Event()
        async def handle(req):
            result = self.handle(req)
            if len(self.calls) == 2:
                started.set()
                await asyncio.wait_for(release.wait(), 5)
            return result
        for cycle in range(3):
            async with (mocked(handle) as api, service(api, 'mock', cache_dir=self.folder) as link,
                        httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
                token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', (await browser.get('/')).text)[1]
                browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
                raw = (await browser.post('/upload', content=pdf)).json()
                view = (await browser.post('/preflight', json=dict(revision=raw['revision']))).json()
                self.assertFalse(view['consented'])
                self.assertEqual((view['used'], len(self.calls)), (cycle, cycle))
                self.assertEqual(view['estimate']['hits'], int(cycle == 1))
                args = dict(revision=view['revision'], page=view['pending'])
                self.assertEqual((await browser.post('/next', json=args)).status_code, 400)
                if cycle == 2:
                    self.assertFalse(view['evidence'])
                    self.assertEqual(view['pending'], -2)
                    break
                if cycle:
                    self.assertEqual(view['pending'], -3)
                    self.assertEqual((await browser.post('/image', json=dict(args, page=2))).status_code, 200)
                view = (await browser.post('/consent', json=dict(revision=view['revision'], limit=1))).json()
                args['revision'] = view['revision']
                if not cycle:
                    self.assertEqual((await browser.post('/next', json=args)).status_code, 200)
                    continue
                self.assertTrue(view['needs_allow'])
                self.assertEqual((await browser.post('/next', json=args)).status_code, 400)
                send = asyncio.create_task(browser.post('/next', json=dict(args, allow=True)))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    self.assertEqual((await browser.post('/purge', json=args)).status_code, 400)
                    cleared = await browser.post('/purge', json=dict(args, confirm=True))
                    self.assertEqual(cleared.status_code, 200)
                    self.assertTrue(cleared.json()['purged'])
                    image = await browser.post('/image', json=dict(page=1, revision=cleared.json()['revision']))
                    self.assertEqual(image.status_code, 400)
                finally:
                    release.set()
                    late = await send
                self.assertNotIn('evidence', late.text)
                self.assertIsNone((await browser.post('/state')).json())
                self.assertEqual((await browser.post('/next', json=dict(args, allow=True))).status_code, 400)

    async def test_failed_charge_save_restores_records_before_purge(self):
        async with mocked(self.handle) as api:
            for mode in ('charge', 'next'):
                with self.subTest(mode=mode):
                    content = mode.encode()
                    reader = await self.reopen(api, doc=Single(), content=content)
                    await act(reader, 'consent', limit=5)
                    original_save = reader.cache.save

                    def fail_non_purge(work=None, result=None, *, purge=False):
                        if not purge:
                            raise OSError('disk full')
                        return original_save(work, result, purge=purge)

                    reader.cache.save = fail_non_purge
                    if mode == 'charge':
                        reader.attempts[-1] = 1
                        with self.assertRaises(ValueError):
                            reader._charge(False, -1)
                        self.assertEqual(reader.cache.used, 0)
                        self.assertTrue(reader.state()['cache_error'])
                    else:
                        view = await act(reader, 'next')
                        self.assertTrue(view['cache_error'])
                        self.assertEqual(view['used'], 0)
                    self.assertEqual(reader.records, {})
                    self.assertEqual(self.calls, [])
                    await act(reader, 'purge', confirm=True)
                    reopened = await self.reopen(api, doc=Single(), content=content)
                    state = reopened.state()
                    self.assertEqual((state['used'], state['pending'], state['errors'], reopened.records),
                                     (0, -1, {}, {}))

    async def test_model_switch_isolates_failure_records_with_or_without_purge(self):
        import httpx
        from tests.test_check_api import reply

        def handle(req):
            self.calls.append(req)
            result = next(self.results)
            return result if isinstance(result, httpx.Response) else respond(req, result)

        async with mocked(handle) as api:
            for purged in (False, True):
                with self.subTest(purged=purged):
                    self.calls.clear()
                    content = f'switch:{purged}'.encode()
                    self.results = iter([httpx.Response(502), reply('not json'), httpx.Response(413), [evidence(1)]])
                    reader = await self.reopen(api, model='old-model', content=content)
                    await act(reader, 'consent', limit=10)
                    first = await act(reader, 'next')
                    self.assertEqual(first['errors'][-2]['code'], 'HTTP_502')
                    second = await act(reader, 'retry', page=-2)
                    self.assertEqual(second['errors'][-2]['code'], 'MODEL_JSON')
                    third = await act(reader, 'retry', page=-2)
                    self.assertEqual(third['errors'][-2]['code'], 'HTTP_413')
                    self.assertEqual((third['attempts'][-2], third['used']), (3, 3))
                    self.assertFalse(third['errors'][-2]['retryable'])
                    old_records = {k: v.copy() for k, v in reader.records.items()}
                    if purged:
                        await act(reader, 'purge', confirm=True)

                    switched = await self.reopen(api, model='new-model', content=content)
                    view = switched.state()
                    self.assertEqual((view['errors'], view['attempts'], view['pending'], view['used'], switched.records),
                                     ({}, {}, -2, 3, {}))
                    await act(switched, 'consent', limit=10)
                    done = await act(switched, 'next')
                    self.assertIn(1, done['evidence'])
                    self.assertEqual((done['used'], len(self.calls)), (4, 4))

                    reopened_old = await self.reopen(api, model='old-model', content=content)
                    old_view = reopened_old.state()
                    self.assertEqual(reopened_old.records, old_records)
                    self.assertEqual((old_view['attempts'][-2], old_view['errors'][-2]['code'], old_view['used']),
                                     (3, 'HTTP_413', 4))
                    self.assertFalse(old_view['errors'][-2]['retryable'])

    async def test_legacy_account_records_are_not_inherited_by_new_model(self):
        from contextlib import closing
        from hashlib import sha256
        import sqlite3
        from paperstep.cache import digest
        from paperstep.issues import Issue, failure

        content = b'legacy-paper'
        path = self.folder / (sha256(content).hexdigest() + '.sqlite3')
        leaf = digest([[0, [], []], [(1, digest(await Sample().pair(1)))]])
        legacy_error = failure(Issue('HTTP_502', '閘道錯誤', '稍後重試'), '分析', attempts=3)
        legacy_records = {leaf: [3, legacy_error], 'page:1': [3, legacy_error]}
        data = json.dumps([4, legacy_records], ensure_ascii=False)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE account (id INTEGER PRIMARY KEY, owner TEXT, data TEXT, checksum TEXT)')
            db.execute('CREATE TABLE results (variant TEXT, work TEXT, data TEXT, checksum TEXT, '
                       'PRIMARY KEY (variant, work))')
            db.execute('INSERT INTO account VALUES (1, ?, ?, ?)',
                       ('legacy-owner', data, digest([path.stem, data])))

        self.results = iter([[evidence(1)]])
        async with mocked(self.handle) as api:
            reader = await self.reopen(api, model='new-model', content=content)
            view = reader.state()
            self.assertFalse(view['cache_error'])
            self.assertEqual((view['used'], view['errors'], view['attempts'], view['pending'], reader.records),
                             (4, {}, {}, -2, {}))
            await act(reader, 'consent', limit=10)
            done = await act(reader, 'next')
            self.assertIn(1, done['evidence'])
            self.assertEqual((done['used'], len(self.calls)), (5, 1))

    async def test_variants_damaged_storage_blocks_sending(self):
        from contextlib import closing
        import sqlite3
        import httpx

        async with mocked(lambda req: httpx.Response(502)) as api:
            reader = await self.reopen(api, model='old-model', doc=Single())
            await act(reader, 'consent', limit=5)
            await act(reader, 'next')
            path, = self.folder.glob('*.sqlite3')
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE variants SET data='damaged'")
            damaged = await self.reopen(api, model='old-model', doc=Single())
            self.assertTrue(damaged.state()['cache_error'])
            with self.assertRaises(ValueError):
                await act(damaged, 'consent', limit=5)
