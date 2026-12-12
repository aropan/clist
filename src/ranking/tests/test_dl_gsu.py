from unittest.mock import Mock, call, patch

import pytest
from django.test import SimpleTestCase
from django.utils import timezone

from ranking.management.modules import dl_gsu
from ranking.management.modules.excepts import ExceptionParseStandings


class DlGsuAuthenticationTest(SimpleTestCase):
    def setUp(self):
        self.parser = dl_gsu.Statistic(
            name="Training",
            start_time=timezone.now(),
            url="https://dl.gsu.by/",
            standings_url="http://dl.gsu.by/restable.jsp?hid=42",
            info={},
        )

    def test_expired_training_standings_and_acm_results_use_https(self):
        table = """
            <table bgcolor="silver">
              <tr><th>Имя</th><th><a href="task.jsp">A</a></th></tr>
              <tr><td><a href="user.jsp?id=7">Player</a></td><td>{}</td></tr>
            </table>
        """
        requester = Mock(wraps=dl_gsu.req, current_url="https://dl.gsu.by/expired.asp")
        requester.get.side_effect = [
            '<form name="logon" method="post" action="login.jsp"></form>',
            "desk",
            table.format("50") + '<b><a href="http://dl.gsu.by/acm.jsp">ACM</a></b>',
            table.format("-1"),
        ]
        with (
            patch.object(dl_gsu, "req", requester),
            patch.object(dl_gsu.conf, "DLGSU_ID", "test-id"),
            patch.object(dl_gsu.conf, "DLGSU_PASSWORD", "test-password"),
        ):
            standings = self.parser.get_standings()

        assert standings["result"]["7"]["problems"]["A"] == {"result": "50", "partial": True}
        target = "https://dl.gsu.by/restable.jsp?hid=42"
        assert requester.get.call_args_list[0] == call(target)
        assert requester.get.call_args_list[-2:] == [
            call(target, refresh_cache=True),
            call("https://dl.gsu.by/acm.jsp"),
        ]

    def test_missing_table_is_a_parse_error(self):
        requester = Mock(current_url="https://dl.gsu.by/")
        requester.get.return_value = "<html>No standings</html>"
        requester.form.return_value = None
        with patch.object(dl_gsu, "req", requester), pytest.raises(ExceptionParseStandings, match="standings table"):
            self.parser.get_standings()

    def test_authentication_rejects_external_form_action(self):
        requester = Mock(current_url="https://dl.gsu.by/expired.asp")
        form = {"method": "post", "url": "//other.example/login.jsp", "post": {}}
        with patch.object(dl_gsu, "req", requester), pytest.raises(ExceptionParseStandings, match="Unexpected"):
            self.parser._submit_auth_form(form)
        requester.get.assert_not_called()

    def test_authenticated_page_replaces_expired_cached_response(self):
        target_url = "https://dl.gsu.by/tasks/taskchoi.jsp?c.id=19"
        login_form = {
            "method": "post",
            "url": "login.jsp",
            "post": {"logon": "login"},
        }
        redirect_form = {
            "method": "post",
            "url": "/logon.asp",
            "post": {"logon": "submit"},
        }
        requester = Mock()
        requester.current_url = "https://dl.gsu.by/expired.asp"
        requester.get.side_effect = ["expired", "redirect", "desk", "standings"]
        requester.form.side_effect = [login_form, redirect_form, None]

        with (
            patch.object(dl_gsu, "req", requester),
            patch.object(dl_gsu.conf, "DLGSU_ID", "test-id"),
            patch.object(dl_gsu.conf, "DLGSU_PASSWORD", "test-password"),
        ):
            assert dl_gsu.Statistic._get(target_url) == "standings"

        assert requester.get.call_args_list == [
            call(target_url),
            call(
                "https://dl.gsu.by/login.jsp",
                post={"logon": "login", "id": "test-id", "password": "test-password"},
                content_type=None,
                caching=False,
            ),
            call(
                "https://dl.gsu.by/logon.asp",
                post={"logon": "submit"},
                content_type=None,
                caching=False,
            ),
            call(target_url, refresh_cache=True),
        ]
