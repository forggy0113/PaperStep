"""Ephemeral questions for one Reader, never part of the reusable teaching cache."""
from copy import deepcopy
import json

from .issues import Issue
from .teaching import QA, TEXT_QA


class Conversation:
    def __init__(self):
        self.clear()

    def clear(self):
        """Invalidate outstanding plans on explicit clear or evidence/map replacement."""
        self._epoch = object()
        self._turns = []

    def plan(self, *, page, step, question, focus, pages, sources, sizes, capacity, explicit=(), text_only=False):
        question = question.strip()
        scope = ('step', step) if step is not None else ('page', page)
        turns = [(turn, refs) for key, turn, refs in self._turns if key == scope and not text_only]
        while True:
            # Keep a turn and its original pages together. Prose alone cannot support a follow-up.
            related = [n for _, refs in turns for n in refs]
            selected = list(dict.fromkeys([*pages, *related]))
            history = [deepcopy(turn) for turn, _ in turns]
            if text_only:
                context = dict(current=page, question=question, text_only=True,
                               sources=[dict(page=n, fragments=sources[n]['fragments']) for n in selected])
            else:
                context = dict(current=page, question=question, focus=focus,
                               sources=[sources[n] for n in selected], history=history)
            image_pages = [] if text_only else selected
            images = sum(sizes[n][1] for n in image_pages)
            content = [dict(type='text', text=json.dumps(context, ensure_ascii=False))]
            content.extend(dict(type='image_url', image_url=dict(url='data:image/png;base64,')) for _ in image_pages)
            payload = len(json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode()) - 2 + images
            cap = capacity(TEXT_QA if text_only else QA, len(image_pages), payload, images)
            if not cap['reason']:
                preview = dict(question=question, pages=selected, history=history, text_only=text_only, **cap)
                return preview, content, (self._epoch, scope, question, (page, *explicit))
            if not history:
                raise Issue('INPUT_CAPACITY', '追問與必要來源超限：' + cap['reason'] + '，未送出',
                            '請減少指定頁數或核對原頁' if text_only else '可改用「精簡文字」重新預覽', retryable=False)
            turns.pop(0)

    def finish(self, ticket, answer, *, pair=None):
        """Consume a sent plan once. Ignore late results even if IDs were reused."""
        epoch, scope, question, explicit = ticket
        if epoch is not self._epoch:
            return False
        self._epoch = object()
        if not answer or answer.get('omitted') or not answer.get('citations'):
            return True
        prose = {k: answer[k] for k in ('author', 'explain', 'inference')}
        cited = list(dict.fromkeys(citation['page'] for citation in answer['citations']))
        turn = dict(question=question, answer=prose)
        if pair:
            turn['pair'] = list(pair)
        self._turns.append((scope, turn, (*explicit, *cited)))
        del self._turns[:-4]
        return True
