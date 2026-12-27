from unittest.mock import patch

from django.test import TestCase

from clist.models import Problem
from ranking.management.modules.projecteuler import Statistic
from ranking.tests.test_parse_statistic import StandingsFixture


class ProjectEulerTest(StandingsFixture, TestCase):
    def test_problem_is_visible_without_fastest_solvers(self):
        self.contest.key = "1008"
        self.contest.title = "Problem 1008. Functional Inverse"
        self.contest.url = "https://projecteuler.net/problem=1008"
        self.contest.parsed_time = None
        self.contest.save(update_fields=["key", "title", "url", "parsed_time"])

        with patch.object(Statistic, "refresh_proxy"):
            self.run_with_plugin(Statistic, without_set_coder_problems=True)

        self.contest.refresh_from_db()
        assert self.contest.n_problems == 1
        assert not self.contest.statistics_set.exists()
        assert "n_total" not in self.contest.info["problems"][0]
        problem = Problem.visible_objects.get(resource=self.resource, contests=self.contest)
        assert problem.key == "1008"
        assert problem.name == "Functional Inverse"
        assert problem.url == self.contest.url
