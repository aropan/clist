from django.test import SimpleTestCase

from ranking.management.modules.yandex import get_ip_fields


class YandexIpGroupTests(SimpleTestCase):
    def test_orders_across_problems_and_preserves_returns_to_an_ip(self):
        first, second = "192.0.2.1", "192.0.2.2"
        problems = {
            "B": {"_submission_infos": [{"run_id": 2, "timestamp": 10, "ip": first}]},
            "A": {
                "_submission_infos": [
                    {"run_id": 5, "timestamp": 40, "ip": first},
                    {"run_id": 3, "timestamp": 20, "ip": first},
                    {"run_id": 1, "timestamp": 10, "ip": first},
                    {"run_id": 7, "timestamp": 30, "ip": second},
                ],
                "upsolving": {"_submission_infos": [{"run_id": 6, "timestamp": 50, "ip": second}]},
            },
        }
        assert get_ip_fields(problems) == {
            "_ips": [first, second],
            "_n_ips": 2,
            "_ip_groups": [f"{first}: A B", f"{second}: A", f"{first}: A"],
            "_n_ip_groups": 3,
        }

    def test_mixed_legacy_history_uses_run_ids_and_keeps_identical_groups(self):
        problems = {
            "A": {
                "_submission_infos": [
                    {"run_id": 30, "timestamp": 100, "ip": "192.0.2.1"},
                    {"run_id": 10, "ip": "192.0.2.1"},
                ]
            },
            "B": {"_submission_infos": [{"run_id": 20, "ip": "192.0.2.2"}]},
        }
        fields = get_ip_fields(problems)
        assert fields["_ip_groups"] == ["192.0.2.1: A", "192.0.2.2: B", "192.0.2.1: A"]
        assert fields["_n_ip_groups"] == 3

    def test_empty_history(self):
        assert get_ip_fields({"A": {"result": "+"}}) == {"_ips": [], "_n_ips": 0, "_ip_groups": [], "_n_ip_groups": 0}
