"""One reader per upload. Page IDs and all citations come from the local PDF."""
import asyncio
from copy import deepcopy
from hashlib import sha256
import json
import os
import re
import secrets
import time

import httpx
from pydantic import ValidationError

from .cache import Cache, digest
from .conversation import Conversation
from .issues import Issue, failure
from .routes import build_routes, select_route
from .teaching import (Answer, Citation, Claim, Evidence, Integration, OverviewCritique, Paths, Teaching, Visual, Whole,
                       MAP, MERGE, PAGE, QA, RULES, TEACH, TEXT_QA, WHOLE)


def connect(url, key, transport=None):
    for name in ('OPENAI_LOG', 'OPENAI_CUSTOM_HEADERS', 'AZURE_OPENAI_AD_TOKEN'):
        os.environ[name] = ''
    import openai
    return openai.AsyncOpenAI(
        base_url=url, api_key=key, admin_api_key='', organization='', project='', webhook_secret='',
        http_client=httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False),
        max_retries=0, timeout=120)


# Space grouping requires triples; don't merge neighboring table rows or arbitrary counts.
INTEGER = r"(?:\d{1,3}(?:[ '\u00a0\u2007\u2009\u202f’]\d{3}(?!\d))+|\d+)"
SIGN = r'[+−﹣－-]'
SLASH = r'[/⁄∕／]'


def _decimal(separator):
    return rf'(?:{SIGN}\s*)?(?:{INTEGER}(?:{separator}\d+)*|\.\d+)'


DECIMAL = _decimal('[.,]')
# In a denominator, leave the comma before the next fraction's numerator (1/2,3/4).
DENOMINATOR = _decimal(rf'(?:\.|,(?!\d+\s*{SLASH}))')
EXPONENT = rf'(?:{SIGN}\s*)?\d+'
POWER = rf'(?:\^\s*(?:{EXPONENT}|\{{{EXPONENT}\}}|\({EXPONENT}\))|[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)'
# Some PDF layers flatten a superscript minus. Require the multiplier before treating 10−3 as a power.
SCALE = rf'(?:[eE]{SIGN}?\d+|\s*[×xX·⋅*]\s*10\s*(?:{POWER}|{SIGN}\s*\d+)|\s*{POWER})'
NUMBER = re.compile(rf'{DECIMAL}(?:\s*{SLASH}\s*{DENOMINATOR})?{SCALE}?(?:\s*[%％‰‱])?')
PART = r'[A-Za-zÀ-ÖØ-öø-ÿ0-9_]+'
WORD = re.compile(rf"{PART}(?:(?:['’]|[\u00ad‐‑‒–﹣－-](?:\r?\n[ \t]*)?){PART})*")


def substantive(quote):
    if not any(char.isalnum() for char in quote):
        raise Issue('SOURCE_QUOTE', '引文沒有文字或數字', '請核對原頁與文字層')
    return quote


def verified(text, quote):
    # Chinese need not be space-delimited; a sign, fraction or percent belongs to its number.
    pattern = r'\s+'.join(map(re.escape, substantive(quote).split()))
    spans = [token.span() for kind in (WORD, NUMBER) for token in kind.finditer(text)]
    # A rejected partial word can overlap the next valid quote.
    for match in re.finditer(rf'(?=({pattern}))', text):
        if not any(left < edge < right for edge in match.span(1) for left, right in spans):
            return match.group(1)
    raise Issue('SOURCE_QUOTE', '引文找不到完整逐字原文或截斷單字、數值', '請對照原頁與文字層，勿採用改寫或圖內文字')


def fragments(text, prefix):
    # Keep the entire text in order, including whitespace. Never split protected tokens.
    protected = {token.start() + gap.start() for kind in (WORD, NUMBER) for token in kind.finditer(text)
                 for gap in re.finditer(r'\s+', token[0])}
    result, start = {}, 0
    for gap in re.finditer(r'\s+', text):
        pos = gap.start()
        if not pos or pos in protected or gap.end() == len(text):
            continue
        if re.fullmatch(r'(?:Figure|Table) [0-9]+[.]', text[start:pos], re.I):
            continue
        if pos - start >= 360 or text[pos - 1] in '.?!。！？' or gap[0].count('\n') >= 2:
            result[f'{prefix}:{len(result) + 1}'] = text[start:gap.end()]
            start = gap.end()
    result[f'{prefix}:{len(result) + 1}'] = text[start:]
    return result


def unknown_id():
    return Issue('SOURCE_ID', '引文 ID 不在本次提供的原文片段中', '請核對原頁與可用證據')


def distinguish_openings(lesson):
    def key(text):
        # Fold long title-case words in Chinese prose, not symbols or units after quantities.
        text = re.sub(r'(?<=[一-鿿])\s+([A-Za-z][a-z]{4,})[！？]?(?=[。\s]|$)',
                      lambda m: ' ' + m[1].lower(), text)
        return tuple(re.sub(r'。|(?<=[一-鿿])[！？]', ' ', text).split())

    intuition, prerequisite = key(lesson['intuition']), key(lesson['prerequisite'])
    basic = {intuition, prerequisite, intuition + prerequisite}
    if key(lesson['design']) in basic:
        raw = lesson['limits']
        opening = '先看判讀限制：' + raw
        if any(c.isalnum() for c in raw) and key(raw) not in basic and key(opening) not in basic:
            lesson['design'] = opening
        else:
            lesson['design'] = '共用開場：' + lesson['design']


def grounded(data, resolve):
    field = 'quotes' if isinstance(data, Evidence) else 'citations'
    valid, omitted, problem = [], 0, None
    for ref in getattr(data, field):
        try:
            if isinstance(ref, str) and 0 < len(ref.strip()) <= 8192:
                source = resolve(ref.strip())
            elif field == 'citations' and isinstance(ref, dict):
                source = resolve(Citation(**ref))
            else:
                raise unknown_id()
        except (Issue, ValidationError) as exc:
            omitted += 1
            problem = exc if isinstance(exc, Issue) else unknown_id()
        else:
            if source not in valid:
                valid.append(source)
    if not valid:
        raise problem or unknown_id()
    if omitted and field == 'citations':
        # Lessons and answers share one source list, not a claim-to-source mapping.
        return dict(citations=valid, omitted=omitted)
    result = data.model_dump()
    result[field] = valid
    if omitted:
        result['omitted'] = omitted
    return result


def parse(response, schema):
    if not response.choices:
        raise Issue('MODEL_EMPTY', '服務未回傳候選內容', '請確認模型支援聊天格式')
    choice = response.choices[0]
    if choice.finish_reason == 'length':
        raise Issue('MODEL_LENGTH', '模型輸出遭截斷', '請確認服務的輸出長度上限')
    if choice.finish_reason != 'stop' or not choice.message or not choice.message.content:
        raise Issue('MODEL_STOP', '模型未正常完成或內容為空', '請確認模型與服務限制')
    raw = choice.message.content.strip().removeprefix('\ufeff').strip()
    fence = re.fullmatch(r'```(?:json)?\s*(\{.*\})\s*```', raw, re.I | re.S)
    try:
        return schema.model_validate_json(fence[1] if fence else raw)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        if error['type'] == 'json_invalid':
            # Never echo parser text: it may contain provider output or PDF excerpts.
            message = 'JSON 無法解析'
            match = re.fullmatch(r'Invalid JSON: (.+) at line ([0-9]+) column ([0-9]+)', error['msg'])
            if match:
                reason, line, column = match.groups()
                labels = {'EOF while parsing': '內容未結束', 'trailing characters': '結尾有多餘內容',
                          'invalid escape': '跳脫字元無效', 'control character': '含未跳脫的控制字元',
                          'expected value': '缺少有效值', 'expected `,`': '缺少逗號或結尾符號',
                          'trailing comma': '結尾多了逗號', 'key must be a string': '鍵名不是字串'}
                label = next((v for k, v in labels.items() if reason.startswith(k)), '格式錯誤')
                message += f'（{label}，第 {line} 行第 {column} 欄）'
            raise Issue('MODEL_JSON', message, '請確認模型支援完整 JSON 且未夾帶說明；反覆失敗請先檢查服務設定或更換模型') from None
        if error['type'] == 'extra_forbidden':
            raise Issue('MODEL_FIELDS', '模型回傳額外欄位', '請確認模型遵循指定格式') from None
        key = error['loc'][0] if error['loc'] else None
        field = key if key in schema.model_fields else '結構'
        raise Issue('MODEL_FIELDS', f'欄位 {field} 缺漏、空白或型別／範圍錯誤', '請確認模型能照格式回答') from None


def _stop(error):
    return bool(error and error['code'].startswith('HTTP_') and not error['retryable'])


PAGE_TOO_LARGE = '單頁已超出服務容量，已停止，請檢查服務限制，不自動重送'


class Reader:
    PAPER = -1  # 0 = map, positive = PDF page repair. Never use work IDs as citation pages.
    BATCH_SIZE = 3
    # Local planning ceilings, not claims about a provider's context or tokenizer.
    MAX_IMAGES, MAX_BYTES = 20, 20 << 20
    CONTEXT, MAX_OUTPUT = 128000, 16384

    FORMAT_VERSION, TEACHING_VERSION = 1, 1

    def __init__(self, doc, client, model, *, cache_dir=None, content=None):
        self.doc, self.client, self.model = doc, client, model
        self.used, self.limit, self.unlimited = 0, 100, False
        self.budget_revision = secrets.token_urlsafe(18)
        self.estimate, self.consented = None, False
        self.checked_pages = self.text_chars = self.image_chars = 0
        self.local_errors = {}
        self.destination = self._target()
        self.cache, self.cache_error = None, None
        self.fingerprints, self.saved, self.records = {}, {}, {}
        if cache_dir is not None:
            try:
                self.cache = Cache(cache_dir, content, [str(self.destination[0]), model,
                                                       self.FORMAT_VERSION, self.TEACHING_VERSION])
                self.used, self.records, self.saved = self.cache.used, self.cache.records, self.cache.results
                # An auth rejection stops this session, not a manual retry after reopening with fixed credentials.
                for count, error in self.records.values():
                    if count < 3 and error and error['code'] in ('HTTP_401', 'HTTP_403'):
                        error.update(retryable=True, action='請先確認已修正授權設定，再手動重試')
            except Exception:
                self.cache_error = '本機快取或用量紀錄無法讀取，暫停外傳，請檢查儲存空間與權限。'
        self.pairs = {}
        self.sizes, self.groups, self.timings = {}, {}, {}
        self.leaf_keys, self.missing_leaves = {}, {}
        self.references = {}
        self.payload_bytes = 0
        self.overview = None
        self.revision = self.image_revision = secrets.token_urlsafe(18)
        self.evidence, self.attempts, self.errors = {}, {}, {}
        self.paths = None
        self.document_id = secrets.token_hex(5)
        self.texts, self.sources = {}, {}
        self.lessons, self.lesson_attempts, self.lesson_errors = {}, {}, {}
        self.prepared = {}
        self.conversation = Conversation()
        self.elapsed = self.waves = 0
        self._busy = self.purged = False
        self.active_revision = None

    def _save(self, work=None, result=None):
        if self.purged or self.cache_error:
            return False
        if self.cache:
            try:
                self.cache.save(work, result)
            except Exception:
                self.cache_error = '無法保存本篇紀錄，已暫停外傳。請檢查儲存空間或重新開檔。'
                return False
        elif work is not None:
            self.saved[work] = result
        return True

    def _work(self, n, lesson=False, *, covered=None):
        # Stable across uploads. Never use a map position or the upload-specific fragment prefix as identity.
        if lesson:
            step = self._step(n)
            pages = step['pages']
            inputs = [step['id'], step['hurdle'], self.overview,
                      [self._step(i)['question'] for i in step['requires']], [self.evidence[p] for p in pages]]
        elif n == 0:
            pages = sorted(self.evidence)
            inputs = ['map', self.overview, self.evidence]
        elif n in self.groups:
            group = self.groups[n]
            pages = group['pages']
            if not group['level']:
                # A neighbouring PDF timeout changes coverage, not this page's identity or retry budget.
                return self.leaf_keys.get(n) or self._leaf_key(pages)
            inputs = [group['level'], group['gaps'], [self.groups[c]['overview'] for c in group['children']],
                      [self.evidence.get(p) for p in pages]]
        else:
            pages = (covered or self.pairs) if n < 0 else [n]
            inputs = [n, self.doc.count]
        return digest([inputs, [(p, self.fingerprints.get(p)) for p in pages]])

    def _leaf_key(self, pages, gaps=()):
        return digest([[0, gaps, []], [(p, self.fingerprints[p]) for p in pages]])

    def _analysis_keys(self, page):
        # One readable page used PAPER; the same pair among other pages used a leaf.
        return self._leaf_key([page]), self._work(self.PAPER, covered=[page])

    def _recover_leaf_failures(self):
        # Legacy ledgers contain only a digest, not the pages. Rebuild the old bounded, adjacent groups.
        failures = set()
        for key, (count, error) in self.records.items():
            if not error or ':' in key or error.get('stage') in ('地圖', '整合'):
                continue
            page = error.get('leaf_page')
            if page in self.local_errors:
                # A PDF repair cannot stand in for a failed analysis with an unverified fingerprint.
                self.missing_leaves[page] = max(count, self.missing_leaves.get(page, 0))
            elif page not in self.pairs:
                # A known page with a different pair is not an unidentified legacy group.
                failures.add(key)
        if not failures:
            return
        pages = list(self.pairs)
        for start in range(len(pages)):
            for end in range(start + 1, min(start + 20, len(pages)) + 1):  # Historical image ceiling.
                part = pages[start:end]
                gaps = [p for p in range(part[0], part[-1]) if p not in self.pairs]
                keys = {self._leaf_key(part, gaps), self._work(self.PAPER, covered=part)}
                if part == pages and self.local_errors:
                    keys.add(self._leaf_key(part, sorted(self.local_errors)))
                for key in failures.intersection(keys):
                    failures.remove(key)
                    count, error = self.records[key]
                    if len(part) == 1 and key in self._analysis_keys(part[0]):
                        continue  # Read both single-page identities directly; never overwrite a stricter one.
                    if len(part) > 1 and count < 3 and error['code'] == 'HTTP_413':
                        continue  # Only an oversized multi-page request may transition automatically.
                    for p in part:
                        leaf = self._leaf_key([p])
                        if leaf not in self.records:
                            self.records[leaf] = [count, error]
                        elif self.records[leaf][1] or self.records[leaf][0] < count:
                            self.records[leaf] = list(self._strictest_record((leaf, key)))
                if not failures:
                    return
        # A different preflight can hide any subset of the original pages. Never guess or enumerate subsets.
        self.cache_error = '無法核對舊失敗紀錄的頁面範圍，已暫停外傳。請確認原頁圖文完整後重新開檔。'

    def _repair_keys(self, page):
        legacy = f'page:{page}'
        if page not in self.fingerprints:
            return (legacy,)
        scoped = f'{legacy}:{self.fingerprints[page]}'
        return (legacy, scoped) if legacy in self.records else (scoped,)

    def _record_keys(self, n, lesson):
        if lesson:
            return ('lesson:' + self._step(n)['id'],)
        if n > 0:
            return self._repair_keys(n)
        key = self._work(n)
        if n < 0 and len(pages := self._pages(n)) == 1:
            page = next(iter(pages))
            aliases = (*self._analysis_keys(page), *self._repair_keys(page))
            return (key, *(k for k in aliases if k != key and k in self.records))
        return (key,)

    def _prior_record(self, n, lesson=False):
        keys = self._record_keys(n, lesson)
        if not lesson and n > 0:
            if n not in self.fingerprints:
                # Until pairing succeeds, retain the strictest known repair limit without overwriting other pairs.
                keys += tuple(k for k in self.records if k.startswith(f'page:{n}:'))
            elif n in self.pairs or isinstance(self.prepared.get(n), tuple):
                keys = (*self._analysis_keys(n), *keys)
        count, error = self._strictest_record(keys)
        if count >= 3 and not error and not lesson and (n <= 0 or n not in self.pairs):
            # Purging a successful result never grants another request for the same input.
            stage = '地圖' if not n else '整合' if n < 0 and not self._pages(n) else '逐頁分析'
            issue = Issue('PAGE_LIMIT', '相同輸入已達三次上限', '請核對原頁', retryable=False)
            error = failure(issue, stage, page=n if n > 0 else None)
        return count, error

    def _strictest_record(self, keys):
        count, error = self.records.get(keys[0], (0, None))
        for key in keys[1:]:
            # No alias may erase a failure or restore spent attempts.
            prior, issue = self.records.get(key, (0, None))
            count = max(count, prior)
            if issue and (not error or error['retryable']):
                error = issue
        if error and count >= 3 and error['retryable']:
            error = dict(error, retryable=False, action='已達三次上限，請核對原頁')
        return count, error

    def _next_attempt(self, n, lesson=False):
        current = (self.lesson_attempts if lesson else self.attempts).get(n, 0)
        prior, error = self._prior_record(n, lesson) if self.cache else (0, None)
        if not lesson and (not error or n > 0 and isinstance(self.prepared.get(n), tuple)):
            # Rebuilding a purged result and repairing its note spend the same page budget.
            current = max(current, prior)
        if current >= 3 or error and (current != prior or not error['retryable']):
            raise ValueError
        return max(prior, current + 1)

    def _record(self, n, *, lesson=False, sending=False):
        if not self.cache or self.purged or self.cache_error:
            return
        prior = None if sending else {k: v.copy() for k, v in self.records.items()}
        count = (self.lesson_attempts if lesson else self.attempts)[n]
        error = (self.lesson_errors if lesson else self.errors).get(n)
        if sending:
            interrupted = Issue('INTERRUPTED', '送出中斷，結果未確認，仍可能計費', '請核對用量後再決定是否重試')
            stage = '教學' if lesson else '地圖' if not n else '整合' if n < 0 and not self._pages(n) else '分析'
            error = failure(interrupted, stage, attempts=count)
        analysis_error = error
        page = n if n > 0 and not lesson else None
        if n < 0 and len(pages := self._pages(n)) == 1:
            page = next(iter(pages))
            if error:
                analysis_error = dict(error, leaf_page=page)
        for key in self._record_keys(n, lesson):
            if page in self.fingerprints and key == f'page:{page}':
                # A verified success resolves a legacy failure. Never charge the new pair to an unscoped key.
                if not error:
                    self.records[key][1] = None
                continue
            self.records[key] = [count, error if key.startswith('page:') else analysis_error]
        if not sending and not self._save():
            self.records.clear()
            self.records.update(prior)

    def _restore_record(self, n, lesson=False):
        attempts, errors = (self.lesson_attempts, self.lesson_errors) if lesson else (self.attempts, self.errors)
        count, error = self._prior_record(n, lesson)
        if error and n not in attempts and (n not in errors or errors[n]['retryable']):
            if 'leaf_page' in error:
                error = error.copy()
                del error['leaf_page']
            if n < 0 and error['code'] == 'HTTP_413' and self._pages(n):
                error = dict(error, action=PAGE_TOO_LARGE)
            errors[n] = dict(error, step=n) if lesson else error
        if error or n in attempts or n in errors:
            attempts[n] = max(attempts.get(n, 1), count)
        if not lesson and n in errors:
            self._fallback(n)

    def _page_error(self, page, error):
        self.errors[page] = error
        self._restore_record(page)
        if page in self.missing_leaves:
            self.attempts[page] = max(self.attempts[page], self.missing_leaves[page])
            self.errors[page] = dict(error, retryable=False, action='此頁已有分析失敗紀錄，請恢復原頁圖文後重新開檔核對')
        elif self.attempts[page] >= 3 and self.errors[page]['retryable']:
            self.errors[page] = dict(error, retryable=False, action='已達三次上限，請核對原頁')

    def _restore_local_errors(self):
        for page, error in self.local_errors.items():
            self._page_error(page, error)

    def _remember(self, n, result, lesson=False):
        self._save(self._work(n, lesson), result)

    def _restore_lesson(self, i):
        key = self._work(i, True)
        if key not in self.saved:
            self._restore_record(i, True)
        else:
            lesson = self.saved[key]
            if lesson:
                for ref in lesson['citations']:
                    if ref['page'] not in self._step(i)['pages']:
                        return
                    verified(self.texts[ref['page']], ref['quote'])
            self.lessons[i] = lesson
            self.lesson_attempts[i] = 1
            self._restore_record(i, True)
            self.estimate['hits'] += 1

    def _repair_dependencies(self, page):
        for n, group in self.groups.items():
            if page not in group['pages']:
                continue
            if group['level']:
                group['overview'] = self.overview = None
                self.attempts.pop(n, None)
                self.errors.pop(n, None)
            elif group['overview'] and page in group['overview']['note_gaps'] and not self.evidence[page].get('omitted'):
                group['overview']['note_gaps'].remove(page)
                group['overview']['gaps'].remove(page)

    def _cached_whole_key(self):
        key = self._work(self.PAPER)
        if key in self.saved:
            return key
        # An originally excluded page has a separate verified note, not a claim in the old overview.
        repaired = {p for p in self.pairs if self.saved.get(self._work(p))}
        if not repaired:
            return
        for key, result in self.saved.items():
            if not isinstance(result, dict) or 'notes' not in result:
                continue
            pages = result['overview']['pages']
            if (set(pages) < self.pairs.keys() and self.pairs.keys() - set(pages) <= repaired
                    and key == self._work(self.PAPER, covered=pages)):
                return key

    def _restore_note(self, page, parts, note):
        ids = [next(k for k, v in parts.items() if v.strip() == q) for q in note['quotes']]
        self.sources[page] = dict(page=page, fragments=parts, evidence=dict(note, quotes=ids))
        self.evidence[page] = note

    def _recover(self, whole_key):
        # Reconstruct verified sources from the freshly paired PDF, not from stored text or fragment IDs.
        for n in self.groups or ([self.PAPER] if self.estimate['pages'] else []):
            group = self.groups.get(n)
            if group and (group['overview'] or any(not self.groups[c]['overview'] for c in group['children'])):
                continue
            key = whole_key if n == self.PAPER else self._work(n)
            result = self.saved.get(key)
            if not result:
                self._restore_record(n)
                continue
            self.attempts[n] = self.records[key][0] if key in self.records else max(1, self._prior_record(n)[0])
            self.estimate['hits'] += 1
            if group and group['level']:
                group['overview'] = result
                continue
            overview = result['overview']
            if group:
                group['overview'] = dict(overview, gaps=sorted(group['gaps'] + overview['note_gaps']))
            else:
                self.overview = overview
                self._restore_local_errors()
            for page in self._pages(n):
                parts = fragments(self.texts[page], f'@{self.document_id}:{page}')
                refs = {c['quote'] for item in overview.values() if isinstance(item, dict)
                        for c in item.get('citations', []) if c['page'] == page}
                self.references[page] = {k: v for k, v in parts.items() if v.strip() in refs}
                self.attempts[page] = self.attempts[n]
                # A separate repair may belong to another overview. Only fill a missing note.
                note = result['notes'].get(str(page))
                repaired = note is None
                if repaired:
                    note = self.saved.get(self._work(page))
                    if note is None:
                        _, last = self._prior_record(page)
                        self._page_error(page, last or result['errors'][str(page)])
                        continue
                    self._restore_record(page)
                    self.estimate['hits'] += 1
                self._restore_note(page, parts, note)
                if repaired:
                    self._repair_dependencies(page)
        if self.groups:
            self.overview = self.groups[next(reversed(self.groups))]['overview']
        if self.overview and self.evidence:
            plan = self.saved.get(self._work(0))
            if plan:
                self.attempts[0] = 1
                self.estimate['hits'] += 1
                self._accept_map(Paths(**plan))
            self._restore_record(0)

    def _estimate_remaining(self):
        retries = self.estimate['retries'] = {}
        if self.cache_error:
            self.estimate.update(remaining_min=0, remaining_max=0)
            return
        for n, error in self.errors.items():
            if (n <= 0 and error['retryable'] and self.attempts[n] < 3
                    and error['code'] not in ('INTERRUPTED', 'HTTP_401', 'HTTP_403')):
                retries[n] = 3 - self.attempts[n]
        extra = sum(retries.values()) - len(retries)
        left = 0
        if self.paths:
            left = len(self.paths['steps']) - len(self.lesson_attempts)
        elif self.estimate['pages']:
            # Groups are in child-first order. Count the first retry, then only its remaining allowance.
            blocked = self.errors.keys() - retries.keys()
            for key, group in self.groups.items():
                if blocked.intersection(group['children']):
                    blocked.add(key)
            left = sum((k not in self.attempts or k in retries) and k not in blocked
                       for k in self.groups or [self.PAPER])
            if (not any(k <= 0 for k in blocked) and
                    (not self.overview or (self.evidence and not self.overview['missing_core']))):
                self.estimate.update(remaining_min=left + 2, remaining_max=left + extra + 33)
                return
        self.estimate.update(remaining_min=left, remaining_max=left + extra)

    def _target(self):
        return getattr(self.client, 'base_url', None), self.model

    def _parts(self, n, text, image):
        parts = fragments(text, f'@{self.document_id}:{n}')
        layer = json.dumps(dict(page=n, fragments=parts), ensure_ascii=False)
        return [{'type': 'text', 'text': layer},
                {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + image}}]

    def image(self, page, revision):
        if self.purged:
            raise ValueError
        # The browser still has the last response's revision while work is in flight.
        if revision != self.image_revision:
            self.check_revision(revision)
        return self.doc.image(page)

    async def act(self, intent, *, revision, **args):
        """Apply one explicit intent to this revision; never queue another paid action."""
        if self.purged:
            raise ValueError
        if intent == 'budget':
            # One document-scoped revision for edits, independent of progress in an in-flight request.
            if revision != self.budget_revision or self._busy not in (False, 'prepare', 'batch', 'next', 'retry', 'lesson'):
                raise ValueError
            self._authorize(False, billable=False)
            self._set_budget(args)
            return self._progress(check_capacity=True)
        if args.get('budget_revision', self.budget_revision) != self.budget_revision:
            raise ValueError
        if intent == 'purge':
            if (args.get('confirm') is not True or not self.cache or
                    revision != self.revision and not (self._busy and revision == self.active_revision)):
                raise ValueError
            try:
                self.cache.save(purge=True)
            except Exception:
                return dict(error=failure(Issue('CACHE_CLEAR', '清除失敗，未能確認刪除', '請檢查權限與儲存空間'), '快取'))
            self.purged, self.consented = True, False
            self.conversation.clear()
            self.revision = self.image_revision = secrets.token_urlsafe(18)
            return self.state()
        if intent == 'route' and self.paths:
            # A completed lesson may have rotated the budget before its response reaches the tab.
            if revision != self.route_revision:
                self.check_revision(revision)
            return deepcopy(select_route(self.paths, **args))
        self.check_revision(revision)
        if intent == 'clear' and self.consented and self._busy in (False, 'ask'):
            self.conversation.clear()
            self.revision = secrets.token_urlsafe(18)
            return self._progress(check_capacity=True)
        if self._busy:
            raise ValueError
        self._busy, self.active_revision = intent, revision
        try:
            if intent == 'preflight':
                await self._preflight()
                return self.state()
            if intent == 'consent':
                self._consent(args)
                return self.state()
            if not self.consented or self.destination != self._target():
                raise ValueError
            self.image_revision = revision
            page, step, allow = args.get('page'), args.get('step'), args.get('allow', False)
            if intent == 'prepare':
                return await self._prepare(page, retry=args.get('retry', False))
            if intent == 'batch':
                stopped = await self._batch(page, step, allow=allow)
                return dict(self.state(), stopped=stopped)
            if intent == 'lesson':
                await self._teach(step, allow=allow, attempt=args.get('attempt', 0))
                return self.state()
            if type(page) is not int:
                raise ValueError
            if intent in ('preview', 'ask'):
                question = args.get('question')
                if page not in self.evidence or not isinstance(question, str) or not 1 <= len(question.strip()) <= 1000:
                    raise ValueError
                text_only = args.get('text_only', False)
                if type(text_only) is not bool:
                    raise ValueError
                try:
                    preview, content, ticket = self._question(page, step, question.strip(), text_only)
                except Issue as exc:
                    return dict(error=failure(exc, '追問', page=page, step=step))
                # Bind the exact context, not just a question string. No draft is retained in Reader.
                preview['approval'] = sha256(f"{revision}:{step}:{content[0]['text']}".encode()).hexdigest()
                if intent == 'preview':
                    return preview
                if preview['approval'] != args.get('approval'):
                    raise ValueError
                self._authorize(allow)
                answer = pair = None
                try:
                    error = None if text_only else await self._images(content, preview['pages'], 1)
                    if error:
                        return dict(error=dict(error, stage='追問', step=step))
                    self.check_revision(revision)
                    self._charge(allow)
                    data = await self._complete(TEXT_QA if text_only else QA, content, Answer)
                    if text_only and data.visuals:
                        raise Issue('SOURCE_PAGE', '精簡文字追問未提供圖片，無法核對圖表解讀', '請核對原頁')
                    answer = self._checked(data, preview['pages']) if data.citations else None
                    if answer and not answer.get('omitted'):
                        if not self._supported(data, answer, preview):
                            answer = None
                        elif data.intent in ('compare', 'continue'):
                            pair = data.targets
                    result = dict(answer=answer)
                except Exception as exc:
                    error = failure(exc, '追問', page=page, step=step)
                    if error['code'] == 'HTTP_413':
                        error['message'] = '服務拒絕過大的追問，已計 1 次，未自動重送'
                        error['action'] = ('請減少指定頁數或檢查服務請求大小限制' if text_only else
                                           '請選「精簡文字」，重新預覽並確認送出；新請求另計 1 次')
                    result = dict(error=error)
                if self.conversation.finish(ticket, answer, pair=pair):
                    self.revision = secrets.token_urlsafe(18)
                else:
                    result = dict(discarded=True)
                return dict(**result, **self._progress(check_capacity=True))
            if intent == 'retry':
                # Retrying while paused must not implicitly resume unrelated work.
                paused = page in self.groups or self._progress()['next_action'] is not None
                await self._advance(page, allow=allow, approval=args.get('approval'))
                return dict(self.state(), stopped=paused or _stop(self.errors.get(page)))
            if intent != 'next' or page != self._progress()['pending']:
                raise ValueError
            await self._advance(allow=allow)
            return self.state()
        finally:
            self._busy = False
            self.active_revision = None

    async def _preflight(self):
        if self.estimate is not None:
            return
        for n in range(self.checked_pages + 1, min(self.checked_pages + self.BATCH_SIZE, self.doc.count) + 1):
            pair = await self._pair(n, 1)
            if isinstance(pair, dict):
                self.local_errors[n] = pair
            else:
                raw = json.dumps(self._parts(n, *pair), ensure_ascii=False, separators=(',', ':')).encode()
                self.pairs[n] = sha256(raw).digest()
                self.payload_bytes += len(raw) - 1
                text, image = pair
                self.fingerprints[n] = digest(pair)
                if self.cache:
                    self.texts[n] = text
                self.sizes[n] = (len(raw) - 1, len(image))
                self.text_chars += len(pair[0])
                self.image_chars += len(pair[1])
            self.checked_pages = n
        if self.checked_pages == self.doc.count:
            self.revision = secrets.token_urlsafe(18)  # Consent must refer to the completed estimate.
            pages = self.doc.count - len(self.local_errors)
            url, model = self.destination
            origin = str(url.copy_with(path='/', query=None, fragment=None, username='', password='')).rstrip('/') if isinstance(url, httpx.URL) else '本機模擬'
            capacity = self._capacity(WHOLE, pages, max(0, self.payload_bytes - 1), self.image_chars)
            if pages and self.records:
                self._recover_leaf_failures()
            prior_leaf = pages == 1 and (self._leaf_key(self.pairs) in self.records or self._leaf_key(self.pairs) in self.saved)
            strategy = 'empty' if not pages else 'split' if pages > 1 or prior_leaf or capacity['reason'] else 'whole'
            # A capacity limit applies to new requests, not a verified overview and repaired notes.
            whole_key = self._cached_whole_key() if self.saved and pages else None
            if strategy == 'split' and not whole_key:
                self._plan()
                work = len(self.groups)
            else:
                work = int(pages > 0)
            self.estimate = dict(pages=self.doc.count - len(self.local_errors), paired=pages,
                                 errors=self.local_errors, text_chars=self.text_chars,
                                 image_base64_chars=self.image_chars, hits=len(self.evidence), destination=origin, model=model,
                                 **capacity, strategy=strategy, min_calls=work + 2 if work else 0,
                                 max_calls=work + 33 if work else 0)
            if self.cache:
                self._recover(whole_key)
            self._estimate_remaining()

    def _plan(self):
        def group(level, pages, children=(), **capacity):
            key = -2 - len(self.groups)
            self.groups[key] = dict(level=level, pages=pages, children=children, overview=None, **capacity)
            return key

        # Old successful groups are read-only leaves. Match the original work key, not just page numbers.
        restored = {}
        for key, result in self.saved.items():
            if not isinstance(result, dict) or 'notes' not in result:
                continue
            overview = result['overview']
            pages = overview['pages']
            if not all(p in self.pairs for p in pages):
                continue
            gaps = [p for p in overview['gaps'] if p not in overview['note_gaps']]
            if key in (self._leaf_key(pages, gaps), self._leaf_key(pages), self._work(self.PAPER, covered=pages)):
                restored[pages[0]] = pages, key
        # A successful repair after failed preflight belongs to the map, not to the original overview.
        covered = {p for pages, _ in restored.values() for p in pages}
        extras = {p for p in self.sizes if p not in covered and self.saved.get(self._work(p))}
        # Never split a verified, non-contiguous group to backfill a previously excluded page.
        for pages, _ in restored.values():
            for p in range(pages[0], pages[-1]):
                if (p in self.pairs and p not in covered and p not in extras
                        and not any(key in self.records for key in self._analysis_keys(p))):
                    issue = Issue('PDF_GAP', '舊概覽未含此頁，未送出', '請單獨確認補送本頁')
                    self.local_errors[p] = failure(issue, 'PDF', page=p)
                    del self.pairs[p]
        numbers = [p for p in self.sizes if p not in extras and p not in self.local_errors]
        if not numbers:
            numbers, extras = list(self.sizes), set()
        for p in extras:
            parts = fragments(self.texts[p], f'@{self.document_id}:{p}')
            self._restore_note(p, parts, self.saved[self._work(p)])
            self.attempts[p] = 1
            self._restore_record(p)

        # A later successful leaf may fill a hole inside an older group without splitting that group.
        remaining = set(numbers)
        for n in numbers:
            if n not in remaining:
                continue
            pages, saved_key = restored.get(n, ([n], None))
            if not remaining.issuperset(pages):
                pages, saved_key = [n], None
            remaining.difference_update(pages)
            raw, images = map(sum, zip(*(self.sizes[p] for p in pages)))
            cap = self._capacity(WHOLE, len(pages), raw - 1, images)
            if cap['reason'] and not saved_key:
                issue = Issue('PDF_CAPACITY', cap['reason'] + '，單頁仍超限，未送出',
                              '保留原頁，請檢查容量', retryable=False)
                self.local_errors[n] = failure(issue, 'PDF', page=n)
            else:
                key = group(0, pages, **cap)
                if saved_key:
                    self.leaf_keys[key] = saved_key

        # Each paid merge replaces exactly two siblings. An odd tail carries forward for free.
        frontier, depth = list(self.groups), 0
        while len(frontier) > 1:
            depth += 1
            parents = []
            for i in range(0, len(frontier) - 1, 2):
                children = frontier[i:i + 2]
                pages = sorted(p for key in children for p in self.groups[key]['pages'])
                parents.append(group(depth, pages, children))
            frontier = parents + (frontier[-1:] if len(frontier) % 2 else [])
        for key, item in self.groups.items():
            pages = item['pages']
            # The root covers the whole PDF, including unreadable first or last pages.
            span = range(1, self.doc.count + 1) if key == frontier[0] else range(pages[0], pages[-1] + 1)
            item['gaps'] = [p for p in span if p in self.local_errors or p in extras]

    def _capacity(self, instruction, pages, payload_bytes, image_chars):
        # Include JSON escaping, IDs, instructions and the full data URLs, not just the PDF size.
        envelope = dict(model=self.model, messages=[{'role': 'system', 'content': RULES + instruction},
                                                    {'role': 'user', 'content': []}])
        size = len(json.dumps(envelope, ensure_ascii=False, separators=(',', ':')).encode()) + payload_bytes
        tokens = (size - image_chars + 2) // 3 + pages * 2048
        reserve = 6144 if instruction == TEACH else 2048 + pages * 512
        reasons = []
        if pages > self.MAX_IMAGES:
            reasons.append(f'圖片超過 {self.MAX_IMAGES} 張')
        if size > self.MAX_BYTES:
            reasons.append(f'請求超過 {self.MAX_BYTES} 位元組')
        if reserve > self.MAX_OUTPUT:
            reasons.append(f'輸出預留超過 {self.MAX_OUTPUT} tokens')
        if tokens + reserve > self.CONTEXT:
            reasons.append(f'輸入加輸出預留超過 {self.CONTEXT} tokens')
        return dict(tokens=tokens, reserve=reserve, request_bytes=size, reason='、'.join(reasons))

    def _set_budget(self, args):
        limit = args.get('limit', self.limit)
        unlimited = args.get('unlimited', self.unlimited)
        if (type(limit) is not int or not 0 <= limit <= 10000 or type(unlimited) is not bool
                or unlimited and not self.unlimited and args.get('confirm') is not True):
            raise ValueError
        self.limit, self.unlimited = limit, unlimited
        self.budget_revision = secrets.token_urlsafe(18)

    def _consent(self, args):
        if (self.cache_error or not self.estimate or not self.estimate['pages'] or self.destination != self._target()
                or self.consented or 'limit' not in args):
            raise ValueError
        self._set_budget(args)
        self.consented = True
        if self.groups:
            self._restore_local_errors()
        self.revision = secrets.token_urlsafe(18)

    @property
    def _remaining(self):
        return float('inf') if self.unlimited else max(0, self.limit - self.used)

    @property
    def _needs_allow(self):
        return self.consented and self._remaining == 0

    def _budget(self):
        return dict(revision=self.revision, consented=self.consented, used=self.used, limit=self.limit,
                    unlimited=self.unlimited, budget_revision=self.budget_revision, needs_allow=self._needs_allow)

    def _authorize(self, allow, *, billable=True):
        if self.cache_error or self.destination != self._target() or not self.consented or allow is not (billable and self._needs_allow):
            raise ValueError

    def _charge(self, allow, n=None, *, lesson=False):
        # No await between authorization and debit, even in a concurrent batch.
        self._authorize(allow)
        if allow:
            self.limit = self.used + 1
        if self.cache:
            saved_records = {k: v.copy() for k, v in self.records.items()} if n is not None else None
            if n is not None:
                self._record(n, lesson=lesson, sending=True)
            self.cache.used = self.used + 1
            if not self._save():
                self.cache.used = self.used
                if saved_records is not None:
                    self.records.clear()
                    self.records.update(saved_records)
                raise ValueError
        self.used += 1

    def _batch_size(self):
        return min(self.BATCH_SIZE, max(1, self._remaining))

    def _progress(self, *, check_capacity=False):
        pending = None
        if self.groups and not self.overview:
            pending = next((n for n, g in self.groups.items() if n not in self.attempts
                            and all(self.groups[c]['overview'] for c in g['children'])), None)
        elif self.PAPER not in self.attempts and (not self.estimate or self.estimate['strategy'] == 'whole'):
            pending = self.PAPER
        elif (self.evidence and self.overview and not self.overview['missing_core']
              and not self.paths and 0 not in self.errors):
            pending = 0  # ID 0 is reserved for the map, never a citation.
        # Schedule all unique concepts, including those outside every recommended route. Failures need an explicit retry.
        total = len(self.paths['steps']) if self.paths else 0
        pending_lesson = next((i for i in range(1, total + 1) if i not in self.lesson_attempts), None)
        if self.cache_error:
            pending = pending_lesson = None
        remaining = total - len(self.lesson_attempts)
        eta = None
        if pending in self.groups:
            level = self.groups[pending]['level']
            samples = self.timings.get(level)
            if samples:
                left = sum(g['level'] == level and n not in self.attempts and
                           all(self.groups[c]['overview'] for c in g['children']) for n, g in self.groups.items())
                eta = sum(samples) / len(samples) * left
        if remaining and self.waves:
            included = min(remaining, self._remaining)
            batches = (included + self.BATCH_SIZE - 1) // self.BATCH_SIZE
            eta = self.elapsed / self.waves * (batches + remaining - included)
        billable = pending_lesson is not None or pending is not None
        if check_capacity and self._needs_allow:
            # A local capacity failure must not ask for overage approval.
            try:
                if pending == 0:
                    self._map_context()
                elif pending in self.groups and self.groups[pending]['level']:
                    self._merge_context(self.groups[pending])
            except Issue:
                billable = False
        if check_capacity and self._needs_allow and pending_lesson is not None:
            _, reason = self._lesson_input(self._step(pending_lesson))
            billable = not reason
        action = None
        if pending is not None or pending_lesson is not None:
            action = 'batch' if pending_lesson or (billable and pending != 0) else 'next'
        return dict(count=self.doc.count, pending=pending, pending_lesson=pending_lesson, pending_billable=billable,
                    next_action=action, checked=self.checked_pages, eta=eta, **self._budget())

    @property
    def generating(self):
        return [i for i in self.lesson_attempts if i not in self.lessons and i not in self.lesson_errors]

    def state(self):
        if self.purged:
            return dict(purged=True, **self._budget())
        if self.estimate:
            self._estimate_remaining()
        # Recommend a single /retry to an active browser loop; never enqueue a paid request here.
        page_blocked = any(n <= 0 and (self.attempts[n] >= 3 or error['code'] in ('INTERRUPTED', 'HTTP_401', 'HTTP_403'))
                           for n, error in self.errors.items())
        page_retry = None
        if self.consented and not page_blocked:
            page_retry = next(iter(self.estimate['retries']), None)
        # HTTP serializes after releasing the session lock. Never share live containers.
        return deepcopy(dict(**self._progress(check_capacity=True), page_retry=page_retry, page_blocked=page_blocked,
                             generating=self.generating, cache_error=self.cache_error,
                             estimate=self.estimate, evidence=self.evidence, overview=self.overview,
                             attempts=self.attempts, errors=self.errors, groups=self.groups, paths=self.paths,
                             map_revision=self.map_revision if self.paths else None,
                             lessons=self.lessons, lesson_attempts=self.lesson_attempts,
                             lesson_errors=self.lesson_errors))

    async def _complete(self, instruction, content, schema):
        if not self.consented:
            raise ValueError
        if schema not in (Whole, Evidence, Teaching, Answer):
            content = json.dumps(content, ensure_ascii=False)
        async with asyncio.timeout(120):
            response = await self.client.chat.completions.create(model=self.model, messages=[
                {'role': 'system', 'content': RULES + instruction}, {'role': 'user', 'content': content}])
        return parse(response, schema)

    def _overview(self, raw, layers):
        result = dict(visuals=[], omitted=0, pages=list(layers))
        for name in ('question', 'difficulty', 'method', 'result', 'limits'):
            item = getattr(raw, name)
            result[name] = None
            if item is None:
                continue
            try:
                claim = Claim(**item)
                pages = set(claim.pages)
                if len(pages) != len(claim.pages) or not pages <= layers.keys():
                    raise unknown_id()
                refs = []
                for key in dict.fromkeys(claim.citations):
                    page = next((p for p in pages if key in layers[p]), None)
                    if page is None:
                        raise unknown_id()
                    refs.append(dict(page=page, quote=substantive(layers[page][key].strip())))
                if {c['page'] for c in refs} != pages:
                    raise unknown_id()
                result[name] = dict(text=claim.text, citations=refs)
            except (TypeError, ValidationError, Issue):
                result['omitted'] += 1
        for item in raw.visuals:
            try:
                visual = Visual(**item)
                if visual.page not in layers or (visual.clarity != '確值' and re.search(r'\d', visual.reading)):
                    raise unknown_id()
                result['visuals'].append(visual.model_dump())
            except (TypeError, ValidationError, Issue):
                result['omitted'] += 1
        result['critique'] = None
        try:
            critique = OverviewCritique(**raw.critique)
            # Reuse exactly one checked claim, never a second model-authored paraphrase.
            if result[critique.target]:
                result['critique'] = critique.model_dump()
        except (TypeError, ValidationError):
            result['omitted'] += 1
        result['missing_core'] = not all(result[k] for k in ('question', 'method', 'result'))
        return result

    def _understand(self, pairs):
        content, layers = [], {}
        for n, pair in pairs.items():
            parts = self._parts(n, *pair)
            raw = json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()
            if n in self.pairs and sha256(raw).digest() != self.pairs[n]:
                raise Issue('PDF_CHANGED', '預檢圖文已變更，未送出', '請重新選檔與確認', retryable=False)
            content.extend(parts)
            layers[n] = json.loads(parts[0]['text'])['fragments']
        return content, layers

    def _accept_whole(self, data, layers, pairs, work):
        notes = {entry.page: entry.note for entry in data.pages}
        if len(notes) != len(data.pages) or notes.keys() != layers.keys():
            raise Issue('SOURCE_PAGE', '合讀回覆頁序重複、遺漏或不符', '無法確認覆蓋範圍，請核對原頁')
        overview = self._overview(data.overview, layers)
        self.attempts.update(dict.fromkeys(layers, self.attempts[work]))
        group = self.groups.get(work)
        if group:
            group['overview'] = overview
            # Keep verified source fragments even if individual notes fail.
            for page, parts in layers.items():
                quotes = {ref['quote'] for value in overview.values() if isinstance(value, dict)
                          for ref in value.get('citations', []) if ref['page'] == page}
                self.references[page] = {k: v for k, v in parts.items() if v.strip() in quotes}
        else:
            self.overview = overview
            self._restore_local_errors()
        for n, raw in notes.items():
            try:
                try:
                    note = Evidence(**raw)
                except (TypeError, ValidationError) as exc:
                    field = exc.errors(include_input=False)[0]['loc'][0] if isinstance(exc, ValidationError) else None
                    label = field if field in Evidence.model_fields else '結構'
                    raise Issue('MODEL_FIELDS', f'欄位 {label} 缺漏或型別錯誤', '請確認單頁證據格式') from None
                self._accept_note(n, pairs[n][0], layers[n], note)
            except Issue as exc:
                self._page_error(n, failure(exc, '頁面證據', page=n))
        if group:
            # Overview claims remain anchored to the original fragments, even after note repair.
            missing = [p for p in layers if p not in self.evidence or self.evidence[p].get('omitted')]
            overview.update(gaps=sorted(group['gaps'] + missing), note_gaps=missing)
        else:
            overview.update(gaps=sorted(self.local_errors), note_gaps=[])

    def _accept_note(self, n, text, parts, data):
        selected = {}

        def resolve(ref):
            if ref in parts:
                quote = substantive(parts[ref].strip())
                selected.setdefault(quote, ref)
                return quote
            raise unknown_id()

        note = grounded(data, resolve)
        if note.get('omitted'):
            # Page prose has one shared citation set: keep verified quotes, not ambiguous claims.
            for field in ('question', 'motivation', 'mechanism', 'figures', 'conditions', 'limits'):
                note[field] = '引文不完整，已隱藏說法'
        quotes = [selected[quote] for quote in note['quotes']]
        self.sources[n] = dict(page=n, fragments=parts, evidence=dict(note, quotes=quotes))
        self.evidence[n] = note
        self.texts[n] = text
        # Successful pages are immutable. Each new success invalidates the old map and its lesson IDs.
        self.paths = None
        self.conversation.clear()
        work = len(self.groups) or 1
        self.estimate.update(min_calls=work + 2, max_calls=work + 33)
        self.lessons.clear()
        self.lesson_attempts.clear()
        self.lesson_errors.clear()
        self.errors.pop(0, None)
        self.attempts.pop(0, None)

    def _check_context(self, instruction, context, reserve=2048):
        # Unlike image requests, user content is itself a JSON-encoded string.
        payload = json.dumps(json.dumps(context, ensure_ascii=False), ensure_ascii=False).encode()
        cap = self._capacity(instruction, 0, len(payload) - 2, 0)
        if cap['reason'] or cap['tokens'] + reserve > self.CONTEXT or reserve > self.MAX_OUTPUT:
            reason = cap['reason'] or '輸入加輸出預留超限'
            if instruction == MERGE:
                raise Issue('MERGE_STALLED', '無法收斂：相鄰兩組已無法合併，' + reason,
                            '未送出，請查看分組與原頁', retryable=False)
            raise Issue('INPUT_CAPACITY', reason + '，未送出', '請查看已完成的概覽及原頁', retryable=False)

    def _merge_context(self, group):
        children = [self.groups[c]['overview'] for c in group['children']]
        pages = group['pages']
        if sorted(p for child in children for p in child['pages']) != pages or len(set(pages)) != len(pages):
            raise Issue('SOURCE_PAGE', '下層覆蓋不一致', '請核對分組與原頁', retryable=False)
        layers, notes = {}, []
        for p in pages:
            layers[p] = self.references[p].copy()
            if p in self.sources:
                source = self.sources[p]
                notes.append(dict(page=p, **source['evidence']))
                for key in source['evidence']['quotes']:
                    layers[p][key] = source['fragments'][key]
        missing = [p for child in children for p in child['note_gaps']]
        context = dict(groups=children, fragments=layers, notes=notes,
                       gaps=sorted(group['gaps'] + missing), note_gaps=missing)
        self._check_context(MERGE, context, 2048 + len(pages) * 4)
        return context

    def _fallback(self, n):
        group, error = self.groups.get(n), self.errors[n]
        if not group or not group['level'] or self.attempts[n] != 3:
            return
        # Older ledgers collapse all third failures to retryable=False. Only known retryable causes qualify.
        code = error['code']
        if not (error['transient'] or code in ('SOURCE_PAGE', 'MODEL_JSON', 'MODEL_FIELDS', 'MODEL_EMPTY',
                                              'MODEL_LENGTH', 'MODEL_STOP', 'MODEL_RESPONSE')):
            return
        try:
            ctx = self._merge_context(group)
        except Issue as exc:
            self.errors[n] = failure(exc, '整合')
            return
        pages = group['pages']
        if (ctx['note_gaps'] or len(ctx['notes']) != len(pages) or
                any(not note['quotes'] or note.get('omitted') for note in ctx['notes'])):
            self.errors[n] = dict(error, retryable=False, action='已達三次上限，兩側筆記或引文不完整，無法備援，請先修復缺證頁')
            return
        # No generated summary. Parent and map contexts already attach every original note and verified quote.
        core = ('question', 'method', 'result')
        sections = [section for child in ctx['groups'] for section in child.get('sections', [child])]
        group['overview'] = dict(fallback=code, pages=pages, gaps=ctx['gaps'], note_gaps=[], visuals=[],
                                 sections=sections, omitted=0,
                                 missing_core=not all(any(s.get(k) for s in sections) for k in core))
        del self.errors[n]

    async def _merge(self, n, group, allow):
        context = self._merge_context(group)
        children, layers = context['groups'], context['fragments']
        self._charge(allow, n)
        data = await self._complete(MERGE, context, Integration)
        if data.pages != group['pages']:
            raise Issue('SOURCE_PAGE', '整合回覆頁序重複、遺漏或不符', '請核對分組與原頁')
        overview = self._overview(data.overview, layers)
        overview.update(gaps=context['gaps'], note_gaps=context['note_gaps'])
        # _fallback flattens nested sections; only their unchanged, verified objects qualify.
        originals = [v for child in children for section in child.get('sections', [child]) for v in section['visuals']]
        for visual in overview['visuals'].copy():
            if visual not in originals:
                overview['visuals'].remove(visual)
                overview['omitted'] += 1
        cited = {ref['page'] for item in overview.values() if isinstance(item, dict) for ref in item.get('citations', [])}
        cited.update(v['page'] for v in overview['visuals'])
        if any(cited.isdisjoint(child['pages']) for child in children):
            raise Issue('SOURCE_PAGE', '整合缺少其中一組的證據定位', '請核對兩組引文與圖表來源')
        group['overview'] = overview

    def _map_context(self):
        notes = [{'page': n, **self.evidence[n]} for n in sorted(self.evidence)]
        context = dict(overview=self.overview, notes=notes)
        self._check_context(MAP, context)
        return context

    async def _build_map(self, allow):
        context = self._map_context()
        self._charge(allow, 0)
        plan = await self._complete(MAP, context, Paths)
        self._accept_map(plan)
        self._remember(0, plan.model_dump())

    def _accept_map(self, plan):
        for item in plan.steps:
            if len(item.pages) != len(set(item.pages)) or not set(item.pages) <= self.evidence.keys():
                raise Issue('SOURCE_PAGE', '地圖頁碼重複或不在成功頁', '請確認缺頁，亦可改讀逐頁證據')
        self.paths = build_routes(plan.model_dump())
        self.map_revision = self.route_revision = self.revision
        self.conversation.clear()
        planned = (len(self.groups) or 1) + 1 + len(self.paths['steps'])
        self.estimate.update(min_calls=planned, max_calls=planned)
        self.elapsed = self.waves = 0
        for i in range(1, len(self.paths['steps']) + 1):
            self._restore_lesson(i)

    def check_revision(self, revision):
        if revision != self.revision:
            raise ValueError

    def _step(self, i):
        if not self.paths or type(i) is not int or not 1 <= i <= len(self.paths['steps']):
            raise ValueError
        return self.paths['steps'][i - 1]

    def _checked(self, data, pages):
        def resolve(cite):
            if isinstance(cite, str):
                for n in pages:
                    parts = self.sources[n]['fragments']
                    if cite in parts:
                        return dict(page=n, quote=substantive(parts[cite].strip()))
                raise unknown_id()
            if cite.page not in pages:
                raise Issue('SOURCE_PAGE', '引用頁碼不在本次提供的成功頁', '請核對 PDF 頁序或縮小提問範圍')
            return dict(page=cite.page, quote=verified(self.texts[cite.page], cite.quote))

        checked = grounded(data, resolve)
        if not checked.get('omitted'):
            cited = {ref['page'] for ref in checked['citations']}
            for visual in data.visuals:
                if visual.page not in cited or (visual.clarity != '確值' and re.search(r'\d', visual.reading)):
                    raise Issue('SOURCE_PAGE', '圖表頁序或可辨程度不符', '請核對原圖')
        return checked

    def _named_pages(self, question):
        numbers = r'\d{1,6}(?:\s*(?:[、,，和與及]|and)\s*(?:第\s*)?\d{1,6})*'
        english = rf'(?<![a-z\d_])(?:pp?\.?\s*|pages?\s+)({numbers})(?![a-z\d_])'
        groups = re.findall(rf'第\s*({numbers})\s*頁|{english}', question, re.I)
        return [int(n) for zh, en in groups for n in re.findall(r'\d+', zh or en)]
    def _supported(self, data, answer, preview):
        """Validate the model's declared intent against only the approved input and checked evidence."""
        named = set(self._named_pages(preview['question']))
        targets = set(data.targets)
        cited = {ref['page'] for ref in answer['citations']}
        if data.intent == 'other':
            return not targets and len(named) < 2 and named <= cited
        if len(targets) != len(data.targets) or not named <= targets <= cited:
            return False
        if data.intent == 'same_page':
            return targets == (named or {preview['pages'][0]}) and len(targets) == 1
        if data.intent == 'continue':
            history = preview['history']
            return bool(history) and data.targets == history[-1].get('pair')
        return data.intent == 'compare' and len(targets) >= 2 and (len(named) < 2 or targets == named)
    def _question(self, page, step, question, text_only):
        focus = self._step(step) if step is not None else None
        named = self._named_pages(question)
        if text_only:
            if any(n not in self.evidence for n in named):
                raise Issue('SOURCE_PAGE', '指定頁沒有可用證據，未送出', '請核對 PDF 頁序與筆記')
            return self.conversation.plan(page=page, step=step, question=question, focus=None,
                                          pages=list(dict.fromkeys([page, *named])), sources=self.sources,
                                          sizes=self.sizes, capacity=self._capacity, explicit=named, text_only=True)
        # Local lexical retrieval: match English terms in text and Chinese bigrams in page notes.
        terms = set(re.findall(r'(?=([一-鿿]{2}))', question))
        terms.update(re.findall(r'[a-z0-9]+', question.lower()))

        def score(n):
            haystack = (self.texts[n] + ' '.join(map(str, self.evidence[n].values()))).lower()
            return sum(term in haystack for term in terms)

        explicit = [n for n in named if n in self.evidence]
        ranked = sorted(self.evidence, key=lambda n: (-score(n), n))  # Ignore model completion order on ties.
        related = focus['pages'] if focus else []
        # Six is a retrieval target, never a cutoff for explicit or merged concept pages.
        required = list(dict.fromkeys([page, *explicit, *related]))
        pages = list(dict.fromkeys([*required, *ranked]))[:max(6, len(required))]
        return self.conversation.plan(page=page, step=step, question=question, focus=focus and focus['question'],
                                      pages=pages, sources=self.sources, sizes=self.sizes, capacity=self._capacity,
                                      explicit=explicit)

    async def _images(self, content, pages, attempt):
        for pos, n in enumerate(pages, 1):
            pair = await self._pair(n, attempt)
            if isinstance(pair, dict):
                return pair
            parts, _ = self._understand({n: pair})
            content[pos] = parts[1]

    def _lesson_input(self, step):
        pages = step['pages']
        context = dict(overview=self.overview, question=step['question'], hurdle=step['hurdle'],
                       sources=[self.sources[n] for n in pages],
                       prerequisites=[self.paths['steps'][n - 1]['question'] for n in step['requires']])
        content = [dict(type='text', text=json.dumps(context, ensure_ascii=False))]
        # Plan with empty URLs and known base64 lengths before loading potentially oversized images.
        content.extend(dict(type='image_url', image_url=dict(url='data:image/png;base64,')) for _ in pages)
        images = sum(self.sizes[n][1] for n in pages)
        payload = len(json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode()) - 2 + images
        return content, self._capacity(TEACH, len(pages), payload, images)['reason']

    async def _teach(self, i, *, allow, attempt=0):
        step = self._step(i)
        if i in self.lessons:
            return
        # A lost response or another tab must not silently retry a billable failure.
        if type(attempt) is not int or attempt != self.lesson_attempts.get(i, 0):
            raise ValueError
        if i in self.lesson_errors and not self.lesson_errors[i]['retryable']:
            raise ValueError
        pages = step['pages']
        content, reason = self._lesson_input(step)
        self._authorize(allow, billable=not reason)
        budget = self.budget_revision
        self.lesson_attempts[i] = self._next_attempt(i, lesson=True)
        try:
            if reason:
                raise Issue('INPUT_CAPACITY', '雙程度教學與必要圖文超限：' + reason + '，未送出',
                            '保留其他步驟，請核對原頁', retryable=False)
            error = await self._images(content, pages, self.lesson_attempts[i])
            if error:
                self.lesson_errors[i] = dict(error, stage='教學', step=i)
                self._record(i, lesson=True)
                return
            if budget != self.budget_revision and (allow or self._needs_allow):
                # No request was sent. Discard the provisional attempt, not a prior failure.
                if attempt:
                    self.lesson_attempts[i] = attempt
                else:
                    self.lesson_attempts.pop(i)
                return
            self._charge(allow, i, lesson=True)
            if self._needs_allow:
                self.route_revision = self.revision
                self.revision = secrets.token_urlsafe(18)
            data = await self._complete(TEACH, content, Teaching)
            lesson = self._checked(data.lesson, pages) if data.lesson else None
            if lesson and not lesson.get('omitted'):
                if {ref['page'] for ref in lesson['citations']} != set(pages):
                    raise Issue('SOURCE_PAGE', '教學缺少相關頁的引文', '請核對各頁依據')
                if (lesson['result'] == lesson['analysis'] or lesson['conclusion'] == lesson['judgment']
                        or lesson['method_focus'] == lesson['result_focus']):
                    raise Issue('MODEL_FIELDS', '雙程度推理、結論或目的重點重複', '請確認模型能分別講解')
                distinguish_openings(lesson)
            self.lessons[i] = lesson
            self.lesson_errors.pop(i, None)
            self._remember(i, lesson, lesson=True)
        except Exception as exc:
            self.lesson_errors[i] = failure(exc, '教學', step=i, attempts=self.lesson_attempts[i])
        # Cancellation must leave the durable INTERRUPTED marker, not a successful attempt.
        self._record(i, lesson=True)

    async def _pair(self, n, attempt):
        try:
            text, image = await self.doc.pair(n)
            if not text.strip():
                raise Issue('PDF_NO_TEXT', '無可用文字，未送出', '請檢查文字層', retryable=False)
            if not image.strip():
                raise Issue('PDF_IMAGE', '缺整頁圖片，未送出', '請檢查原頁')
            return text, image
        except Exception as exc:
            return failure(exc, 'PDF', page=n, attempts=attempt)

    def _pages(self, page):
        if page in self.groups:
            group = self.groups[page]
            return [] if group['level'] else group['pages']
        return self.pairs.keys() if page == self.PAPER else {page}

    async def _prepare(self, page, *, retry=False):
        if type(page) is not int or type(retry) is not bool or not page:
            raise ValueError
        if retry:
            if not self.errors.get(page, {}).get('retryable'):
                raise ValueError
        elif page != self._progress()['pending']:
            raise ValueError
        pages = self._pages(page)
        if len(pages) > 1:
            raise ValueError  # Never send a cached multi-page group.
        attempt = self._next_attempt(page)
        if self.prepared.keys() != set(pages):
            self.prepared.clear()
            for n in pages:
                self.prepared[n] = await self._pair(n, attempt)
                if page > 0 and n not in self.pairs and isinstance(self.prepared[n], tuple):
                    self.fingerprints[n] = digest(self.prepared[n])
                    prior, error = self._prior_record(n)
                    attempt = max(attempt, prior)
                    if error and not error['retryable']:
                        # Replacing the pair removes its lookup keys; keep the verified count with the local error.
                        self.prepared[n] = dict(error, attempts=attempt)
        if page > 0 and not isinstance(self.prepared[page], dict):
            pair = self.prepared[page]
            raw = json.dumps(self._parts(page, *pair), ensure_ascii=False, separators=(',', ':')).encode()
            capacity = self._capacity(PAGE, 1, len(raw) - 2, len(pair[1]))
            if capacity['reason']:
                error = Issue('PDF_CAPACITY', capacity['reason'] + '，未送出', '單頁超限，請核對原頁', retryable=False)
                self.prepared[page] = dict(failure(error, 'PDF', page=page, attempts=attempt), attempts=attempt)
            elif page not in self.pairs:
                # The initial consent excluded this page. Bind its confirmation to the revision and exact pair.
                approval = sha256(self.revision.encode() + sha256(raw).digest()).hexdigest()
                return dict(**capacity, text_chars=len(pair[0]), image_base64_chars=len(pair[1]), approval=approval)
        return {}

    async def _batch(self, page, step, *, allow=False):
        state = self._progress()
        if page is not None:
            if (type(page) is not int or page >= 0 or page != state['pending']
                    or step is not None or self.prepared.keys() != set(self._pages(page))):
                raise ValueError
            await self._advance(allow=allow)
            return (page in self.groups and page in self.errors) or _stop(self.errors.get(page))
        if type(step) is not int or state['pending_lesson'] != step:
            raise ValueError
        items = [i for i in range(step, len(self.paths['steps']) + 1) if i not in self.lesson_attempts]
        stopped = False
        budget = self.budget_revision

        async def send(i):
            nonlocal stopped
            if budget != self.budget_revision and (allow or self._needs_allow):
                stopped = True
            if not stopped:
                await self._teach(i, allow=allow)
                if _stop(self.lesson_errors.get(i)):
                    stopped = True

        start = time.monotonic()
        await asyncio.gather(*(send(i) for i in items[:self._batch_size()]))
        self.elapsed += max(1e-3, time.monotonic() - start)
        self.waves += 1
        return stopped

    async def _advance(self, retry=None, *, allow=False, approval=None):
        progress = self._progress(check_capacity=True) if retry is None else None
        n = progress['pending'] if progress else retry
        if type(n) is not int or retry is not None and not self.errors.get(n, {}).get('retryable'):
            raise ValueError
        self._authorize(allow, billable=retry is not None or progress['pending_billable'])
        if n:
            budget = self.budget_revision
            repair = await self._prepare(n, retry=retry is not None)
            if budget != self.budget_revision and (allow or self._needs_allow):
                return
            if repair.get('approval') != approval:
                raise ValueError
        self.revision = secrets.token_urlsafe(18)
        self.attempts[n] = self._next_attempt(n)
        pairs, self.prepared = self.prepared, {}
        stage = '逐頁分析' if n == self.PAPER else '地圖' if n == 0 else '頁面證據'
        group = self.groups.get(n)
        if group:
            stage = '整合' if group['level'] else '逐頁分析'
            start, used = time.monotonic(), self.used
        try:
            if n:
                for pair in pairs.values():
                    if isinstance(pair, dict):
                        self.attempts[n] = pair.pop('attempts', self.attempts[n])
                        self.errors[n] = pair
                        self._record(n)
                        return
            if group and group['level']:
                await self._merge(n, group, allow)
                self._remember(n, group['overview'])
            elif n < 0:
                content, layers = self._understand(pairs)
                self._charge(allow, n)
                data = await self._complete(WHOLE, content, Whole)
                self._accept_whole(data, layers, pairs, n)
                self._remember(n, dict(overview=group['overview'] if group else self.overview,
                                       notes={str(p): self.evidence.get(p) for p in layers},
                                       errors={str(p): self.errors[p] for p in layers if p in self.errors}))
            elif n:
                content, layers = self._understand(pairs)
                self._charge(allow, n)
                data = await self._complete(PAGE, content, Evidence)
                self._accept_note(n, pairs[n][0], layers[n], data)
                if n not in self.pairs:
                    raw = json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode()
                    self.pairs[n] = sha256(raw).digest()
                    self.sizes[n] = (len(raw) - 1, len(pairs[n][1]))
                self._repair_dependencies(n)
                self._remember(n, self.evidence[n])
            else:
                await self._build_map(allow)
            self.errors.pop(n, None)
        except Exception as exc:
            error = failure(exc, stage, page=n if n > 0 else None, attempts=self.attempts[n])
            if n < 0 and error['code'] == 'HTTP_413' and pairs:
                error['action'] = PAGE_TOO_LARGE
            elif n < 0 and error['code'] in ('HTTP_400', 'HTTP_413', 'HTTP_422', 'MODEL_LENGTH'):
                if group and group['level']:
                    cost = '兩組已是最小整合單位，重新分段需重估各組與整合層'
                else:
                    cost = '單頁不可再分段，請檢查服務容量'
                error['action'] += f'；{cost}'
                if not error['retryable']:
                    error['action'] += '，不自動重送'
            self.errors[n] = error
        self._record(n)
        # Keep the failure ledger intact; never save a fallback as a generated summary.
        if n in self.errors:
            self._fallback(n)
        if n and n not in self.errors:
            # Rebuilt inputs can expose a previously failed merge or map only now.
            if self.cache and not self.overview:
                for parent, item in self.groups.items():
                    if (item['children'] and parent not in self.attempts
                            and all(self.groups[c]['overview'] for c in item['children'])):
                        self._restore_record(parent)
            if self.groups:
                self.overview = self.groups[next(reversed(self.groups))]['overview']
            if self.cache and self.overview and self.evidence:
                self._restore_record(0)
        if group and self.used > used and retry is None:
            self.timings.setdefault(group['level'], []).append(max(1e-3, time.monotonic() - start))
