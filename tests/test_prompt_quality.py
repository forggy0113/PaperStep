"""Validate the output templates shown to the model, not generated prose."""
import json
import unittest

from paperstep import teaching


def template(prompt):
    return json.loads(prompt[prompt.index('{'):prompt.rindex('}') + 1])


class PromptQuality(unittest.TestCase):
    def test_page_template_separates_evidence_from_overview_claims(self):
        response = teaching.Whole(**template(teaching.WHOLE))
        page, = response.pages
        note = teaching.Evidence(**page.note)
        self.assertEqual(note, teaching.Evidence(**template(teaching.PAGE)))
        self.assertTrue(all(isinstance(key, str) for key in note.quotes))
        self.assertEqual(self.check_claims(response.overview), {page.page})

    def test_merge_template_models_citations_from_both_groups(self):
        response = teaching.Integration(**template(teaching.MERGE))
        self.assertEqual(response.pages, [1, 2])
        self.assertEqual(self.check_claims(response.overview), {1, 2})
        comparison = teaching.Claim(**response.overview.result)
        self.assertEqual(comparison.pages, [1, 2])

    def test_lesson_template_distinguishes_levels_and_reading_goals(self):
        lesson = teaching.Teaching(**template(teaching.TEACH)).lesson
        self.assertIsNotNone(lesson)
        self.assertNotEqual(lesson.intuition, lesson.design)
        self.assertNotEqual(lesson.result, lesson.analysis)
        self.assertNotEqual(lesson.conclusion, lesson.judgment)
        self.assertNotEqual(lesson.method_focus, lesson.result_focus)
        self.assertIn('假設', lesson.example)
        self.assertIn('背景', lesson.prerequisite)
        self.assertIn('作者', lesson.author)
        self.assertIn('AI', lesson.inference)

    def test_comparison_template_gives_each_target_its_own_reference(self):
        answer = teaching.Answer(**template(teaching.QA))
        self.assertEqual(answer.intent, 'compare')
        self.assertGreaterEqual(len(set(answer.targets)), 2)
        self.assertGreaterEqual(len(set(answer.citations)), len(answer.targets))

    def test_map_template_models_distinct_reasons_for_four_routes(self):
        paths = teaching.Paths(**template(teaching.MAP))
        routes = (paths.basic_method, paths.basic_result, paths.advanced_method, paths.advanced_result)
        self.assertEqual(len({route.reason for route in routes}), 4)
        for route in routes:
            self.assertTrue(all(1 <= step <= len(paths.steps) for step in route.ids))

    def check_claims(self, overview):
        pages = set()
        for key in ('question', 'difficulty', 'method', 'result', 'limits'):
            claim = teaching.Claim(**getattr(overview, key))
            self.assertEqual(len(claim.pages), len(set(claim.pages)))
            self.assertGreaterEqual(len(set(claim.citations)), len(claim.pages))
            pages.update(claim.pages)
        review = teaching.OverviewCritique(**overview.critique)
        self.assertIsNotNone(getattr(overview, review.target))
        for visual in overview.visuals:
            self.assertIn(teaching.Visual(**visual).page, pages)
        return pages
