from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils.timezone import now

from clist.models import Contest, Problem, ProblemVerdict, Resource
from ranking.models import Account, Statistics
from true_coders.models import Coder, CoderProblem


class SetCoderProblemsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.resource = Resource(host="verdicts.example", enable=True)
        Resource.objects.bulk_create([cls.resource])
        cls.problem = Problem.objects.create(resource=cls.resource, key="shared", name="Shared")
        cls.contest = cls.add_contest("A")
        cls.first = Coder.objects.create(username="first")
        cls.second = Coder.objects.create(username="second")
        cls.resource_options = {"coders": [cls.first.username], "resources": [cls.resource.host]}
        cls.first_stat = cls.add_result(cls.first, cls.contest, {"result": "-1"})
        cls.add_result(cls.second, cls.contest, {"result": "-1"})

    @classmethod
    def add_contest(cls, key, problem=None):
        problem = problem or cls.problem
        contest = Contest.objects.create(
            resource=cls.resource,
            key=key,
            title=key,
            start_time=now() - timedelta(hours=2),
            end_time=now() - timedelta(hours=1),
            info={"problems": [{"code": problem.key, "short": key}]},
        )
        problem.contests.add(contest)
        return contest

    @classmethod
    def add_result(cls, coder, contest, result):
        account = Account.objects.create(resource=cls.resource, key=f"{coder.username}-{contest.key}")
        Account.coders.through.objects.create(account=account, coder=coder)
        return Statistics.objects.create(
            resource=cls.resource, account=account, contest=contest, addition={"problems": {contest.key: result}}
        )

    def refresh(self, **options):
        call_command("set_coder_problems", stdout=StringIO(), **options)

    def test_best_result_across_accounts_and_contests_only_updates_affected_coder(self):
        self.refresh(contest=self.contest.pk)
        first = self.first.verdicts.get()
        second = self.second.verdicts.get()
        other = self.add_contest("B")
        solved = self.add_result(self.first, other, {"upsolving": {"result": "+", "time_in_seconds": 4000}})

        self.refresh(contest=self.contest.pk)

        first.refresh_from_db()
        assert first.verdict == ProblemVerdict.SOLVED
        assert first.upsolving
        assert first.submission_time == other.start_time + timedelta(seconds=4000)
        assert first.statistic_id == solved.pk
        assert first.problem_key == "B"
        assert first.contest_id == other.pk
        assert self.second.verdicts.get().modified == second.modified

    def test_incremental_refresh_only_deletes_verdicts_for_changed_statistics(self):
        self.refresh(contest=self.contest.pk)
        cutoff = now()
        Statistics.objects.filter(pk=self.first_stat.pk).update(addition={}, modified=cutoff)

        self.refresh(contest=self.contest.pk, from_date=cutoff.isoformat())

        assert CoderProblem.objects.get().coder_id == self.second.pk

    def test_incremental_refresh_keeps_earlier_solution_from_another_contest(self):
        self.refresh(**self.resource_options)
        verdict = self.first.verdicts.get()
        assert verdict.verdict == ProblemVerdict.REJECT

        solved = self.add_result(self.first, self.add_contest("B"), {"result": "+"})
        cutoff = now()
        Statistics.objects.filter(pk=self.first_stat.pk).update(
            addition={"problems": {"A": {"result": "-2"}}}, modified=cutoff
        )
        self.refresh(from_date=cutoff.isoformat(), **self.resource_options)

        verdict.refresh_from_db()
        assert verdict.verdict == ProblemVerdict.SOLVED
        assert verdict.statistic_id == solved.pk

    def test_resource_refresh_preserves_unchanged_contests_until_account_is_unlinked(self):
        problem = Problem.objects.create(resource=self.resource, key="other", name="Other")
        other = self.add_result(self.first, self.add_contest("B", problem), {"result": "+"})
        self.refresh(**self.resource_options)
        assert self.first.verdicts.count() == 2

        cutoff = now()
        Statistics.objects.filter(pk=self.first_stat.pk).update(addition={}, modified=cutoff)
        self.refresh(from_date=cutoff.isoformat(), **self.resource_options)
        assert self.first.verdicts.get().problem_id == problem.pk

        with self.captureOnCommitCallbacks(execute=True):
            other.account.coders.remove(self.first)
        assert not self.first.verdicts.exists()
