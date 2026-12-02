"""The "Exclude iron-person rounds from wins and ballots" switch must never
change the draw: the draw keeps counting iron-person wins and ballots.

Round 1 (all confirmed): T1 beats T2 with a duplicate speech (has_ghost),
T3 beats T4, T5 beats T6, T7 beats T8. Team speaker scores are all different
so the ranking has no ties and the draw is reproducible.

With the switch on, the team tab drops T1's win (so T1 would fall into the
losers' bracket if the draw used the team tab), but the round 2 power-paired
draw must be exactly the same as with the switch off.
"""

import random

from django.test import TestCase

from draw.manager import DrawManager
from draw.models import Debate, DebateTeam
from draw.types import DebateSide
from participants.models import Institution, Team
from results.models import BallotSubmission, TeamScore
from standings.teams import TeamStandingsGenerator
from tournaments.models import Round, Tournament

# (winner, loser, winner speaks, loser speaks, winner ironed)
ROUND_1 = [
    (1, 2, 300, 260, True),
    (3, 4, 290, 250, False),
    (5, 6, 280, 240, False),
    (7, 8, 270, 230, False),
]


class IronPersonDrawTests(TestCase):

    def setUp(self):
        self.tournament = Tournament.objects.create(slug="irondraw", name="Iron Draw")
        self.tournament.preferences['standings__team_standings_precedence'] = ['wins', 'speaks_sum']
        self.tournament._prefs.clear()
        self.teams = {}
        for i in range(1, 9):
            institution = Institution.objects.create(name=f"Inst {i}", code=f"I{i}")
            self.teams[i] = Team.objects.create(tournament=self.tournament, reference=f"T{i}",
                                                institution=institution)

        self.r1 = Round.objects.create(tournament=self.tournament, seq=1, abbreviation="R1",
            draw_type=Round.DrawType.RANDOM, draw_status=Round.Status.RELEASED)
        self.r2 = Round.objects.create(tournament=self.tournament, seq=2, abbreviation="R2",
            draw_type=Round.DrawType.POWERPAIRED, draw_status=Round.Status.NONE)

        for winner, loser, w_score, l_score, ironed in ROUND_1:
            debate = Debate.objects.create(round=self.r1)
            ballotsub = BallotSubmission.objects.create(debate=debate, confirmed=True,
                submitter_type=BallotSubmission.Submitter.TABROOM)
            for team, side, win, score, ghost in (
                (self.teams[winner], DebateSide.AFF, True, w_score, ironed),
                (self.teams[loser], DebateSide.NEG, False, l_score, False),
            ):
                dt = DebateTeam.objects.create(debate=debate, team=team, side=side)
                TeamScore.objects.create(ballot_submission=ballotsub, debate_team=dt, win=win,
                    points=int(win), score=score, margin=w_score - l_score if win else l_score - w_score,
                    votes_given=3 if win else 0, votes_possible=3, has_ghost=ghost)

    def set_switch(self, value):
        self.tournament.preferences['standings__exclude_iron_person_results'] = value
        self.tournament._prefs.clear()

    def fresh_round(self):
        return Round.objects.select_related('tournament').get(pk=self.r2.pk)

    def ranked_for_draw(self):
        manager = DrawManager(self.fresh_round(), active_only=False)
        return [(team.reference, team.points) for team in manager._get_ranked_teams()]

    def make_draw(self):
        Debate.objects.filter(round=self.r2).delete()
        Round.objects.filter(pk=self.r2.pk).update(draw_status=Round.Status.NONE)
        random.seed(20261202)
        DrawManager(self.fresh_round(), active_only=False).create()
        pairings = set()
        for debate in Debate.objects.filter(round=self.r2).prefetch_related('debateteam_set__team'):
            sides = {dt.side: dt.team.reference for dt in debate.debateteam_set.all()}
            pairings.add((sides.get(DebateSide.AFF), sides.get(DebateSide.NEG)))
        return pairings

    def team_tab_wins(self):
        standings = TeamStandingsGenerator(('wins', 'speaks_sum'), ('rank',)).generate(
            self.tournament.team_set.all(), round=self.r1)
        return {info.team.reference: info.metrics['wins'] for info in standings}

    def test_fixture_changes_team_tab(self):
        """Sanity check: the switch really does change the team tab here."""
        self.set_switch(False)
        self.assertEqual(self.team_tab_wins()['T1'], 1)
        self.set_switch(True)
        self.assertEqual(self.team_tab_wins()['T1'], 0)

    def test_draw_ranking_is_unchanged(self):
        self.set_switch(False)
        off = self.ranked_for_draw()
        self.set_switch(True)
        on = self.ranked_for_draw()
        self.assertEqual(off, on)
        # T1 is still top of the winners' bracket with its point
        self.assertEqual(on[0], ('T1', 1))
        self.assertEqual([points for _, points in on], [1, 1, 1, 1, 0, 0, 0, 0])

    def test_draw_pairings_are_unchanged(self):
        self.set_switch(False)
        off = self.make_draw()
        self.set_switch(True)
        on = self.make_draw()
        self.assertEqual(len(off), 4)
        self.assertEqual(off, on)
        # T1 is paired within the winners' bracket
        t1_opponents = {a if b == 'T1' else b for a, b in on if 'T1' in (a, b)}
        self.assertTrue(t1_opponents <= {'T3', 'T5', 'T7'})
