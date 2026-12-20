import math
from datetime import timedelta
from io import StringIO
from unittest import mock

import numpy as np
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from clist.models import Contest, Problem, Resource
from logify.models import EventLog, EventStatus
from ranking.models import Account, Statistics
from ranking.problem_rating import calculate_division_performances, calculate_problem_rating
from utils.rating import get_weighted_rating


class DivisionPerformancesTest(SimpleTestCase):
    def test_ties_and_place_gaps_match_scalar_search_on_both_grids(self):
        for first in (0, -5000, 10000):
            with self.subTest(first=first):
                rows = [(1, first), (1, 1730.25), *((place, place * 113.75 % 5000) for place in range(5, 55))]
                wratings = [(1, rating) for _, rating in rows]
                cache = {}
                expected = {1: get_weighted_rating(wratings, 1, cache=cache)}
                for rank, (place, _) in enumerate(rows[2:], start=2):
                    expected[place] = get_weighted_rating(wratings, rank + 0.5, cache=cache)

                with mock.patch("ranking.problem_rating.get_weighted_rating", wraps=get_weighted_rating) as scalar:
                    assert calculate_division_performances(rows) == expected
                scalar.assert_not_called()

    def test_search_boundary_is_rechecked_once_for_a_tie(self):
        for rating in (2500, 2500 - 1e-10, 2500 + 1e-10):
            with self.subTest(rating=rating):
                expected = get_weighted_rating([(1, rating)] * 33, 16.5)
                with mock.patch("ranking.problem_rating.get_weighted_rating", wraps=get_weighted_rating) as scalar:
                    assert calculate_division_performances([(1, rating)] * 33) == {1: expected}
                scalar.assert_called_once()

    def test_float32_ratings_preserve_scalar_precision(self):
        rating = np.nextafter(np.float32(488.28125), np.float32(0))
        expected = get_weighted_rating([(1, rating)] * 33, 16.5)
        assert calculate_division_performances([(1, rating)] * 33) == {1: expected}


class ProblemRatingTest(SimpleTestCase):
    def test_fractional_weights_and_unweighted_probabilities(self):
        wratings = [(0.05, 1250.25), (0.9, 1920.5), (0.45, 1510.125)] * 24
        for solved in (0, 11.25, sum(weight for weight, _ in wratings)):
            with self.subTest(solved=solved):
                expected = get_weighted_rating(wratings, solved)
                with mock.patch("ranking.problem_rating.get_weighted_rating", wraps=get_weighted_rating) as scalar:
                    assert calculate_problem_rating(wratings, solved) == expected
                scalar.assert_not_called()

    def test_weighted_sum_near_target_preserves_addition_order(self):
        # At the first midpoint the ordered sum is above 1.6, but a pairwise sum can fall below it.
        wratings = [(1 - 0.9, 2500)] * 32
        expected = get_weighted_rating(wratings, 1.6)
        assert calculate_problem_rating(wratings, 1.6) == expected

    def test_all_and_none_solved_near_probability_threshold(self):
        n = 64
        p = 0.95 ** (1 / n)
        offset = 400 * math.log10(p / (1 - p))
        for rating, solved in ((2500 + offset, n / 2), (2500 - offset, 0)):
            for delta in (-1e-10, 0, 1e-10):
                with self.subTest(rating=rating, delta=delta):
                    wratings = [(0.5, rating + delta)] * n
                    expected = get_weighted_rating(wratings, solved)
                    with mock.patch("ranking.problem_rating.get_weighted_rating", wraps=get_weighted_rating) as scalar:
                        assert calculate_problem_rating(wratings, solved) == expected
                    scalar.assert_called_once()

    def test_float32_ratings_preserve_scalar_precision(self):
        rating = np.nextafter(np.float32(488.28125), np.float32(0))
        wratings = [(1, rating)] * 33
        assert calculate_problem_rating(wratings, 16.5) == get_weighted_rating(wratings, 16.5)


class CalculateProblemRatingTest(TestCase):
    def setUp(self):
        with mock.patch.object(Resource, "update_icon"):
            self.resource = Resource.objects.create(
                host="problem-rating.example.com",
                url="https://problem-rating.example.com/",
                enable=True,
                has_problem_rating=True,
                avg_rating=None,
            )
        end_time = timezone.now() - timedelta(days=1)
        self.contest = Contest.objects.create(
            resource=self.resource,
            title="Missing ratings",
            key="1",
            host=self.resource.host,
            url=self.resource.url + "contest/1",
            start_time=end_time - timedelta(hours=2),
            end_time=end_time,
            info={"problems": [{"short": "A", "name": "Task A", "rating": 1800}]},
        )
        self.problem = Problem.objects.create(
            resource=self.resource, contest=self.contest, key="A", name="Task A", short="A", rating=1800
        )
        self.problem.contests.add(self.contest)

    def add_statistic(self, key, place, old_rating=None, **addition):
        account = Account.objects.create(resource=self.resource, key=key)
        if old_rating is not None:
            addition["old_rating"] = old_rating
        addition.setdefault("problems", {"A": {"result": "+" if place == 1 else "-1"}})
        return Statistics.objects.create(
            resource=self.resource,
            contest=self.contest,
            account=account,
            place=str(place),
            place_as_int=place,
            addition=addition,
        )

    def calculate(self, force=True, **options):
        call_command("calculate_problem_rating", contest=self.contest.pk, force=force, stdout=StringIO(), **options)
        self.problem.refresh_from_db()
        self.contest.refresh_from_db()

    def test_missing_participant_rating_does_not_break_calculation(self):
        self.add_statistic("rated", 1, old_rating=1600)
        self.add_statistic("unrated", 2)

        self.calculate()

        assert isinstance(self.problem.rating, int)
        assert self.contest.problem_rating_hash
        assert EventLog.objects.get(name="calculate_problem_rating").status == EventStatus.COMPLETED

    def test_shared_problem_uses_separate_division_performances(self):
        problems = self.contest.info["problems"]
        self.contest.info["problems"] = {"division": {"first": problems, "second": problems}}
        self.contest.save(update_fields=["info"])
        for i in range(32):
            self.add_statistic(f"first-{i}", 1 if i < 2 else 3, old_rating=1200, division="first")
        self.add_statistic("second", 1, old_rating=2300, new_rating=2400, division="second")

        self.calculate()

        field = [(1, 1200)] * 32
        top = (get_weighted_rating(field, 1) + 1200) / 2
        rest = (get_weighted_rating(field, 17) + 1200) / 2
        single = (get_weighted_rating([(1, 2300)], 0.5) + 2300) / 2
        weight = 1 - 0.9
        ratings = [(weight / 2, top)] * 2 + [(weight, single)] + [(weight / 2, rest)] * 30
        assert self.problem.rating == round(get_weighted_rating(ratings, 2 * weight))

    def test_missing_rating_backfill_invalidates_hash(self):
        self.add_statistic("rated", 1, old_rating=1600)
        unrated = self.add_statistic("unrated", 2)
        self.calculate(force=False)
        original_hash = self.contest.problem_rating_hash
        original_rating = self.problem.rating

        unrated.addition["old_rating"] = 2600
        unrated.save(update_fields=["addition"])
        self.calculate(force=False)
        ordinary_rating = self.problem.rating

        assert self.contest.problem_rating_hash != original_hash
        assert ordinary_rating != original_rating
        assert EventLog.objects.filter(name="calculate_problem_rating").latest("pk").status == EventStatus.COMPLETED
        self.calculate()
        assert self.problem.rating == ordinary_rating

    def test_changed_rating_invalidates_hash(self):
        rated = self.add_statistic("rated", 1, old_rating=1600)
        self.calculate(force=False)
        original_hash = self.contest.problem_rating_hash
        original_rating = self.problem.rating

        rated.addition["old_rating"] = 2600
        rated.save(update_fields=["addition"])
        self.calculate(force=False)

        assert self.contest.problem_rating_hash != original_hash
        assert self.problem.rating != original_rating

    def test_unchanged_ratings_reuse_hash(self):
        self.add_statistic("rated", 1, old_rating=1600)
        self.add_statistic("unrated", 2)
        self.calculate(force=False)
        original_hash = self.contest.problem_rating_hash
        original_rating = self.problem.rating

        self.calculate(force=False)

        event = EventLog.objects.filter(name="calculate_problem_rating").latest("pk")
        assert event.status == EventStatus.SKIPPED
        assert event.message == "unchanged hash"
        assert self.contest.problem_rating_hash == original_hash
        assert self.problem.rating == original_rating

    def test_contest_without_ratings_keeps_existing_problem_rating(self):
        self.add_statistic("unrated", 1)

        self.calculate()

        assert self.problem.rating == 1800
        assert self.contest.info["problems"][0]["rating"] == 1800
        event = EventLog.objects.get(name="calculate_problem_rating")
        assert event.status == EventStatus.SKIPPED
        assert event.message == "no participant ratings"

    def test_zero_rating_is_valid(self):
        self.add_statistic("rated-zero", 1, old_rating=0)

        self.calculate()

        assert self.contest.problem_rating_hash
        assert EventLog.objects.get(name="calculate_problem_rating").status == EventStatus.COMPLETED

    def test_team_member_without_rating_is_skipped(self):
        self.add_statistic("rated", 1, old_rating=1600)
        self.add_statistic("team", 2, team_id="team", _members=[{"account": "unrated"}])
        Account.objects.create(resource=self.resource, key="unrated")

        self.calculate()

        assert isinstance(self.problem.rating, int)
        assert self.contest.problem_rating_hash

    def test_ignored_missing_team_member_without_average_rating_is_skipped(self):
        self.add_statistic("rated", 1, old_rating=1600)
        self.add_statistic("team", 2, team_id="team", _members=[{"account": "missing"}])

        self.calculate(ignore_missing_account=True)

        assert isinstance(self.problem.rating, int)
        assert self.contest.problem_rating_hash
