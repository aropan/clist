from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase
from django.utils import timezone

from ranking.management.commands import parse_live_statistics
from ranking.models import ParseStatistics


class ParseLiveStatisticsScheduleTest(SimpleTestCase):
    def test_overdue_contests_do_not_sleep(self):
        clock = mock.Mock(return_value=timezone.now())
        schedules = [mock.Mock(contest=mock.Mock(pk=i), parse_time=None, delay=timedelta(seconds=30)) for i in range(2)]
        queryset = mock.Mock()
        queryset.select_related.side_effect = [schedules, []]

        def parse(*args, **kwargs):
            clock.return_value += timedelta(seconds=45)

        with (
            mock.patch.object(ParseStatistics.objects, "filter", return_value=queryset) as select,
            mock.patch.object(parse_live_statistics.timezone, "now", clock),
            mock.patch.object(parse_live_statistics, "call_command", side_effect=parse) as parser,
            mock.patch.object(parse_live_statistics.time, "sleep") as sleeper,
        ):
            call_command("parse_live_statistics")

        assert parser.call_count == 2
        assert select.call_count == 2
        sleeper.assert_not_called()
