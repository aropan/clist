from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import SimpleTestCase

from ranking.management.modules import toph
from ranking.management.modules.excepts import ExceptionParseAccounts


class AccountProfileTest(SimpleTestCase):
    def test_toph_finds_ratings_between_unrelated_tables(self):
        other = "<table><tr><th colspan='2'>General</th></tr><tr><td>?</td><td>Help</td></tr></table>"
        ratings = """
            <table>
                <tr><th>Contest</th><th>Rating</th></tr>
                <tr><td><a href="/c/round-1">Round 1</a></td><td>1757</td></tr>
            </table>
        """
        with patch.object(toph, "REQ", new_callable=Mock) as req:
            req.get.return_value = other + ratings + other
            (profile,) = toph.Statistic.get_users_infos(["user"], None, [SimpleNamespace(info={})])
        assert profile["info"]["rating"] == 1757
        assert profile["contest_addition_update_params"]["update"] == {"round-1": {"new_rating": 1757}}

    def test_toph_does_not_replace_a_profile_from_an_unrelated_table(self):
        with patch.object(toph, "REQ", new_callable=Mock) as req:
            req.get.return_value = "<table><tr><th>General</th></tr></table>"
            with pytest.raises(ExceptionParseAccounts, match="ratings table"):
                next(toph.Statistic.get_users_infos(["user"], None, [SimpleNamespace(info={})]))
