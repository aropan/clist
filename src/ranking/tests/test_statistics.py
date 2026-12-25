from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils.timezone import now

from clist.models import Contest, Resource
from ranking.models import Account, Statistics


class StatisticsAccountCountersTest(TestCase):
    def setUp(self):
        with mock.patch.object(Resource, "update_icon"):
            self.resource = Resource.objects.create(
                host="statistics.example", url="https://statistics.example/", enable=True
            )
        self.account = Account.objects.create(resource=self.resource, key="coder")
        self.contests = [
            Contest.objects.create(
                resource=self.resource,
                key=str(index),
                title=f"Contest {index}",
                url=f"https://statistics.example/{index}",
                start_time=now() - timedelta(days=2),
                end_time=now() - timedelta(days=1),
            )
            for index in range(2)
        ]

    def create_statistic(self, contest, **kwargs):
        return Statistics.objects.create(
            resource=self.resource, account=self.account, contest=contest, skip_in_stats=True, **kwargs
        )

    def test_stale_account_preserves_counters_and_latest_activity(self):
        # Both parsers loaded the account before either result was saved.
        stale = Account.objects.get(pk=self.account.pk)
        latest = self.contests[0].end_time
        first = Statistics.objects.create(
            resource=self.resource,
            account=self.account,
            contest=self.contests[0],
            solving=3,
            last_activity=latest,
            addition={"new_rating": 1500},
        )
        # One result insert and one account update for all counters and dates.
        with self.assertNumQueries(2):
            Statistics.objects.create(
                resource=self.resource,
                account=stale,
                contest=self.contests[1],
                solving=5,
                last_activity=latest - timedelta(hours=1),
                addition={"new_rating": 1400},
            )
        assert (stale.n_contests, stale.solving) == (2, 8)
        assert stale.last_activity == stale.last_rating_activity == latest

        first.delete()
        self.account.refresh_from_db()
        assert (self.account.n_contests, self.account.solving) == (1, 5)

    def test_cached_statistics_with_separate_accounts_keep_all_contributions(self):
        for contest in self.contests:
            self.create_statistic(contest)
        first, second = Statistics.objects.select_related("account").order_by("contest_id")

        for count, (statistic, short) in enumerate(((first, "A"), (second, "A"), (first, "B")), 1):
            statistic.addition.setdefault("problems", {})[short] = {"upsolving": {"result": "+"}}
            statistic.save(update_fields=["addition"])
            self.account.refresh_from_db()
            assert self.account.n_upsolved == count
            assert self.account.total_solving == count
            assert statistic.account.n_upsolved == count

    def test_repeated_saves_and_delete_use_last_saved_scores(self):
        statistic = self.create_statistic(
            self.contests[0],
            solving=200,
            addition={
                "problems": {"A": {"result": 200, "partial": True, "upsolving": {"result": 300, "partial": True}}}
            },
        )
        self.account.info["unsaved"] = True
        for score in (500, 500, 400):
            statistic.addition["problems"]["A"]["upsolving"] = {"result": score, "partial": score < 500}
            statistic.save(update_fields=["addition"])
            account = Account.objects.get(pk=self.account.pk)
            assert account.total_solving == score
            assert account.upsolving == score - 200
            assert account.n_upsolved == (score == 500)
            assert statistic.account.total_solving == score
            assert self.account.info["unsaved"] is True

        statistic.delete()

        self.account.refresh_from_db()
        assert self.account.total_solving == 0
        assert self.account.upsolving == 0
        assert self.account.n_upsolved == 0

    def test_skipped_result_retains_score_medal_and_place_contributions(self):
        statistic = self.create_statistic(
            self.contests[0],
            place_as_int=1,
            addition={"medal": "gold", "problems": {"A": {"result": "+", "first_ac": True}}},
            last_activity=now(),
        )
        account = self.account
        assert account.n_contests == 0
        assert account.last_activity is None
        assert account.n_gold == account.n_first_places == account.n_first_ac == 1
        assert account.n_silver is None
        statistic.place_as_int = 2
        statistic.addition = {"medal": "silver", "problems": {"A": {"upsolving": {"result": "+"}}}}
        statistic.save()
        statistic.save()
        assert account.n_gold == account.n_first_places == account.n_first_ac == 0
        assert account.n_silver == account.n_second_places == account.n_medals == account.n_upsolved == 1
        statistic.delete()
        assert account.n_silver == account.n_second_places == account.n_medals == account.n_upsolved == 0
        account.refresh_from_db()
        assert account.n_places == account.n_medals == account.n_total_solved == 0

    def test_minor_contest_only_advances_unrated_activity_and_participation(self):
        contest = self.contests[0]
        contest.kind = "minor"
        contest.save(update_fields=["kind"])
        Statistics.objects.create(
            resource=self.resource,
            account=self.account,
            contest=contest,
            solving=3,
            addition={"new_rating": 1234},
            last_activity=contest.end_time,
        )
        assert self.account.n_contests == 1
        assert self.account.last_activity == contest.end_time
        assert self.account.last_rating_activity is None
        assert self.account.solving == 0
