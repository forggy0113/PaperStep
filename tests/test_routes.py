"""In-memory Reader route planning with synthetic, schema-checked map shapes."""
import unittest

from paperstep.routes import build_routes, select_route


def step(question, page, *requires):
    return dict(question=question, pages=[page], hurdle='分清條件與結論', requires=list(requires))


def plan(steps, method, result):
    return dict(steps=steps, **{f'{level}_{goal}': dict(ids=ids, reason=reason)
                                for level in ('basic', 'advanced')
                                for goal, ids, reason in [('method', method, '先看操作'), ('result', result, '先看差異')]})


class LocalRoutes(unittest.TestCase):
    def test_duplicate_questions_share_work_and_sources_but_isolated_reading_survives(self):
        raw = plan([step('如何取樣？', 2), step('如何取樣？', 1), step('怎麼估計？', 1, 2, 1),
                    step('如何延伸？', 3)], [2, 3], [1])
        paths = build_routes(raw)
        steps = paths['steps']
        self.assertEqual([s['question'] for s in steps], ['如何取樣？', '怎麼估計？', '如何延伸？'])
        self.assertEqual(steps[0]['pages'], [2, 1])
        self.assertEqual(steps[1]['requires'], [1])
        self.assertEqual(paths['basic_method']['ids'], [1, 2])
        self.assertEqual(paths['basic_method']['optional'], [3])
        self.assertEqual(len({s['id'] for s in steps}), 3)
        other = build_routes(plan([step('如何延伸？', 3), step('如何取樣？', 1)], [1], [2]))
        self.assertEqual(other['steps'][1]['id'], steps[0]['id'])
        self.assertEqual(raw['steps'][0]['pages'], [2])
        self.assertEqual(raw['steps'][2]['requires'], [2, 1])

    def test_duplicate_keeps_both_hurdles_and_dependencies_without_merging_case_sensitive_symbols(self):
        raw = plan([dict(step('估計 X？', 1, 3), hurdle='先算平均', focus='method'),
                    dict(step('估計  X？', 2, 4), hurdle='留意變異', focus='result'),
                    step('估計 x？', 1), step('如何取樣？', 1)], [1, 2], [2])
        paths = build_routes(raw)
        self.assertEqual(len(paths['steps']), 3)
        combined = paths['steps'][0]
        self.assertIn('先算平均', combined['hurdle'])
        self.assertIn('留意變異', combined['hurdle'])
        self.assertEqual(combined['focus'], 'both')
        self.assertEqual(combined['requires'], [2, 3])
        self.assertEqual(paths['basic_result']['ids'], [2, 3, 1])

    def test_purpose_prioritizes_ready_concepts_not_model_order_or_late_prerequisites(self):
        raw = plan([dict(step('如何比較？', 2, 3), focus='result'),
                    dict(step('如何計算？', 1, 3), focus='method'),
                    step('輸入是什麼？', 1, 4), step('如何取樣？', 1), step('如何延伸？', 3)],
                   [1, 2], [1, 2])
        paths = build_routes(raw)
        self.assertEqual(paths, build_routes(raw))
        self.assertEqual(paths['basic_method']['ids'], [4, 3, 2, 1])
        self.assertEqual(paths['basic_result']['ids'], [4, 3, 1, 2])
        self.assertEqual(paths['basic_result']['optional'], [5])
        for term in ('輸入', '輸出', '取捨'):
            self.assertIn(term, paths['basic_method']['reason'])
        for term in ('比較條件', '推論範圍'):
            self.assertIn(term, paths['basic_result']['reason'])

    def test_corrected_routes_explain_the_actual_start_not_the_rejected_recommendation(self):
        for steps, suggested, reason, expected, first in [
            ([step('A', 1, 2), step('B', 2)], [1, 2], '先 A 再 B', [2, 1], 'B'),
            ([step('A', 1, 2), step('B', 2)], [1], '直接從 A 開始', [2, 1], 'B'),
            ([step('A', 1), dict(step('B', 2), focus='method')], [1, 2], '先 A 再 B', [2, 1], 'B'),
            ([step('A', 1), step('A', 1), step('B', 2)], [3], '先看概念 3', [2], 'B'),
            ([step('A', 1)], [99, 1], '先看 99', [1], 'A'),
            ([step('A', 1)], [99], '只讀 99', [1], 'A'),
            ([step('A', 1, 99)], [1], '先補 99', [1], 'A'),
            ([step('A', 1, 2), step('B', 2, 1)], [1, 2], '必須互相依賴', [1, 2], 'A'),
        ]:
            with self.subTest(reason=reason, suggested=suggested):
                raw = plan(steps, suggested, [1])
                raw['basic_method']['reason'] = reason
                route = build_routes(raw)['basic_method']
                self.assertEqual(route['ids'], expected)
                self.assertNotIn(reason, route['reason'])
                self.assertIn(f'「{first}」', route['reason'])
        valid = build_routes(plan([step('A', 1)], [1], [1]))
        self.assertIn('先看操作', valid['basic_method']['reason'])

    def test_renumbered_optional_concepts_invalidate_reasons_even_for_unchanged_core(self):
        raw = plan([step('A', 1), step('B', 2), step('B', 2), step('C', 3)], [1], [1])
        keys = ('basic_method', 'basic_result', 'advanced_method', 'advanced_result')
        for key in keys:
            raw[key]['reason'] = '先讀 A，再選讀概念 4 C'
        paths = build_routes(raw)
        self.assertEqual(paths['steps'][2]['question'], 'C')
        for key in keys:
            self.assertEqual(paths[key]['ids'], [1])
            self.assertNotIn('概念 4', paths[key]['reason'])
            self.assertIn('「A」', paths[key]['reason'])

    def test_missing_and_cyclic_links_leave_valid_dependencies_and_reading_intact(self):
        raw = plan([step('A', 1, 2, 99), step('B', 2, 1, 3), step('C', 1),
                    step('D', 1, 2), step('E', 1, 5)], [4, 0], [99])
        paths = build_routes(raw)
        self.assertEqual([s['requires'] for s in paths['steps']], [[], [3], [], [2], []])
        self.assertEqual(paths['basic_method']['ids'], [3, 2, 4])
        self.assertEqual(paths['basic_method']['optional'], [1, 5])
        self.assertTrue(paths['basic_result']['ids'])
        messages = '、'.join(paths['warnings'])
        for term in ('循環', '缺少', '99', '0', '5'):
            self.assertIn(term, messages)

    def test_manual_selection_unions_shared_prerequisites_without_changing_work_or_locking_reading(self):
        raw = plan([step('如何取樣？', 1), step('怎麼估計？', 2, 1), step('比較誰？', 2, 2),
                    step('如何校正？', 3, 2), step('能否外推？', 3)], [4], [3, 4])
        paths = build_routes(raw)
        manual = select_route(paths, 'basic', 'result', selected=[4, 3, 3], current=4)
        self.assertEqual(manual['ids'], [1, 2, 3, 4])
        self.assertEqual(manual['prerequisites'], [1, 2])
        self.assertEqual(manual['optional'], [5])
        self.assertEqual(manual['current'], 4)
        self.assertIn('手選', manual['reason'])
        self.assertEqual(select_route(paths, 'advanced', 'method', current=5)['current'], 5)
        self.assertEqual(select_route(paths, 'basic', 'method', current=3)['current'], 3)
        moved = select_route(paths, 'basic', 'result', selected=[5], current=4)
        self.assertEqual(moved['current'], 5)
        self.assertIn('能否外推？', moved['notice'])
        self.assertIn('手選', moved['notice'])
        self.assertEqual(paths, build_routes(raw))

    def test_invalid_selections_never_alias_a_real_concept(self):
        paths = build_routes(plan([step('取樣？', 1)], [1], [1]))
        for bad in ([0], [-1], [True], [1.0], [2], '1', None, [1] * 33):
            with self.subTest(selected=bad), self.assertRaises(ValueError):
                select_route(paths, 'basic', 'result', selected=bad)
        for level, goal in [('basic', 'unknown'), ('fake', 'method')]:
            with self.assertRaises(ValueError):
                select_route(paths, level, goal)
        with self.assertRaises(ValueError):
            select_route(paths, 'basic', 'result', current=True)
        lost = select_route(paths, 'basic', 'method', current=99)
        self.assertIn('取樣？', lost['notice'])
        self.assertIn('不在本地圖', lost['notice'])
