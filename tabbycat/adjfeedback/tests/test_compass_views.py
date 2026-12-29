from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from adjallocation.models import DebateAdjudicator
from adjfeedback.models import AdjudicatorFeedback, AdjudicatorFeedbackQuestion
from options.presets import SDLFormatPreferences
from results.tests.test_compass_views import CompassTestMixin
from tournaments.models import Round
from utils.misc import reverse_tournament

AnswerType = AdjudicatorFeedbackQuestion.AnswerType


class CompassFeedbackTests(CompassTestMixin, TestCase):
    preset = SDLFormatPreferences
    panel = [DebateAdjudicator.TYPE_CHAIR, DebateAdjudicator.TYPE_PANEL, DebateAdjudicator.TYPE_TRAINEE]

    def setUp(self):
        super().setUp()
        self.tournament.preferences['data_entry__participant_feedback'] = 'private-urls'
        self.tournament.preferences['feedback__feedback_paths'] = 'all-adjs'
        self.tournament.adj_feedback_questions.all().delete()

    def ask(self, answer_type, seq=1, **kwargs):
        return AdjudicatorFeedbackQuestion.objects.create(
            tournament=self.tournament, seq=seq, text=f"Question {seq}", name=f"q{seq}", reference=f"q{seq}",
            for_content_type=ContentType.objects.get_for_model(AdjudicatorFeedback),
            answer_type=answer_type, from_adj=True, from_team=False, **kwargs)

    def feedback_url(self, key='judge-0', debate_id=None):
        return reverse_tournament('privateurls-compass-feedback', self.tournament,
            kwargs={'url_key': key, 'debate_id': debate_id or self.debate.id})

    def target(self, i):
        return f'{self.debate.id}-{self.adjs[i].id}'

    def progress(self, key='judge-0'):
        return self.list_debates(key).json()['debates'][0]['feedback']

    def test_submit_and_replace(self):
        question = self.ask(AnswerType.LONGTEXT)
        name = f'q{question.for_content_type_id}-id{question.pk}'
        self.assertEqual(self.progress(), {'targets': 2, 'submitted': 0})

        form = self.client.get(self.feedback_url()).json()
        self.assertEqual(form['debate']['id'], self.debate.id)
        target, text = form['fields']
        self.assertEqual({key for key, _ in target['choices']}, {"", self.target(1), self.target(2)})
        self.assertEqual((text['name'], text['type'], text['label'], text['optional']), (name, 'textarea', "Question 1", False))

        for answer in ("Good", "Better"):
            response = self.client.post(self.feedback_url(), {'target': self.target(1), name: answer})
            self.assertEqual(response.status_code, 201, response.content)
        feedback = AdjudicatorFeedback.objects.get(confirmed=True)
        self.assertEqual(feedback.answers.get().answer, "Better")
        self.assertEqual((feedback.adjudicator, feedback.source_adjudicator.adjudicator), (self.adjs[1], self.adjs[0]))
        self.assertEqual(feedback.participant_submitter_id, self.adjs[0].id)
        self.assertEqual(self.progress(), {'targets': 2, 'submitted': 1})

    def test_every_question_type_is_described(self):
        choices = ["A", "B"]
        for seq, (answer_type, expected, extra) in enumerate([
            (AnswerType.BOOLEAN_CHECKBOX, 'checkbox', {}),
            (AnswerType.BOOLEAN_SELECT, 'select', {}),
            (AnswerType.INTEGER_TEXTBOX, 'number', {'min_value': 1, 'max_value': 5}),
            (AnswerType.INTEGER_SCALE, 'radio', {'min_value': 1, 'max_value': 3}),
            (AnswerType.FLOAT, 'number', {}),
            (AnswerType.TEXT, 'text', {}),
            (AnswerType.LONGTEXT, 'textarea', {}),
            (AnswerType.SINGLE_SELECT, 'select', {'choices': choices}),
            (AnswerType.MULTIPLE_SELECT, 'multiple', {'choices': choices}),
            (AnswerType.DATETIME, 'datetime-local', {}),
        ], start=1):
            with self.subTest(answer_type):
                self.tournament.adj_feedback_questions.all().delete()
                self.ask(answer_type, seq, **extra)
                field = self.client.get(self.feedback_url()).json()['fields'][-1]
                self.assertEqual(field['type'], expected)
        self.tournament.adj_feedback_questions.all().delete()

        scale = self.ask(AnswerType.INTEGER_SCALE, 1, min_value=1, max_value=3)
        multiple = self.ask(AnswerType.MULTIPLE_SELECT, 2, choices=choices)
        fields = self.client.get(self.feedback_url()).json()['fields']
        self.assertEqual(fields[1]['choices'], [["1", "1"], ["2", "2"], ["3", "3"]])
        response = self.client.post(self.feedback_url(), {
            'target': self.target(1), fields[1]['name']: "2", fields[2]['name']: choices})
        self.assertEqual(response.status_code, 201, response.content)
        answers = AdjudicatorFeedback.objects.get().answers
        self.assertEqual(answers.get(question=scale).deserialize_answer(), 2)
        for choice in choices:
            self.assertIn(choice, answers.get(question=multiple).answer)

    def test_errors_name_their_field(self):
        self.ask(AnswerType.TEXT)
        response = self.client.post(self.feedback_url(), {'target': ""})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(len(response.json()['errors']), 2)
        self.assertFalse(AdjudicatorFeedback.objects.exists())

    def test_only_allowed_targets(self):
        self.tournament.preferences['feedback__feedback_paths'] = 'assessors'
        self.assertIsNone(self.progress())
        for method in (self.client.get, self.client.post):
            self.assertEqual(method(self.feedback_url(), {'target': self.target(1)}).status_code, 404)

        self.adjs[0].assessor_level = 6
        self.adjs[0].save()
        self.adjs[1].base_score = 7
        self.adjs[1].save()
        self.assertEqual(self.progress(), {'targets': 1, 'submitted': 0})
        self.assertEqual(self.client.post(self.feedback_url(), {'target': self.target(1)}).status_code, 422)
        self.assertEqual(self.client.post(self.feedback_url(), {'target': self.target(2)}).status_code, 201)

    def test_refused_when_disabled_unreleased_or_not_theirs(self):
        self.assertEqual(self.client.get(self.feedback_url(debate_id=self.debate.id + 1)).status_code, 404)
        self.assertEqual(self.client.get(self.feedback_url(key='wrong')).status_code, 404)

        self.round.draw_status = Round.Status.CONFIRMED
        self.round.save()
        self.assertEqual(self.client.get(self.feedback_url()).status_code, 404)
        self.round.draw_status = Round.Status.RELEASED
        self.round.save()

        for setting in ('off', 'public'):
            self.tournament.preferences['data_entry__participant_feedback'] = setting
            self.assertIsNone(self.progress())
            for method in (self.client.get, self.client.post):
                response = method(self.feedback_url(), {'target': self.target(1)})
                self.assertEqual(response.status_code, 403)
                self.assertIn('error', response.json())
        self.assertFalse(AdjudicatorFeedback.objects.exists())
