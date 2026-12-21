"""Ephemeral questions for one Reader, never part of the reusable teaching cache."""
from copy import deepcopy
import json

from .issues import Issue
from .teaching import QA


class Conversation:
    def __init__(self):
        self.clear()

    def clear(self):
        """Invalidate outstanding plans on explicit clear or evidence/map replacement."""
        self._epoch = object()
        self._turns = []

    def plan(self, *, page, step, question, focus, pages, sources, sizes, capacity, explicit=()):
        question = question.strip()
        scope = ('step', step) if step is not None else ('page', page)
        turns = [(turn, refs) for key, turn, refs in self._turns if key == scope]
        while True:
            # Keep a turn and its original pages together. Prose alone cannot support a follow-up.
            related = [n for _, refs in turns for n in refs]
            selected = list(dict.fromkeys([*pages, *related]))
            history = [deepcopy(turn) for turn, _ in turns]
            context = dict(current=page, question=question, focus=focus,
                           sources=[sources[n] for n in selected], history=history)
            images = sum(sizes[n][1] for n in selected)
            content = [dict(type='text', text=json.dumps(context, ensure_ascii=False))]
            content.extend(dict(type='image_url', image_url=dict(url='data:image/png;base64,')) for _ in selected)
            payload = len(json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode()) - 2 + images
            cap = capacity(QA, len(selected), payload, images)
            if not cap['reason']:
                preview = dict(question=question, pages=selected, history=history, **cap)
                return preview, content, (self._epoch, scope, question, (page, *explicit))
            if not history:
                raise Issue('INPUT_CAPACITY', '追問與必要圖文超限：' + cap['reason'] + '，未送出',
                            '請縮小提問範圍或核對原頁', retryable=False)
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
