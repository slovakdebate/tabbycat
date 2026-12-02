from types import SimpleNamespace

from django.test import SimpleTestCase
from munkres import Munkres

from adjallocation.allocation import AdjudicatorAllocation
from adjallocation.allocators.hungarian import VotingHungarianAllocator


class StubConflicts:
    def __init__(self, adj_team=(), adj_adj=()):
        self.adj_team = set(adj_team)
        self.adj_adj = {frozenset(p) for p in adj_adj}

    def conflict_adj_team(self, adj, team):
        return (adj.id, team.id) in self.adj_team

    def conflict_adj_adj(self, adj1, adj2):
        return frozenset((adj1.id, adj2.id)) in self.adj_adj


class StubHistory:
    def __init__(self, adj_adj=None):
        # {(adj1_id, adj2_id): [round seqs]}, stored one way round here
        self.adj_adj = {}
        for (a, b), rounds in (adj_adj or {}).items():
            self.adj_adj[(a, b)] = rounds
            self.adj_adj[(b, a)] = rounds

    def seen_adj_team(self, adj, team):
        return False

    def seen_adj_adj(self, adj1, adj2):
        return (adj1.id, adj2.id) in self.adj_adj

    def adj_adj_rounds(self, adj1, adj2):
        return self.adj_adj.get((adj1.id, adj2.id), [])


def adj(id, base_score, assessor_level=None):
    return SimpleNamespace(id=id, name="Adj %d" % id, base_score=base_score,
        assessor_level=assessor_level, _normalized_score=base_score)


def debate(id, importance=0):
    return SimpleNamespace(id=id, importance=importance,
        teams=[SimpleNamespace(id=100 + 2*id), SimpleNamespace(id=101 + 2*id)])


class TraineesToAssessorsTest(SimpleTestCase):

    def make_allocator(self, conflicts=None, history=None, round_seq=5):
        allocator = VotingHungarianAllocator.__new__(VotingHungarianAllocator)
        allocator.round = SimpleNamespace(seq=round_seq)
        allocator.conflicts = conflicts or StubConflicts()
        allocator.history = history or StubHistory()
        allocator.conflict_penalty = 1000000
        allocator.history_penalty = 10000
        allocator.max_score = 5.0
        allocator.trainees_to_assessors_only = True
        allocator.user_warnings = []
        allocator.munkres = Munkres()
        return allocator

    def trainees_by_room(self, allocation):
        return {aa.container.id: sorted(t.id for t in aa.trainees) for aa in allocation}

    def test_trainees_only_go_to_rooms_with_an_assessor(self):
        assessor = adj(1, 4.0, assessor_level=3.0)
        plain_chair = adj(2, 4.5)
        trainees = [adj(10, 2.0), adj(11, 2.5)]
        allocation = [
            AdjudicatorAllocation(debate(1, importance=2), chair=plain_chair),
            AdjudicatorAllocation(debate(2, importance=-2), chair=assessor),
        ]
        allocator = self.make_allocator()
        allocator.allocate_trainees(trainees, allocation, [aa.container for aa in allocation])
        self.assertEqual(self.trainees_by_room(allocation), {1: [], 2: [10, 11]})
        self.assertEqual(allocator.user_warnings, [])

    def test_assessor_level_must_exceed_trainee_base_score(self):
        assessor = adj(1, 4.0, assessor_level=2.0)
        trainees = [adj(10, 1.5), adj(11, 2.0)]
        allocation = [AdjudicatorAllocation(debate(1), chair=assessor)]
        allocator = self.make_allocator()
        allocator.allocate_trainees(trainees, allocation, [aa.container for aa in allocation])
        self.assertEqual(self.trainees_by_room(allocation), {1: [10]})
        self.assertEqual(len(allocator.user_warnings), 1)
        self.assertIn("Adj 11", allocator.user_warnings[0])

    def test_panellist_assessor_counts(self):
        chair = adj(1, 4.5)
        panellist = adj(2, 4.0, assessor_level=3.0)
        trainees = [adj(10, 2.0)]
        allocation = [
            AdjudicatorAllocation(debate(1), chair=adj(3, 4.8)),
            AdjudicatorAllocation(debate(2), chair=chair, panellists=[panellist, adj(4, 3.5)]),
        ]
        allocator = self.make_allocator()
        allocator.allocate_trainees(trainees, allocation, [allocation[0].container])
        self.assertEqual(self.trainees_by_room(allocation), {1: [], 2: [10]})

    def test_avoids_repeat_assessor(self):
        a, b = adj(1, 4.0, assessor_level=3.0), adj(2, 4.0, assessor_level=3.0)
        trainee = adj(10, 2.0)
        # The trainee has had assessor a before; b would otherwise be the worse
        # fit (a more important room), but a repeat should matter more.
        history = StubHistory({(10, 1): [4]})
        allocation = [
            AdjudicatorAllocation(debate(1, importance=-2), chair=a),
            AdjudicatorAllocation(debate(2, importance=2), chair=b),
        ]
        allocator = self.make_allocator(history=history)
        allocator.allocate_trainees([trainee], allocation, [])
        self.assertEqual(self.trainees_by_room(allocation), {1: [], 2: [10]})

    def test_prefers_fewer_repeats_then_longest_ago(self):
        a, b, c = (adj(i, 4.0, assessor_level=3.0) for i in (1, 2, 3))
        trainee = adj(10, 2.0)
        history = StubHistory({
            (10, 1): [1, 3],  # twice
            (10, 2): [4],     # once, last round
            (10, 3): [2],     # once, longer ago
        })
        allocation = [AdjudicatorAllocation(debate(i), chair=x) for i, x in enumerate((a, b, c), start=1)]
        allocator = self.make_allocator(history=history)
        allocator.allocate_trainees([trainee], allocation, [])
        self.assertEqual(self.trainees_by_room(allocation), {1: [], 2: [], 3: [10]})

    def test_conflict_outweighs_repeat(self):
        a, b = adj(1, 4.0, assessor_level=3.0), adj(2, 4.0, assessor_level=3.0)
        trainee = adj(10, 2.0)
        history = StubHistory({(10, 1): [4]})
        conflicts = StubConflicts(adj_adj=[(10, 2)])
        allocation = [
            AdjudicatorAllocation(debate(1), chair=a),
            AdjudicatorAllocation(debate(2), chair=b),
        ]
        allocator = self.make_allocator(conflicts=conflicts, history=history)
        allocator.allocate_trainees([trainee], allocation, [])
        self.assertEqual(self.trainees_by_room(allocation), {1: [10], 2: []})

    def test_more_trainees_than_rooms_spread_evenly(self):
        a, b = adj(1, 4.0, assessor_level=3.0), adj(2, 4.0, assessor_level=3.0)
        trainees = [adj(i, 2.0) for i in range(10, 14)]
        allocation = [
            AdjudicatorAllocation(debate(1), chair=a),
            AdjudicatorAllocation(debate(2), chair=b),
        ]
        allocator = self.make_allocator()
        allocator.allocate_trainees(trainees, allocation, [])
        self.assertEqual([len(aa.trainees) for aa in allocation], [2, 2])
        self.assertEqual(allocator.user_warnings, [])
