"""Loopback and consent checks. No external requests or interactive credentials."""
import asyncio
from contextlib import asynccontextmanager, nullcontext, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from app import service, settings
from tests.synthetic import make_pdf, p1, pdf
from tests.test_check_api import reply
from tests.test_reader import answer, chapter_response, evidence, lesson, mocked, paths, recommendation, respond, sequential, wire


class Config(unittest.TestCase):
    def test_no_prompts_or_printing_and_environment_wins(self):
        source = Mock()
        source.read_text.return_value = ('# synthetic\nAPI_BASE_URL = "http://localhost:8000/v1"\n'
                                         "MODEL='ignored'\nAPI_KEY=mock#key=with-symbols # test\nUNRELATED=x")
        with (patch.dict(os.environ, {'MODEL': 'override'}, clear=True),
              patch('builtins.input', side_effect=AssertionError), patch('getpass.getpass', side_effect=AssertionError),
              redirect_stdout(StringIO()) as out):
            url, model, key = settings(source)
            self.assertEqual((str(url), model, key), ('http://127.0.0.1:8000/v1', 'override', 'mock#key=with-symbols'))
            self.assertEqual(dict(os.environ), {'MODEL': 'override'})
            self.assertEqual(out.getvalue(), '')

    def test_file_errors_show_only_setting_names(self):
        source = Mock()
        with patch.dict(os.environ, {}, clear=True):
            for value in [' # private-comment', '"private-key']:
                source.read_text.return_value = f'API_BASE_URL=https://unit.invalid\nMODEL=mock\nAPI_KEY={value}'
                with self.assertRaisesRegex(ValueError, 'API_KEY') as error:
                    settings(source)
                self.assertNotIn('private', str(error.exception))
            source.read_text.side_effect = FileNotFoundError('private-path')
            with self.assertRaisesRegex(ValueError, 'API_BASE_URL.*MODEL.*API_KEY') as error:
                settings(source)
            self.assertNotIn('private', str(error.exception))

    def test_missing_or_bad_settings(self):
        absent = Mock()
        absent.read_text.side_effect = FileNotFoundError
        values = dict(API_BASE_URL='https://unit.invalid/v1', MODEL='mock', API_KEY='dummy-only')
        with patch.dict(os.environ, values, clear=True):
            self.assertEqual(str(settings(absent)[0]), 'https://unit.invalid/v1')
            for name in values:
                with patch.dict(os.environ, {name: ''}), self.assertRaisesRegex(ValueError, name):
                    settings(absent)
            for url in ['http://localhost.evil.invalid', 'https://unit.invalid/?token=b', 'https://user@unit.invalid']:
                with patch.dict(os.environ, {'API_BASE_URL': url}), self.assertRaisesRegex(ValueError, 'API_BASE_URL'):
                    settings(absent)


class SmokeCleanup(unittest.IsolatedAsyncioTestCase):
    async def test_only_new_steps_extend_harness_deadline_and_timeout_names_last_step(self):
        from tests.ui_smoke import run_harness
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            runner = Mock(returncode=None, wait=AsyncMock())
            async def hang(_):
                (folder / 'synthetic.progress').write_text('901 37.5\n')
                await asyncio.Event().wait()
            runner.communicate = AsyncMock(side_effect=hang)
            wait_for = asyncio.wait_for
            async def brief(task, timeout):
                return await wait_for(task, 0.05)
            with (patch('asyncio.create_subprocess_exec', return_value=runner),
                  patch('asyncio.wait_for', side_effect=brief) as timer,
                  self.assertRaisesRegex(TimeoutError, '901 37.5')):
                await run_harness(folder, {}, 'steps')
            self.assertEqual(timer.await_count, 3)  # Initial, one extension, then cleanup.
            runner.communicate.assert_awaited_once()
            runner.kill.assert_called_once()
    async def test_harness_timeout_and_reload_failures_always_reap_chrome(self):
        from tests.ui_smoke import smoke

        wait_for = asyncio.wait_for

        async def hang(*args):
            await asyncio.Event().wait()

        for result, error in [('ok', TimeoutError), ('missing', OSError), ('failed', RuntimeError), ('hung', TimeoutError)]:
            with self.subTest(reload=result), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                (folder / 'profile').mkdir()
                (folder / 'profile/DevToolsActivePort').write_text('12345\n/test')
                chrome = Mock(returncode=None, wait=AsyncMock())
                runner = Mock(returncode=None, communicate=AsyncMock(side_effect=hang), wait=AsyncMock())
                reload = Mock(returncode={'ok': 0, 'failed': 9}.get(result), wait=AsyncMock())
                if result == 'hung':
                    async def wait_until_killed():
                        if not reload.kill.called:
                            await hang()
                        return 1
                    reload.wait.side_effect = wait_until_killed
                launches = [chrome, runner, OSError() if result == 'missing' else reload]
                async with asyncio.timeout(2):
                    with (patch('tests.ui_smoke.mocked', return_value=nullcontext()),
                          patch('tests.ui_smoke.service', return_value=nullcontext('http://localhost:1/')),
                          patch('tests.ui_smoke.seed_legacy_whole', AsyncMock()),
                          patch('asyncio.create_subprocess_exec', side_effect=launches) as start,
                          patch('asyncio.wait_for', lambda task, timeout: wait_for(task, min(timeout, 0.05))),
                          self.assertRaises(error)):
                        await smoke(folder)
                runner.kill.assert_called_once()
                runner.wait.assert_awaited_once()
                self.assertIn('--reload', start.call_args.args)
                if result == 'hung':
                    reload.kill.assert_called_once()
                    self.assertEqual(reload.wait.await_count, 2)
                chrome.kill.assert_called_once()
                chrome.wait.assert_awaited_once()
                self.assertNotEqual(start.call_args_list[0].kwargs.get('stderr'), asyncio.subprocess.PIPE)


class LocalUI(unittest.IsolatedAsyncioTestCase):
    async def consent(self, browser, view, base='', limit=50):
        while view['estimate'] is None:
            view = (await browser.post(base + '/preflight', json=dict(revision=view['revision']))).json()
        return (await browser.post(base + '/consent', json=dict(limit=limit, revision=view['revision']))).json()

    async def test_per_page_consent_one_call_at_a_time_and_failed_merge(self):
        calls = []
        def handle(req):
            calls.append(req)
            if len(calls) == 5:
                return reply('private', 'length')
            if len(calls) == 7:
                return httpx.Response(413, text='private')
            return respond(req, chapter_response(req))
        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
            page = await browser.get('/')
            token = re.search(r'<meta name="csrf-token" content="([A-Za-z0-9_-]{40,})">', page.text)[1]
            browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
            view = await self.consent(browser, (await browser.post('/upload', content=pdf)).json(), limit=1)
            self.assertFalse(calls)
            for i, group in enumerate((-2, -3, -4, -5, -6, -6), 1):
                args = dict(page=group, revision=view['revision'])
                action = '/retry' if i == 6 else '/batch'
                if i != 6:
                    self.assertEqual(view['pending'], group)
                    self.assertEqual((await browser.post('/prepare', json=args)).status_code, 200)
                self.assertEqual((await browser.post(action, json=dict(args, allow=i == 1))).status_code, 400)
                self.assertEqual(len(calls), i - 1)
                view = (await browser.post(action, json=dict(args, allow=i > 1))).json()
                self.assertEqual((len(calls), view['limit'], view['used']), (i, i, i))
                self.assertEqual((await browser.post(action, json=dict(args, allow=True))).status_code, 400)
                if i == 5:
                    self.assertTrue(view['stopped'])
                    self.assertIsNone(view['pending'])
                    self.assertEqual(view['errors']['-6']['code'], 'MODEL_LENGTH')
                    self.assertIn('整合', view['errors']['-6']['action'])
                    self.assertEqual(len(view['evidence']), 3)
                    self.assertIsNone(view['overview'])
            self.assertEqual(view['overview']['pages'], [1, 2, 3])
            self.assertEqual(view['pending'], 0)
            self.assertTrue(view['stopped'])  # A manual merge retry must not start the map.
            browser.headers['X-Revision'] = view['revision']
            view = await self.consent(browser, (await browser.post('/replace', content=pdf)).json())
            args = dict(page=-2, revision=view['revision'])
            await browser.post('/prepare', json=args)
            view = (await browser.post('/batch', json=args)).json()
            self.assertTrue(view['stopped'])
            self.assertEqual(view['pending'], -3)
            self.assertEqual(view['errors']['-2']['code'], 'HTTP_413')
            self.assertIn('單頁', view['errors']['-2']['action'])
            self.assertIn('停止', view['errors']['-2']['action'])
            self.assertFalse(view['errors']['-2']['retryable'])
            self.assertEqual((view['used'], len(calls)), (1, 7))
    async def test_single_page_rejection_and_truncation_stop_without_charging_again(self):
        calls = []
        results = iter([httpx.Response(413, text='private'), reply('private', 'length')])
        def handle(req):
            calls.append(req)
            return next(results)
        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
            page = await browser.get('/')
            token = re.search(r'<meta name="csrf-token" content="([A-Za-z0-9_-]{40,})">', page.text)[1]
            browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
            for i, code in enumerate(('HTTP_413', 'MODEL_LENGTH'), 1):
                upload = await browser.post('/upload' if i == 1 else '/replace', content=make_pdf([p1]))
                view = await self.consent(browser, upload.json())
                self.assertEqual((view['estimate']['destination'], view['estimate']['model']), ('https://unit.invalid', 'mock'))
                self.assertEqual(len(calls), i - 1)
                args = dict(page=-1, revision=view['revision'])
                result = (await browser.post('/next', json=args)).json()
                self.assertEqual(result['errors']['-1']['code'], code)
                self.assertIn('單頁', result['errors']['-1']['action'])
                self.assertEqual(result['page_retry'], -1 if code == 'MODEL_LENGTH' else None)
                self.assertEqual('不自動重送' in result['errors']['-1']['action'], code == 'HTTP_413')
                self.assertNotIn('private', str(result))
                self.assertIsNone(result['overview'])
                self.assertEqual((result['used'], result['pending'], result['paths']), (1, None, None))
                self.assertEqual((await browser.post('/next', json=args)).status_code, 400)
                self.assertEqual((await browser.post('/state')).json(), result)
                self.assertEqual(len(calls), i)
                browser.headers['X-Revision'] = result['revision']

    async def test_free_preflight_explicit_limit_and_one_shot_question_consent(self):
        calls = []
        replies = iter([[evidence(1)], wire(1), wire(3), paths([1]), lesson(1)])

        images = []

        async def handle(req):
            calls.append(req)
            # The browser still holds the last response's revision during map and lesson generation.
            if len(calls) in (4, 5):
                current = failed if len(calls) == 4 else built
                images.append(await browser.post('/image', json=dict(page=1, revision=current['revision'])))
            return respond(req, next(replies))

        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
            page = await browser.get('/')
            token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
            browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
            start = (await browser.post('/upload', content=make_pdf([p1]))).json()
            old = dict(revision=start['revision'])
            self.assertEqual((start['checked'], start['estimate'], start['consented']), (0, None, False))
            self.assertEqual((await browser.post('/consent', json=dict(old, limit=2))).status_code, 400)
            view = (await browser.post('/preflight', json=old)).json()
            self.assertEqual((view['checked'], view['estimate']['max_calls']), (1, 34))
            self.assertEqual(view, (await browser.post('/state')).json())
            current = dict(revision=view['revision'])
            for path, args in [('/consent', dict(old, limit=2)), ('/consent', dict(current, limit=True)),
                               ('/next', dict(current, page=-1)), ('/prepare', dict(current, page=-1)),
                               ('/next', dict(current, page=-1, allow=True)), ('/ask', dict(current, page=1, question='例'))]:
                self.assertEqual((await browser.post(path, json=args)).status_code, 400)
            start = await self.consent(browser, view, limit=2)
            self.assertEqual((start['consented'], start['limit'], start['used'], calls), (True, 2, 0, []))
            self.assertEqual((await browser.post('/consent', json=dict(current, limit=3))).status_code, 400)
            first = (await browser.post('/next', json=dict(page=-1, revision=start['revision']))).json()
            query = dict(revision=first['revision'], question='範例', page=1)
            self.assertEqual((await browser.post('/ask', json=query)).status_code, 400)
            preview = (await browser.post('/preview', json=query)).json()
            self.assertEqual((preview['history'], preview['pages'], len(calls)), ([], [1], 1))
            query['approval'] = preview['approval']
            self.assertEqual((await browser.post('/ask', json=dict(query, question='偷換'))).status_code, 400)
            qa = (await browser.post('/ask', json=query)).json()
            self.assertEqual((qa['answer'], qa['used'], qa['limit']), (answer(1), 2, 2))
            self.assertFalse(first['needs_allow'])
            self.assertTrue(qa['needs_allow'])
            self.assertEqual((await browser.post('/ask', json=query)).status_code, 400)
            query['revision'] = qa['revision']
            preview = (await browser.post('/preview', json=query)).json()
            self.assertEqual(preview['history'][0]['question'], '範例')
            query['approval'] = preview['approval']
            self.assertEqual((await browser.post('/ask', json=query)).status_code, 400)
            self.assertEqual(len(calls), 2)
            approval = dict(query, allow=True)
            failed = (await browser.post('/ask', json=approval)).json()
            self.assertEqual((failed['error']['code'], failed['used'], failed['limit']), ('SOURCE_PAGE', 3, 3))
            self.assertEqual((await browser.post('/ask', json=approval)).status_code, 400)
            stale = dict(page=0, revision=query['revision'], allow=True)
            self.assertEqual((await browser.post('/next', json=stale)).status_code, 400)
            built = (await browser.post('/next', json=dict(stale, revision=failed['revision']))).json()
            done = (await browser.post('/batch', json=dict(step=1, revision=built['revision'], allow=True))).json()
            self.assertEqual((done['used'], done['limit'], len(calls)), (5, 5, 5))
            self.assertEqual(done['lessons']['1'], lesson(1)['lesson'])
            self.assertEqual(done['overview']['critique']['target'], 'result')
            for _ in range(2):
                refreshed = (await browser.post('/state')).json()
                self.assertEqual(refreshed['lessons'], done['lessons'])
                self.assertEqual(refreshed['overview'], done['overview'])
                self.assertEqual((refreshed['used'], len(calls)), (5, 5))
            whole, teaching = [json.loads(calls[i].content)['messages'][1]['content'] for i in (0, 4)]
            self.assertEqual(whole[1:], teaching[1:])
            self.assertEqual(json.loads(teaching[0]['text'])['overview'], done['overview'])
            self.assertEqual([r.status_code for r in images], [200, 200])
            self.assertTrue(all(r.content.startswith(b'\x89PNG') for r in images))
            replay = dict(step=1, revision=built['revision'], allow=True)
            self.assertEqual((await browser.post('/batch', json=replay)).status_code, 400)
            self.assertEqual(len(calls), 5)

    async def test_live_lessons_are_readable_but_never_queue_work_or_replace_the_pdf(self):
        release, fast = asyncio.Event(), asyncio.Event()
        calls = []
        async def handle(req):
            calls.append(req)
            if len(calls) == 3:
                await asyncio.wait_for(release.wait(), 10)
            elif len(calls) == 4:
                fast.set()
            return respond(req, {1: [evidence(1)], 2: paths([1, 1, 1])}.get(len(calls), lesson(1)))
        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
            page = await browser.get('/')
            token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
            browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
            source = make_pdf([p1])
            view = await self.consent(browser, (await browser.post('/upload', content=source)).json(), limit=4)
            for n in (-1, 0):
                view = (await browser.post('/next', json=dict(page=n, revision=view['revision']))).json()
            args = dict(step=1, revision=view['revision'])
            batch = asyncio.create_task(browser.post('/batch', json=args))
            try:
                await asyncio.wait_for(fast.wait(), 5)
                live = (await asyncio.wait_for(browser.post('/state'), 2)).json()
                self.assertEqual((live['lessons'], live['generating']), ({'2': lesson(1)['lesson']}, [1]))
                self.assertEqual((live['used'], live['limit'], len(calls)), (4, 4, 4))
                self.assertEqual((await browser.post('/replace', content=source, headers={'X-Revision': live['revision']})).status_code, 400)
                self.assertEqual((await browser.post('/batch', json=args)).status_code, 400)
            finally:
                release.set()
                done = (await batch).json()
            route = dict(level='basic', goal='result', selected=[1], revision=args['revision'])
            self.assertEqual((await browser.post('/route', json=route)).status_code, 200)
            self.assertEqual((await browser.post('/batch', json=dict(args, step=3, allow=True))).status_code, 400)
            swapped = await browser.post('/replace', content=source, headers={'X-Revision': done['revision']})
            self.assertEqual(swapped.status_code, 200)
            self.assertEqual((await browser.post('/route', json=route)).status_code, 400)
            self.assertEqual(len(calls), 4)

    async def test_route_overlap_optional_work_and_clear_during_single_billed_followup(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        plan = paths([1, 1, 1])
        plan['steps'][2]['question'] = plan['steps'][0]['question']
        for key in ('basic_method', 'basic_result', 'advanced_method', 'advanced_result'):
            plan[key]['ids'] = [3, 1]
        replies = iter([[evidence(1)], plan, lesson(1), lesson(1), wire(1), wire(1)])

        async def handle(req):
            calls.append(req)
            if len(calls) == 6:
                started.set()
                await asyncio.wait_for(release.wait(), 10)
            if len(calls) == 7:
                raise httpx.ReadTimeout('private-marker')
            return respond(req, next(replies))

        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
            page = await browser.get('/')
            token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
            browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
            view = await self.consent(browser, (await browser.post('/upload', content=make_pdf([p1]))).json(), limit=3)
            for n in (-1, 0):
                view = (await browser.post('/next', json=dict(page=n, revision=view['revision']))).json()
            self.assertEqual((view['estimate']['min_calls'], view['estimate']['max_calls']), (4, 4))
            self.assertEqual(view['paths']['basic_method']['optional'], [2])
            for selected in ([1], [1, 2], [2, 2]):
                args = dict(level='basic', goal='method', selected=selected, revision=view['revision'])
                route = (await browser.post('/route', json=args)).json()
                self.assertEqual(route['ids'], sorted(set(selected)))
            self.assertEqual(len(calls), 2)
            partial = (await browser.post('/batch', json=dict(step=1, revision=view['revision']))).json()
            self.assertEqual((partial['pending_lesson'], partial['used']), (2, 3))
            extra = dict(step=2, revision=partial['revision'])
            self.assertEqual((await browser.post('/batch', json=extra)).status_code, 400)
            self.assertEqual((await browser.post('/state')).json()['lessons'], {'1': lesson(1)['lesson']})
            view = (await browser.post('/batch', json=dict(extra, allow=True))).json()
            self.assertEqual((len(view['lessons']), view['used'], len(calls)), (2, 4, 4))
            for question in ('第一題', '這裡？', '逾時'):
                query = dict(page=1, step=1, question=question, revision=view['revision'])
                preview = (await browser.post('/preview', json=query)).json()
                self.assertEqual([t['question'] for t in preview['history']], ['第一題'] if question == '這裡？' else [])
                query.update(approval=preview['approval'], allow=True)
                if question == '這裡？':
                    pending = asyncio.create_task(browser.post('/ask', json=query))
                    await asyncio.wait_for(started.wait(), 10)
                    try:
                        self.assertEqual((await browser.post('/ask', json=query)).status_code, 400)
                        view = (await browser.post('/clear', json=dict(revision=query['revision']))).json()
                        self.assertEqual((view['used'], view['limit'], len(calls)), (6, 6, 6))
                    finally:
                        release.set()
                        late = (await pending).json()
                    self.assertTrue(late['discarded'])
                    self.assertNotIn('answer', late)
                    self.assertEqual(late['revision'], view['revision'])
                else:
                    view = (await browser.post('/ask', json=query)).json()
                self.assertEqual((await browser.post('/ask', json=query)).status_code, 400)
            self.assertEqual((view['error']['code'], view['used'], view['limit'], len(calls)), ('API_TIMEOUT', 7, 7, 7))
            self.assertNotIn('private-marker', str(view))
            self.assertEqual(len((await browser.post('/state')).json()['lessons']), 2)

    async def test_cleanup_failure_does_not_reject_committed_replacement(self):
        closed = []

        @asynccontextmanager
        async def open_doc(data):
            try:
                yield Mock(count=len(data))
            finally:
                closed.append(data)
                if data == b'old':
                    raise PermissionError('private-path')

        with patch('app.document', open_doc):
            async with (service(None, 'mock') as link,
                        httpx.AsyncClient(trust_env=False, base_url=link) as browser):
                page = await browser.get('/')
                token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
                browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
                old = (await browser.post('/upload', content=b'old')).json()
                with self.assertLogs('app', level='WARNING') as log:
                    changed = await browser.post('/replace', content=b'next', headers={'X-Revision': old['revision']})
                    self.assertEqual(changed.status_code, 200)
                self.assertNotIn('private-path', changed.text + str(log.output))
                self.assertEqual(changed.json(), (await browser.post('/state')).json())
                self.assertNotEqual(changed.json()['revision'], old['revision'])
                self.assertEqual(changed.json()['count'], 4)
                self.assertEqual(closed, [b'old'])
        self.assertEqual(closed, [b'old', b'next'])

    async def test_cleanup_failure_does_not_reject_committed_purge(self):
        from contextlib import closing
        import sqlite3
        from tests.test_reader import Sample

        closed = []

        @asynccontextmanager
        async def open_doc(data):
            doc = Sample()
            doc.count = 1
            try:
                yield doc
            finally:
                closed.append(data)
                raise PermissionError('private-path')

        with tempfile.TemporaryDirectory() as tmp, patch('app.document', open_doc):
            folder = Path(tmp)
            async with (mocked(lambda req: respond(req, [evidence(1)])) as api,
                        service(api, 'mock', cache_dir=folder) as link,
                        httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
                page = await browser.get('/')
                token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
                browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
                uploaded = (await browser.post('/upload', content=b'paper')).json()
                view = await self.consent(browser, uploaded)
                done = (await browser.post('/next', json=dict(page=-1, revision=view['revision']))).json()
                self.assertTrue(done['overview'])
                db_path, = folder.glob('*.sqlite3')
                with closing(sqlite3.connect(db_path)) as db:
                    self.assertGreater(db.execute('SELECT COUNT(*) FROM results').fetchone()[0], 0)
                with self.assertLogs('app', level='WARNING') as log:
                    purged = await browser.post('/purge', json=dict(revision=done['revision'], confirm=True))
                    self.assertEqual(purged.status_code, 200)
                self.assertTrue(purged.json()['purged'])
                self.assertNotIn('private-path', purged.text + str(log.output))
                with closing(sqlite3.connect(db_path)) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM results').fetchone()[0], 0)
                state = await browser.post('/state')
                self.assertEqual(state.status_code, 200)
                self.assertIsNone(state.json())
        self.assertEqual(closed, [b'paper'])

    async def test_duplicate_failed_lesson_cannot_charge_again_without_explicit_retry(self):
        calls = []
        replies = iter([[evidence(1)], paths([1]), dict(lesson=dict(lesson(1)['lesson'], citations=['@bad'])), lesson(1)])

        def handle(req):
            calls.append(req)
            return respond(req, next(replies))

        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
            page = await browser.get('/')
            token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
            browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
            view = (await browser.post('/upload', content=make_pdf([p1]))).json()
            view = await self.consent(browser, view)
            for n in (-1, 0):
                view = (await browser.post('/next', json=dict(page=n, revision=view['revision']))).json()
            args = dict(step=1, revision=view['revision'])
            failed = (await browser.post('/lesson', json=args)).json()
            self.assertFalse(failed['lessons'])
            self.assertEqual(failed['lesson_errors']['1']['code'], 'SOURCE_ID')
            self.assertEqual((await browser.post('/lesson', json=args)).status_code, 400)
            self.assertEqual((await browser.post('/state')).json(), failed)
            self.assertEqual(len(calls), 3)
            retry = dict(args, attempt=1)
            for _ in range(2):
                done = (await browser.post('/lesson', json=retry)).json()
                self.assertEqual(done['lessons']['1'], lesson(1)['lesson'])
                self.assertEqual(done['used'], 4)
            self.assertEqual(len(calls), 4)

    async def test_reload_waits_for_inflight_page_without_charging_twice(self):
        for limit in (50, 0):
            with self.subTest(limit=limit):
                await self.check_inflight_page(limit)

    async def check_inflight_page(self, limit):
        started, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def handle(req):
            requests.append(req)
            started.set()
            await asyncio.wait_for(release.wait(), 10)
            return respond(req, [evidence(1)])

        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
            page = await browser.get('/')
            token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
            browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
            uploaded = await browser.post('/upload', content=pdf)
            self.assertEqual(uploaded.status_code, 200)
            approved = await self.consent(browser, uploaded.json(), limit=limit)
            revision = approved['revision']
            approval = dict(page=-2, revision=revision, allow=limit == 0)
            first = asyncio.create_task(browser.post('/next', json=approval))
            await asyncio.wait_for(started.wait(), 15)
            state = asyncio.create_task(browser.post('/state', json={}))
            try:
                switched = await browser.post('/replace', content=pdf, headers={'X-Revision': revision})
                self.assertEqual(switched.status_code, 400)
                duplicate = await browser.post('/next', json=approval)
                self.assertEqual(duplicate.status_code, 400)
                if limit:
                    budget = dict(revision=approved['budget_revision'], limit=0)
                    adjusted = (await browser.post('/budget', json=budget)).json()
                    self.assertEqual((adjusted['used'], adjusted['limit'], adjusted['needs_allow']), (1, 0, True))
                    self.assertEqual((await browser.post('/budget', json=budget)).status_code, 400)
                done, _ = await asyncio.wait([state], timeout=1)
            finally:
                release.set()
                result, recovered = await asyncio.gather(first, state)
            self.assertEqual(recovered.status_code, 200)
            self.assertFalse(done, 'Reload returned before the in-flight page completed')
            self.assertEqual(recovered.json(), result.json())
            self.assertEqual(recovered.json()['used'], 1)
            self.assertEqual(recovered.json()['pending'], -3)
            self.assertEqual(list(recovered.json()['evidence']), ['1'])
            self.assertEqual(recovered.json()['limit'], 0 if limit else 1)
            self.assertEqual((await browser.post('/next', json=approval)).status_code, 400)
            self.assertEqual(len(requests), 1)

    async def test_explicit_replacement_is_atomic_and_old_tabs_cannot_send(self):
        requests = []
        responses = iter([[evidence(1)], paths([1]), lesson(1), [evidence(1)], paths([1])])

        def handle(req):
            requests.append(req)
            return respond(req, next(responses))

        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30, base_url=link) as browser):
            page = await browser.get('/')
            token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
            browser.headers.update({'Origin': link.rstrip('/'), 'X-Reader': token})
            file = make_pdf([p1])
            first = (await browser.post('/upload', content=file)).json()
            view = await self.consent(browser, first)
            for n in (-1, 0):
                view = (await browser.post('/next', json=dict(page=n, revision=view['revision']))).json()
            lesson_args = dict(step=1, revision=view['revision'])
            old = (await browser.post('/lesson', json=lesson_args)).json()
            self.assertEqual(old['lessons']['1'], lesson(1)['lesson'])
            headers = {'X-Revision': old['revision']}
            self.assertEqual((await browser.post('/upload', content=pdf)).status_code, 400)
            self.assertEqual((await browser.post('/replace', content=pdf)).status_code, 400)
            self.assertEqual((await browser.post('/replace', content=b'bad', headers=headers)).status_code, 400)
            with patch('paperstep.paper.Paper.start', side_effect=TimeoutError):
                self.assertEqual((await browser.post('/replace', content=pdf, headers=headers)).status_code, 400)
            self.assertEqual((await browser.post('/state')).json(), old)
            self.assertEqual((await browser.post('/image', json=dict(page=1, revision=old['revision']))).status_code, 200)
            new = (await browser.post('/replace', content=make_pdf([p1 + '\n']), headers=headers)).json()
            self.assertNotEqual(new['revision'], first['revision'])
            self.assertEqual((new['used'], new['pending'], new['lessons'], new['evidence']), (0, -1, {}, {}))
            self.assertEqual((await browser.post('/next', json=dict(page=-1, revision=first['revision']))).status_code, 400)
            self.assertFalse(new['consented'])
            new = await self.consent(browser, new)
            for n in (-1, 0):
                new = (await browser.post('/next', json=dict(page=n, revision=new['revision']))).json()
            self.assertEqual(new['lessons'], {})
            self.assertEqual((await browser.post('/replace', content=pdf, headers=headers)).status_code, 400)
            for path, args in [('/ask', dict(question='錯文件', page=1, revision=old['revision'])),
                               ('/ask', dict(question='漏版本', page=1)), ('/lesson', lesson_args),
                               ('/image', dict(page=1, revision=old['revision']))]:
                with self.subTest(path=path):
                    self.assertEqual((await browser.post(path, json=args)).status_code, 400)
            self.assertEqual(len(requests), 5)

    async def test_bare_localhost_url_and_same_origin_csrf(self):
        responses = iter([*sequential([evidence(1), evidence(2), evidence(3)]), paths([2, 1]), lesson(2), wire(2),
                          dict(wire(), citations=[dict(page=9, quote='錯頁')])])
        concurrent = []

        async def handle(req):
            result = next(responses)
            if result == wire(2):
                concurrent.append(await browser.post(base + '/image', json={'page': 2, 'revision': view['revision']}))
                concurrent.append(await browser.post(base + '/ask', json={'page': 2, 'question': '重複', 'revision': view['revision']}))
            return respond(req, result)

        async with (mocked(handle) as api, service(api, 'mock') as link,
                    httpx.AsyncClient(trust_env=False, timeout=30) as browser):
            self.assertRegex(link, r'^http://localhost:[0-9]+/$')
            base = link.rstrip('/')
            page = await browser.get(link)
            self.assertEqual(page.status_code, 200)
            token = re.search(r'<meta name="csrf-token" content="([\w-]{40,})">', page.text)[1]
            self.assertNotIn('test-only', page.text)
            self.assertIn('純文字頁', page.text)
            self.assertIn('自行負擔費用', page.text)
            self.assertIn('同意', page.text)
            for headers in [{'Host': 'example.org'}, {'Sec-Fetch-Site': 'cross-site'}, {'Origin': 'https://unit.invalid'}]:
                self.assertEqual((await browser.get(link, headers=headers)).status_code, 403)
            self.assertEqual((await browser.post(base + '/state', headers={'Origin': base})).status_code, 403)
            self.assertEqual((await browser.post(base + '/state', headers={'X-Reader': token})).status_code, 403)
            self.assertIn('no-store', page.headers['Cache-Control'])
            self.assertIn("frame-ancestors 'none'", page.headers['Content-Security-Policy'])
            for path, mime in [('/ui.js', 'text/javascript'), ('/style.css', 'text/css')]:
                self.assertIn(f'"{path}"', page.text)
                asset = await browser.get(base + path)
                self.assertEqual(asset.status_code, 200)
                self.assertTrue(asset.headers['Content-Type'].startswith(mime))
                self.assertTrue(asset.content)
            for path in ('/check_api.py', '/.env', '/static/index.html', '/static/.env', '/tests/synthetic.py',
                         '/paperstep/reader.py', '/.scratch/spec.md'):
                self.assertEqual((await browser.get(base + path)).status_code, 404, path)
            browser.headers.update({'Origin': base, 'X-Reader': token})
            for headers in [{'Origin': 'https://unit.invalid'}, {'Host': 'example.org'}, {'X-Reader': 'bad'}]:
                response = await browser.post(base + '/upload', headers=headers, content=pdf)
                self.assertEqual(response.status_code, 403)
            bad = await browser.post(base + '/upload', content=b'bad')
            self.assertEqual(bad.status_code, 400)
            self.assertEqual(bad.json()['error']['code'], 'PDF_HEADER')
            self.assertFalse(bad.json()['error']['retryable'])
            for exc, code, transient in [(OSError('private-path'), 'PDF_START', False),
                                         (TimeoutError('private-path'), 'PDF_TIMEOUT', True)]:
                with patch('paperstep.paper.Paper.start', side_effect=exc):
                    failed = await browser.post(base + '/upload', content=pdf)
                self.assertEqual(failed.status_code, 400)
                error = failed.json()['error']
                self.assertEqual((error['code'], error['transient']), (code, transient))
                self.assertNotIn('private', failed.text)
            start = await browser.post(base + '/upload', content=pdf)
            self.assertEqual(start.json()['count'], 3)
            view = await self.consent(browser, start.json(), base)
            for n in (-2, -3, -4, -5, -6, 0):
                view = (await browser.post(base + '/next', json={'page': n, 'revision': view['revision']})).json()
                self.assertNotIn('test-only', str(view))
            self.assertEqual(view['used'], 6)
            self.assertEqual(view['overview']['pages'], [1, 2, 3])
            self.assertEqual(view['overview']['result']['citations'][-1]['page'], 3)
            self.assertEqual(recommendation(view['paths'])['basic_method'], paths([2, 1])['basic_method'])
            self.assertEqual((await browser.post(base + '/next', json={'page': 1, 'revision': view['revision']})).status_code, 400)
            self.assertEqual((await browser.post(base + '/upload', content=pdf)).status_code, 400)
            image = await browser.post(base + '/image', json={'page': 2, 'revision': view['revision']})
            self.assertEqual(image.headers['Content-Type'], 'image/png')
            self.assertEqual(len(image.content), 39207)
            for _ in range(2):
                guided = await browser.post(base + '/lesson', json={'step': 1, 'revision': view['revision']})
                self.assertEqual(guided.json()['used'], 7)
                self.assertEqual(guided.json()['lessons']['1'], lesson(2)['lesson'])
            query = dict(page=2, question='例？', step=1, revision=view['revision'])
            query['approval'] = (await browser.post(base + '/preview', json=query)).json()['approval']
            qa = await browser.post(base + '/ask', json=query)
            self.assertEqual(qa.json()['answer'], answer(2))
            self.assertEqual((await browser.post(base + '/ask', json=query)).status_code, 400)
            query['revision'] = qa.json()['revision']
            query['approval'] = (await browser.post(base + '/preview', json=query)).json()['approval']
            invalid = await browser.post(base + '/ask', json=query)
            self.assertEqual(invalid.json()['error']['code'], 'SOURCE_PAGE')
            self.assertEqual(invalid.json()['error']['stage'], '追問')
            self.assertEqual([res.status_code for res in concurrent], [200, 400])
            self.assertEqual(concurrent[0].content, image.content)
