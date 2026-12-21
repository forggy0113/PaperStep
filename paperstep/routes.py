"""Local reading plans. Only Reader schedules work, once per entry in steps."""
from hashlib import sha256


_GOALS = dict(method='輸入如何轉為輸出與設計取捨', result='比較條件、差異與推論範圍')


def _ancestors(steps, i):
    seen = set()
    pending = steps[i]['requires'].copy()
    while pending:
        n = pending.pop()
        if n not in seen:
            seen.add(n)
            pending.extend(steps[n]['requires'])
    return seen


def _order(steps, goal, preferred):
    # At most 32 concepts. Reconsider priority each time a prerequisite becomes available.
    pending = list(dict.fromkeys([*preferred, *steps]))
    pending.sort(key=lambda i: steps[i].get('focus') != goal)
    ordered = []
    while pending:
        i = next(n for n in pending if all(p in ordered for p in steps[n]['requires']))
        pending.remove(i)
        ordered.append(i)
    return ordered


def _selection(steps, order, targets):
    included = set(targets)
    for i in targets:
        included.update(steps[i - 1]['prerequisites'])
    return dict(ids=[i for i in order if i in included], optional=[i for i in order if i not in included],
                prerequisites=[i for i in order if i in included and i not in targets])


def build_routes(plan):
    """Compile a Paths.model_dump() after Reader has checked every source page."""
    groups = {}
    for old, item in enumerate(plan['steps'], 1):
        question = ' '.join(item['question'].split())
        groups.setdefault(question, {})[old] = item
    aliases = {old: i for i, group in enumerate(groups.values(), 1) for old in group}
    warnings = []

    def references(ids, label):
        for n in dict.fromkeys(ids):
            if n not in aliases:
                warnings.append(f'{label}缺少原始概念 {n}，已略過這項參照。')
        return list(dict.fromkeys(aliases[n] for n in ids if n in aliases))

    indexed, repaired = {}, set()
    for i, (question, group) in enumerate(groups.items(), 1):
        items = group.values()
        pages = list(dict.fromkeys(n for item in items for n in item['pages']))
        refs = [n for item in items for n in item['requires']]
        requires = references(refs, f'概念 {i} 的前置')
        if refs != requires:
            repaired.add(i)
        hurdles = dict.fromkeys(item['hurdle'] for item in items)
        focuses = {item.get('focus', 'both') for item in items}
        indexed[i] = dict(next(iter(items)), id=sha256(question.encode()).hexdigest(), pages=pages,
                          requires=requires, hurdle='；'.join(hurdles), focus=focuses.pop() if len(focuses) == 1 else 'both')
    steps = list(indexed.values())
    paths = dict(steps=steps, warnings=warnings)
    # Drop only links on a cycle, not valid dependencies into or out of that cycle.
    ancestors = {i: _ancestors(indexed, i) for i in indexed}
    for i, step in indexed.items():
        for n in step['requires'].copy():
            if i in ancestors[n]:
                warnings.append(f'概念 {i} 與 {n} 有循環，已略過這項前置。')
                step['requires'].remove(n)
                repaired.add(i)

    for i, step in indexed.items():
        step['prerequisites'] = sorted(_ancestors(indexed, i))
    # A model reason can cite optional concepts outside its own route.
    renumbered = len(steps) != len(plan['steps'])
    for key in ('basic_method', 'basic_result', 'advanced_method', 'advanced_result'):
        route = plan[key]
        goal = key.split('_')[1]
        preferred = references(route['ids'], key)
        order = _order(indexed, goal, preferred)
        selection = _selection(steps, order, preferred or order[:1])
        ids = selection['ids']
        reason = f'先補必要前置，同時可讀時優先看{_GOALS[goal]}。'
        if not renumbered and route['ids'] == preferred == ids and repaired.isdisjoint(ids):
            reason += route['reason']
        else:
            why = '已依有效前置與目的重排' if preferred else '原推薦參照缺失'
            reason += f'{why}，從「{indexed[ids[0]]["question"]}」開始。'
        paths[key] = dict(selection, order=order, reason=reason)
    return paths


def select_route(paths, level, goal, *, selected=(), current=None):
    """Empty selection recommends the core. Optional concepts remain directly readable."""
    if level not in ('basic', 'advanced') or goal not in ('method', 'result'):
        raise ValueError
    route = paths[f'{level}_{goal}']
    order, steps = route['order'], paths['steps']
    if (not isinstance(selected, (list, tuple)) or len(selected) > 32
            or any(type(i) is not int or i not in order for i in selected)
            or current is not None and type(current) is not int):
        raise ValueError
    if selected:
        route = _selection(steps, order, selected)
        route['reason'] = f'手選概念先補必要前置，同時可讀時優先看{_GOALS[goal]}。'
    notice = ''
    if current not in order or selected and current not in route['ids']:
        target = selected[0] if selected else route['ids'][0]
        if current is not None:
            why = '原概念不在手選範圍' if selected else '原概念不在本地圖'
            notice = f'{why}，已轉到「{steps[target - 1]["question"]}」。'
        current = target
    return dict(route, current=current, notice=notice)
