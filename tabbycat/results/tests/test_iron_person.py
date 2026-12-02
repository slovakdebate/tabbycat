"""Tests for the iron person behaviour preference (`scoring__iron_person_behaviour`).

Worked example used throughout (3 speakers + reply, min 68, reply min 34):
    Aff: 75, 74, 76 (duplicate speech by the first speaker), reply 37 = 262 raw
    Neg: 72, 73, 74, reply 36 = 255

    count   → Aff 262, margin +7
    exclude → Aff 186, margin -69
    minimum → Aff 254, margin -1   (76 replaced by 68)

In every mode Aff wins (the ballot decides) and speaker scores are unchanged.
"""

from decimal import Decimal

from django.db import connection
from django.test import TestCase

from adjallocation.models import DebateAdjudicator
from draw.models import Debate, DebateTeam
from draw.types import DebateSide
from importer.archive import Exporter, Importer
from participants.models import Adjudicator, Speaker, Team
from results.bye_scores import _calculate_running_bye_averages
from results.models import BallotSubmission, ScoreCriterion, SpeakerScore, TeamScore
from results.prefetch import populate_results
from results.result import (ConsensusDebateResultWithScores, DebateResult,
    DebateResultByAdjudicatorWithScores)
from tournaments.models import Round, Tournament

MODES = ('count', 'exclude', 'minimum')

AFF_SCORES = [75, 74, 76, 37]   # position 3 is the duplicate speech
NEG_SCORES = [72, 73, 74, 36]
AFF_GHOST_POSITION = 3


class IronPersonTestBase(TestCase):

    def setUp(self):
        self.tournament = Tournament.objects.create(slug="irontest", name="Iron Test")
        self.set_prefs({
            'scoring__score_min': Decimal('68'),
            'scoring__score_max': Decimal('82'),
            'scoring__score_step': Decimal('0.5'),
            'scoring__reply_score_min': Decimal('34'),
            'scoring__reply_score_max': Decimal('41'),
            'debate_rules__substantive_speakers': 3,
            'debate_rules__reply_scores_enabled': True,
        })
        self.round = Round.objects.create(tournament=self.tournament, seq=1, abbreviation="R1")
        self.debate = Debate.objects.create(round=self.round)
        self.speakers = {}
        for side in (DebateSide.AFF, DebateSide.NEG):
            team = Team.objects.create(tournament=self.tournament, reference=f"Team {side}")
            DebateTeam.objects.create(debate=self.debate, team=team, side=side)
            self.speakers[side] = [Speaker.objects.create(team=team, name=f"S{side}{i}") for i in range(3)]

        self.adjs = []
        for i, adj_type in enumerate((DebateAdjudicator.TYPE_CHAIR, DebateAdjudicator.TYPE_PANEL,
                                      DebateAdjudicator.TYPE_PANEL)):
            adj = Adjudicator.objects.create(tournament=self.tournament, name=f"Adj {i}", base_score=5)
            self.adjs.append((adj, adj_type))

    def set_prefs(self, prefs):
        for key, value in prefs.items():
            self.tournament.preferences[key] = value
        self.tournament._prefs.clear()

    def set_mode(self, mode):
        self.set_prefs({'scoring__iron_person_behaviour': mode})

    def add_adjudicators(self, n):
        for adj, adj_type in self.adjs[:n]:
            DebateAdjudicator.objects.create(debate=self.debate, adjudicator=adj, type=adj_type)
        return [adj for adj, _ in self.adjs[:n]]

    def lineup(self, side, position):
        """Aff's first speaker also gives speech 3 (the duplicate)."""
        speakers = self.speakers[side]
        if side == DebateSide.AFF and position == AFF_GHOST_POSITION:
            return speakers[0]
        if position == 4:  # reply by the first speaker
            return speakers[0]
        return speakers[position - 1]

    def new_ballotsub(self):
        return BallotSubmission.objects.create(debate=self.debate, confirmed=True,
            submitter_type=BallotSubmission.Submitter.TABROOM)

    def set_lineup(self, result, ghost_positions=(AFF_GHOST_POSITION,)):
        for side in (DebateSide.AFF, DebateSide.NEG):
            for pos in self.tournament.positions:
                result.set_speaker(side, pos, self.lineup(side, pos))
                result.set_ghost(side, pos, side == DebateSide.AFF and pos in ghost_positions)

    def teamscore(self, ballotsub, side):
        return TeamScore.objects.get(ballot_submission=ballotsub, debate_team__side=side)

    def assert_speaker_scores_unchanged(self, ballotsub, aff_scores=AFF_SCORES, neg_scores=NEG_SCORES):
        for side, scores in ((DebateSide.AFF, aff_scores), (DebateSide.NEG, neg_scores)):
            for pos, score in enumerate(scores, start=1):
                ss = SpeakerScore.objects.get(ballot_submission=ballotsub, debate_team__side=side, position=pos)
                self.assertEqual(ss.score, score)
                self.assertEqual(ss.ghost, side == DebateSide.AFF and pos == AFF_GHOST_POSITION)


class ConsensusIronPersonTests(IronPersonTestBase):

    def setUp(self):
        super().setUp()
        self.set_prefs({'debate_rules__ballots_per_debate_prelim': 'per-debate'})
        self.add_adjudicators(1)

    def save_ballot(self, aff=AFF_SCORES, neg=NEG_SCORES):
        ballotsub = self.new_ballotsub()
        result = DebateResult(ballotsub, tournament=self.tournament)
        self.assertIsInstance(result, ConsensusDebateResultWithScores)
        self.set_lineup(result)
        for side, scores in ((DebateSide.AFF, aff), (DebateSide.NEG, neg)):
            for pos, score in enumerate(scores, start=1):
                result.set_score(side, pos, score)
        self.assertTrue(result.is_valid())
        result.save()
        return ballotsub

    def test_worked_example_all_modes(self):
        expected = {'count': (262, 7), 'exclude': (186, -69), 'minimum': (254, -1)}
        for mode, (aff_score, aff_margin) in expected.items():
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.save_ballot()
                aff = self.teamscore(ballotsub, DebateSide.AFF)
                neg = self.teamscore(ballotsub, DebateSide.NEG)
                self.assertEqual(aff.score, aff_score)
                self.assertEqual(aff.margin, aff_margin)
                self.assertEqual(neg.score, 255)
                self.assertEqual(neg.margin, -aff_margin)
                # The ballot decides the winner in every mode
                self.assertTrue(aff.win)
                self.assertFalse(neg.win)
                self.assertEqual(aff.points, 1)
                self.assertEqual(neg.points, 0)
                self.assertTrue(aff.has_ghost)
                self.assertFalse(neg.has_ghost)
                self.assert_speaker_scores_unchanged(ballotsub)

    def test_no_ghost_is_identical_in_all_modes(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.new_ballotsub()
                result = DebateResult(ballotsub, tournament=self.tournament)
                self.set_lineup(result, ghost_positions=())
                for side, scores in ((DebateSide.AFF, AFF_SCORES), (DebateSide.NEG, NEG_SCORES)):
                    for pos, score in enumerate(scores, start=1):
                        result.set_score(side, pos, score)
                result.save()
                self.assertEqual(self.teamscore(ballotsub, DebateSide.AFF).score, 262)
                self.assertEqual(self.teamscore(ballotsub, DebateSide.AFF).margin, 7)

    def test_minimum_on_reply_uses_reply_minimum(self):
        self.set_mode('minimum')
        ballotsub = self.new_ballotsub()
        result = DebateResult(ballotsub, tournament=self.tournament)
        self.set_lineup(result, ghost_positions=(4,))
        for side, scores in ((DebateSide.AFF, AFF_SCORES), (DebateSide.NEG, NEG_SCORES)):
            for pos, score in enumerate(scores, start=1):
                result.set_score(side, pos, score)
        result.save()
        # 75 + 74 + 76 + 34 (reply minimum instead of 37)
        self.assertEqual(self.teamscore(ballotsub, DebateSide.AFF).score, 259)

    def test_decimal_scores_minimum(self):
        """Half-point scores must not mix Decimal and float."""
        self.set_mode('minimum')
        ballotsub = self.save_ballot(aff=[75.5, 74, 76.5, 37.5], neg=[72, 73, 74, 36])
        self.assertEqual(self.teamscore(ballotsub, DebateSide.AFF).score, 75.5 + 74 + 68 + 37.5)

    def test_reloaded_result_matches_saved_teamscore(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.save_ballot()
                reloaded = DebateResult(BallotSubmission.objects.get(pk=ballotsub.pk), tournament=self.tournament)
                self.assertEqual(reloaded.teamscore_field_score(DebateSide.AFF),
                                 self.teamscore(ballotsub, DebateSide.AFF).score)


class ConsensusCriteriaIronPersonTests(IronPersonTestBase):
    """2 speakers, no replies, Content (weight 1, min 20, required) and
    Style (weight 0.5, min 10, optional)."""

    def setUp(self):
        super().setUp()
        self.set_prefs({
            'debate_rules__ballots_per_debate_prelim': 'per-debate',
            'debate_rules__substantive_speakers': 2,
            'debate_rules__reply_scores_enabled': False,
        })
        self.add_adjudicators(1)
        self.content = ScoreCriterion.objects.create(tournament=self.tournament, name="Content", seq=1,
            weight=1, min_score=20, max_score=40, step=1, required=True)
        self.style = ScoreCriterion.objects.create(tournament=self.tournament, name="Style", seq=2,
            weight=0.5, min_score=10, max_score=40, step=1, required=False)

    def build_ballot(self, ghost_style):
        ballotsub = self.new_ballotsub()
        result = DebateResult(ballotsub, tournament=self.tournament)
        for side in (DebateSide.AFF, DebateSide.NEG):
            for pos in (1, 2):
                speaker = self.speakers[side][0] if side == DebateSide.AFF else self.speakers[side][pos - 1]
                result.set_speaker(side, pos, speaker)
                result.set_ghost(side, pos, side == DebateSide.AFF and pos == 2)
        # Aff: pos1 30 + 20*0.5 = 40; pos2 (ghost) 32 + style
        result.set_criterion_score(DebateSide.AFF, 1, self.content, 30)
        result.set_criterion_score(DebateSide.AFF, 1, self.style, 20)
        result.set_criterion_score(DebateSide.AFF, 2, self.content, 32)
        result.set_criterion_score(DebateSide.AFF, 2, self.style, ghost_style)
        # Neg: 35 + 35 = 70
        for pos in (1, 2):
            result.set_criterion_score(DebateSide.NEG, pos, self.content, 30)
            result.set_criterion_score(DebateSide.NEG, pos, self.style, 10)
        self.assertTrue(result.is_valid())
        return ballotsub, result

    def save_ballot(self, ghost_style):
        ballotsub, result = self.build_ballot(ghost_style)
        result.save()
        return ballotsub

    def test_optional_criterion_left_blank_in_memory(self):
        # Raw Aff = 40 + 32 = 72; minimum: 40 + 20 (style blank stays blank)
        expected = {'count': 72, 'exclude': 40, 'minimum': 60}
        for mode, score in expected.items():
            with self.subTest(mode=mode):
                self.set_mode(mode)
                _, result = self.build_ballot(ghost_style=None)
                self.assertEqual(result.teamscore_field_score(DebateSide.AFF), score)

    def test_optional_criterion_stored_as_zero(self):
        # Per-adjudicator forms store a blank optional criterion as 0; it
        # must still stay blank (not be raised to its minimum).
        expected = {'count': 72, 'exclude': 40, 'minimum': 60}
        for mode, score in expected.items():
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.save_ballot(ghost_style=0)
                aff = self.teamscore(ballotsub, DebateSide.AFF)
                self.assertEqual(aff.score, score)
                self.assertEqual(aff.margin, score - 70)
                self.assertTrue(aff.win)
                ghost = SpeakerScore.objects.get(ballot_submission=ballotsub, debate_team__side=DebateSide.AFF, position=2)
                self.assertEqual(ghost.score, 32)
                self.assertEqual(ghost.speakercriterionscore_set.get(criterion=self.content).score, 32)

    def test_optional_criterion_filled(self):
        # Raw Aff = 40 + 32 + 8 = 80; minimum: 40 + 20 + 10*0.5 = 65
        expected = {'count': 80, 'exclude': 40, 'minimum': 65}
        for mode, score in expected.items():
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.save_ballot(ghost_style=16)
                self.assertEqual(self.teamscore(ballotsub, DebateSide.AFF).score, score)


class VotingIronPersonTests(IronPersonTestBase):
    """Three adjudicators, Aff wins 2-1. Judge 3 dissents, so team scores are
    averaged over judges 1 and 2 (margin_includes_dissenters is off)."""

    SHEETS = [
        (AFF_SCORES, NEG_SCORES),                 # Aff 262 – 255
        ([76, 75, 77, 38], [73, 74, 75, 37]),     # Aff 266 – 259
        ([74, 73, 75, 36], [75, 75, 76, 37]),     # Aff 258 – 263 (dissent)
    ]

    def setUp(self):
        super().setUp()
        self.set_prefs({'debate_rules__ballots_per_debate_prelim': 'per-adj'})
        self.judges = self.add_adjudicators(3)

    def save_ballot(self, sheets=None):
        ballotsub = self.new_ballotsub()
        result = DebateResult(ballotsub, tournament=self.tournament)
        self.assertIsInstance(result, DebateResultByAdjudicatorWithScores)
        self.set_lineup(result)
        for adj, (aff, neg) in zip(self.judges, sheets or self.SHEETS):
            for side, scores in ((DebateSide.AFF, aff), (DebateSide.NEG, neg)):
                for pos, score in enumerate(scores, start=1):
                    result.set_score(adj, side, pos, score)
        self.assertTrue(result.is_valid())
        result.save()
        return ballotsub

    def test_panel_all_modes(self):
        # count: mean(262, 266) = 264; neg mean(255, 259) = 257
        # exclude: mean(186, 189) = 187.5
        # minimum: mean(254, 257) = 255.5
        expected = {'count': 264, 'exclude': 187.5, 'minimum': 255.5}
        for mode, aff_score in expected.items():
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.save_ballot()
                aff = self.teamscore(ballotsub, DebateSide.AFF)
                neg = self.teamscore(ballotsub, DebateSide.NEG)
                self.assertEqual(aff.score, aff_score)
                self.assertEqual(neg.score, 257)
                self.assertEqual(aff.margin, aff_score - 257)
                self.assertTrue(aff.win)
                self.assertEqual(aff.votes_given, 2)
                self.assertEqual(neg.votes_given, 1)
                # Per-judge team scores stay the raw ballot totals
                raw = {ts.debate_adjudicator.adjudicator_id: ts.score
                       for ts in ballotsub.teamscorebyadj_set.filter(debate_team__side=DebateSide.AFF)}
                self.assertEqual(raw, {self.judges[0].id: 262, self.judges[1].id: 266, self.judges[2].id: 258})
                # Speaker score of the duplicate speech is untouched (mean of majority 76, 77)
                ghost = SpeakerScore.objects.get(ballot_submission=ballotsub, debate_team__side=DebateSide.AFF,
                                                 position=AFF_GHOST_POSITION)
                self.assertEqual(ghost.score, 76.5)
                self.assertTrue(ghost.ghost)

    def test_median_aggregation_minimum(self):
        self.set_prefs({'scoring__score_aggregation_function': 'median'})
        self.set_mode('minimum')
        ballotsub = self.save_ballot()
        self.assertEqual(self.teamscore(ballotsub, DebateSide.AFF).score, 255.5)

    def test_reloaded_and_prefetched_results_match_saved_teamscore(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.save_ballot()
                saved = self.teamscore(ballotsub, DebateSide.AFF).score
                reloaded = DebateResult(BallotSubmission.objects.get(pk=ballotsub.pk), tournament=self.tournament)
                self.assertEqual(reloaded.teamscore_field_score(DebateSide.AFF), saved)
                fresh = BallotSubmission.objects.get(pk=ballotsub.pk)
                populate_results([fresh], self.tournament)
                self.assertEqual(fresh.result.teamscore_field_score(DebateSide.AFF), saved)


class WeightedIronPersonTests(IronPersonTestBase):

    def test_single_judge_weighted_to_three(self):
        self.set_prefs({
            'debate_rules__ballots_per_debate_prelim': 'per-adj',
            'debate_rules__adjudicator_weighting': 'weighted-to-three',
        })
        judges = self.add_adjudicators(1)
        expected = {'count': 3 * 262, 'exclude': 3 * 186, 'minimum': 3 * 254}
        for mode, aff_score in expected.items():
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.new_ballotsub()
                result = DebateResult(ballotsub, tournament=self.tournament)
                self.set_lineup(result)
                for side, scores in ((DebateSide.AFF, AFF_SCORES), (DebateSide.NEG, NEG_SCORES)):
                    for pos, score in enumerate(scores, start=1):
                        result.set_score(judges[0], side, pos, score)
                result.save()
                aff = self.teamscore(ballotsub, DebateSide.AFF)
                self.assertEqual(aff.score, aff_score)
                self.assertEqual(aff.margin, aff_score - 3 * 255)
                self.assertTrue(aff.win)


class CrossTotalFallbackIronPersonTests(IronPersonTestBase):
    """With crosses enabled but no cross criteria, the cross total is stored
    only inside the team score and recovered by subtracting the speeches. It
    must come back exactly in every mode."""

    def setUp(self):
        super().setUp()
        self.set_prefs({'debate_rules__cross_examinations_enabled': True})

    def check_round_trip(self, ballotsub, getter):
        reloaded = DebateResult(BallotSubmission.objects.get(pk=ballotsub.pk), tournament=self.tournament)
        self.assertEqual(getter(reloaded, DebateSide.AFF), 5)
        self.assertEqual(getter(reloaded, DebateSide.NEG), 4)
        fresh = BallotSubmission.objects.get(pk=ballotsub.pk)
        populate_results([fresh], self.tournament)
        self.assertEqual(getter(fresh.result, DebateSide.AFF), 5)
        self.assertEqual(getter(fresh.result, DebateSide.NEG), 4)

    def test_consensus(self):
        self.set_prefs({'debate_rules__ballots_per_debate_prelim': 'per-debate'})
        self.add_adjudicators(1)
        expected = {'count': 267, 'exclude': 191, 'minimum': 259}
        for mode, aff_score in expected.items():
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.new_ballotsub()
                result = DebateResult(ballotsub, tournament=self.tournament)
                self.set_lineup(result)
                for side, scores, cross in ((DebateSide.AFF, AFF_SCORES, 5), (DebateSide.NEG, NEG_SCORES, 4)):
                    for pos, score in enumerate(scores, start=1):
                        result.set_score(side, pos, score)
                    result.set_cross_total(side, cross)
                result.save()
                self.assertEqual(self.teamscore(ballotsub, DebateSide.AFF).score, aff_score)
                self.check_round_trip(ballotsub, lambda r, side: r.get_cross_total(side))

    def test_voting(self):
        self.set_prefs({'debate_rules__ballots_per_debate_prelim': 'per-adj'})
        judges = self.add_adjudicators(1)
        expected = {'count': 267, 'exclude': 191, 'minimum': 259}
        for mode, aff_score in expected.items():
            with self.subTest(mode=mode):
                self.set_mode(mode)
                ballotsub = self.new_ballotsub()
                result = DebateResult(ballotsub, tournament=self.tournament)
                self.set_lineup(result)
                for side, scores, cross in ((DebateSide.AFF, AFF_SCORES, 5), (DebateSide.NEG, NEG_SCORES, 4)):
                    for pos, score in enumerate(scores, start=1):
                        result.set_score(judges[0], side, pos, score)
                    result.set_cross_total(judges[0], side, cross)
                result.save()
                self.assertEqual(self.teamscore(ballotsub, DebateSide.AFF).score, aff_score)
                self.check_round_trip(ballotsub, lambda r, side: r.get_cross_total(judges[0], side))

    def test_bye_average_recovers_cross_total(self):
        self.set_prefs({'debate_rules__ballots_per_debate_prelim': 'per-debate'})
        self.add_adjudicators(1)
        for mode in MODES:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                # Fresh object, so the tournament doesn't carry cached prefs
                aff_dt = DebateTeam.objects.get(debate=self.debate, side=DebateSide.AFF)
                BallotSubmission.objects.filter(debate=self.debate).delete()
                ballotsub = self.new_ballotsub()
                result = DebateResult(ballotsub, tournament=self.tournament)
                self.set_lineup(result)
                for side, scores, cross in ((DebateSide.AFF, AFF_SCORES, 5), (DebateSide.NEG, NEG_SCORES, 4)):
                    for pos, score in enumerate(scores, start=1):
                        result.set_score(side, pos, score)
                    result.set_cross_total(side, cross)
                result.save()
                averages = _calculate_running_bye_averages(
                    aff_dt, lineup={}, criteria=[], crosses=[],
                    positions=self.tournament.positions,
                    reply_position=self.tournament.reply_position,
                    using_replies=True,
                )
                self.assertEqual(averages['cross_raw_total'], 5)


class IronPersonMigrationTests(TestCase):

    def test_forward_and_backward_sql(self):
        from importlib import import_module
        migration = import_module('options.migrations.0011_iron_person_behaviour').Migration
        forward, backward = migration.operations[0].sql, migration.operations[0].reverse_sql

        t1 = Tournament.objects.create(slug="m1", name="M1")
        t2 = Tournament.objects.create(slug="m2", name="M2")
        t3 = Tournament.objects.create(slug="m3", name="M3")
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM options_tournamentpreferencemodel WHERE name IN "
                           "('iron_person_behaviour', 'teamscore_includes_ghosts')")
            for t, value in ((t1, 'True'), (t2, 'False')):
                cursor.execute("INSERT INTO options_tournamentpreferencemodel (section, name, raw_value, instance_id) "
                               "VALUES ('scoring', 'teamscore_includes_ghosts', %s, %s)", [value, t.id])

            cursor.execute(forward)
            cursor.execute("SELECT instance_id, raw_value FROM options_tournamentpreferencemodel "
                           "WHERE section='scoring' AND name='iron_person_behaviour'")
            self.assertEqual(dict(cursor.fetchall()), {t1.id: 'count', t2.id: 'exclude'})

            cursor.execute("INSERT INTO options_tournamentpreferencemodel (section, name, raw_value, instance_id) "
                           "VALUES ('scoring', 'iron_person_behaviour', 'minimum', %s)", [t3.id])
            cursor.execute(backward)
            cursor.execute("SELECT instance_id, raw_value FROM options_tournamentpreferencemodel "
                           "WHERE section='scoring' AND name='teamscore_includes_ghosts'")
            self.assertEqual(dict(cursor.fetchall()), {t1.id: 'True', t2.id: 'False', t3.id: 'True'})


class IronPersonArchiveTests(IronPersonTestBase):

    def import_root(self, root, short):
        root.set('short', short)
        importer = Importer(root)
        importer.import_tournament()
        return importer.tournament

    def test_round_trip_keeps_mode(self):
        for i, mode in enumerate(MODES):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                root = Exporter(self.tournament).create_all()
                self.assertEqual(root.get('iron-person-behaviour'), mode)
                self.assertEqual(root.get('teamscore-includes-ghosts'), 'true' if mode == 'count' else 'false')
                tournament = self.import_root(root, f'iron-rt-{i}')
                self.assertEqual(tournament.pref('iron_person_behaviour'), mode)

    def test_legacy_archive(self):
        for i, (legacy, mode) in enumerate((('true', 'count'), ('false', 'exclude'))):
            with self.subTest(legacy=legacy):
                root = Exporter(self.tournament).create_all()
                del root.attrib['iron-person-behaviour']
                root.set('teamscore-includes-ghosts', legacy)
                tournament = self.import_root(root, f'iron-legacy-{i}')
                self.assertEqual(tournament.pref('iron_person_behaviour'), mode)
