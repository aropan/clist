import contextlib
import html
import os
import random
import re
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor as PoolExecutor
from copy import deepcopy
from datetime import timedelta
from itertools import groupby
from operator import itemgetter
from typing import ClassVar
from urllib.parse import urljoin

from django.utils import timezone
from ipwhois import IPWhois

from clist.templatetags.extras import as_number, get_item, is_improved_solution
from logify import live as tqdm
from my_oauth.models import Service
from ranking.management.modules.common import LOG, REQ, BaseModule, parsed_table
from ranking.management.modules.common.locator import Locator
from ranking.management.modules.excepts import ExceptionParseStandings, FailOnGetResponse
from utils.mathutils import max_with_none
from utils.ratelimiter import RateLimiter
from utils.timetools import parse_datetime


def normalize_standings_url(url):
    if not url:
        return None
    url = re.sub(r"enter/?", "", url)
    url = re.sub(r"\?.*$", "", url)
    url = re.sub(r"/?$", "", url)
    if not url.endswith("/standings"):
        url = os.path.join(url, "standings")
    return url


def request_get(*args, **kwargs):
    return REQ.get(*args, with_curl=True, **kwargs)


def get_ip_fields(problems):
    submissions = [
        (info.get("timestamp"), info["run_id"], info["ip"], short)
        for short, problem in problems.items()
        for info in problem.get("_submission_infos", [])
    ]
    # Older cached submissions only have run IDs to establish their order.
    order = itemgetter(0, 1) if all(timestamp is not None for timestamp, *_ in submissions) else itemgetter(1)
    submissions.sort(key=order)

    ips = set()
    groups = []
    for ip, entries in groupby(submissions, key=itemgetter(2)):
        ips.add(ip)
        shorts = dict.fromkeys(short for _, _, _, short in entries)
        groups.append(f"{ip}: {' '.join(shorts)}")
    return {"_ips": sorted(ips), "_n_ips": len(ips), "_ip_groups": groups, "_n_ip_groups": len(groups)}


class Statistic(BaseModule):
    YANDEX_API_URL = "https://api.contest.yandex.net/api/public/v2"
    SUBMISSION_FIELDS_MAPPING: ClassVar = {
        "result": lambda submission: as_number(submission.get("finalScore")),
        "submission_id": "runId",
        "verdict_full": "verdict",
        "verdict": lambda submission: "".join(filter(str.isupper, submission["verdict"])),
        "max_memory_usage": "maxMemoryUsage",
        "max_time_usage": "maxTimeUsage",
        "time_in_seconds": lambda submission: submission["timeFromStart"] / 1000,
        "language": "compiler",
    }

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if not self.standings_url:
            self.standings_url = normalize_standings_url(self.url)

    def _get_headers(self) -> dict | None:
        coder_pk = get_item(self.resource.info, "statistics.competitive_hustle_coder_pk")
        if not coder_pk:
            return None

        ouath_service = Service.objects.get(name="yandex-contest")
        oauth_token = ouath_service.token_set.filter(coder__pk=coder_pk).first()
        if not oauth_token:
            return None

        access_token = oauth_token.get_access_token()
        headers = {"Authorization": f"OAuth {access_token}"}
        return headers

    def _get_all_submissions(self, contest_id):
        if not contest_id:
            return
        headers = self._get_headers()
        if not headers:
            return

        page = 0
        size = 10000
        total = None
        n_submissions = 0
        progress = tqdm.tqdm(total=1, desc="submission pages", unit="page")
        while total is None or page * size < total:
            page += 1
            url = f"{Statistic.YANDEX_API_URL}/contests/{contest_id}/submissions?page={page}&pageSize={size}"
            try:
                data = request_get(url, headers=headers, return_json=True)
            except FailOnGetResponse as e:
                LOG.warning(f"Fail to get submission ids: {e}")
                progress.total = progress.n + 1
                progress.update()
                break
            total = data["count"]
            progress.total = max((total - 1) // size + 1, 1)
            progress.update()
            for submission in data["submissions"]:
                n_submissions += 1
                yield submission
        progress.close()
        LOG.info(f"{n_submissions} submissions fetched from {contest_id} contest")

    def _get_submission_infos(self, names_result):
        already_processed = set()
        submission_infos = {}
        max_run_id = self.contest.variables.get("max_run_id")
        for row in names_result.values():
            name = row.get("name")
            problems = row.get("problems")
            if not name or not problems:
                continue

            for short in problems:
                for path in ([short], [short, "upsolving"]):
                    problem = get_item(problems, path)
                    if not problem or not (problem_submission_infos := problem.get("_submission_infos")):
                        continue

                    if max_run_id:
                        problem_submission_infos = [
                            info for info in problem_submission_infos if info["run_id"] <= max_run_id
                        ]
                    for submission_info in problem_submission_infos:
                        already_processed.add(submission_info["run_id"])

                    row_problems = submission_infos.setdefault(name, {})
                    for key in path:
                        row_problems = row_problems.setdefault(key, {})
                    row_problems["_submission_infos"] = problem_submission_infos

        headers = self._get_headers()
        submissions = list(self._get_all_submissions(self.key))
        if not headers or not submissions:
            return submission_infos, None

        run_ids = [s["id"] for s in submissions if s["author"] in names_result]
        run_ids = [run_id for run_id in run_ids if run_id not in already_processed]
        if max_run_id:
            run_ids = [run_id for run_id in run_ids if run_id <= max_run_id]
        random.shuffle(run_ids)

        LOG.info(f"{len(run_ids)} submissions to fetch, already {len(already_processed)}, total {len(submissions)}")

        stop_fetch_submissions = False
        finish_time = timezone.now() + timedelta(minutes=30)
        rate_limiter = RateLimiter(max_calls=4, period=1)
        n_success = 0
        n_fail = 0
        success_rate = 1
        success_rate_alpha = 0.1

        def fetch_submissions(page):
            nonlocal stop_fetch_submissions, n_success, n_fail, success_rate
            if stop_fetch_submissions:
                return None
            if timezone.now() > finish_time:
                LOG.warning("Fetch submissions timeout")
                stop_fetch_submissions = True
                return None
            with rate_limiter:
                offset = batch_size * page
                run_ids_query = "&".join(f"runIds={run_id}" for run_id in run_ids[offset : offset + batch_size])
                url = f"{Statistic.YANDEX_API_URL}/contests/{self.key}/submissions/multiple?{run_ids_query}"
                try:
                    submissions = request_get(url, headers=headers, return_json=True)
                    n_success += 1
                    return submissions
                except FailOnGetResponse as e:
                    n_fail += 1
                    n_total = n_success + n_fail
                    success_rate += (n_success / n_total - success_rate) * success_rate_alpha
                    LOG.warning(f"Fail to get submission infos: {e}, url = {url}, success rate = {success_rate:.2%}")
                    if n_total >= 10 and success_rate < 0.3:
                        stop_fetch_submissions = True

        run_ids = list(set(run_ids))
        batch_size = 10
        n_page = (len(run_ids) - 1) // batch_size + 1
        n_processed = len(already_processed)
        n_total = len(run_ids) + n_processed
        with PoolExecutor(max_workers=8) as executor, tqdm.tqdm(total=n_page, desc="fetch submissions") as pbar:
            for submissions in executor.map(fetch_submissions, range(n_page)):
                pbar.update()
                if submissions is None:
                    continue
                for submission in submissions:
                    submission_time = parse_datetime(submission["submissionTime"])
                    upsolving = submission_time >= self.end_time and not max_run_id
                    n_processed += 1
                    name = submission["participantInfo"]["name"]
                    short = submission["problemAlias"]
                    submission_score = submission.get("finalScore")
                    submission_problem = submission_infos.setdefault(name, {}).setdefault(short, {})
                    problem = get_item(names_result[name], ("problems", short), {})
                    if upsolving:
                        problem = problem.setdefault("upsolving", {})
                        submission_problem = submission_problem.setdefault("upsolving", {})
                    fields_data = problem or submission_problem
                    if not fields_data or (
                        as_number(submission_score) == as_number(fields_data.get("result"))
                        and ("submission_id" not in fields_data or submission["runId"] < fields_data["submission_id"])
                    ):
                        for field, source in Statistic.SUBMISSION_FIELDS_MAPPING.items():
                            value = source(submission) if callable(source) else submission[source]
                            fields_data[field] = value

                    submission_info = {
                        "ip": submission["ip"],
                        "run_id": submission["runId"],
                        "timestamp": submission_time.timestamp(),
                    }
                    submission_problem.setdefault("_submission_infos", []).append(submission_info)

        submissions_percentage = 100 * n_processed / n_total if n_total else False
        return submission_infos, submissions_percentage

    def _get_upsolving_submissions(self, contest, problems_info, names_result):
        submissions_info = self.contest.submissions_info
        last_upsolving_submission_time = parse_datetime(submissions_info.get("last_upsolving_submission_time"))
        last_upsolving_submission_id = submissions_info.get("last_upsolving_submission_id")
        max_submission_time = last_upsolving_submission_time
        max_submission_id = last_upsolving_submission_id
        counters = defaultdict(int)

        for contest_key, contest_url in (
            (contest.upsolving_key, contest.upsolving_url),
            (contest.key, contest.standings_url),
        ):
            if counters:
                break
            if contest_url:
                contest_url = re.sub(r"standings/?", "", contest_url)
            for submission in self._get_all_submissions(contest_key):
                submission_id = submission["id"]
                submission_time = parse_datetime(submission["submissionTime"])

                max_submission_id = max_with_none(max_submission_id, submission_id)
                max_submission_time = max_with_none(max_submission_time, submission_time)

                if last_upsolving_submission_time and submission_time <= last_upsolving_submission_time:
                    counters["n_time_skipped"] += 1
                    continue
                if last_upsolving_submission_id and submission_id <= last_upsolving_submission_id:
                    counters["n_id_skipped"] += 1
                    continue

                name = submission["author"]
                if name not in names_result:
                    counters["n_missed_name"] += 1
                    continue
                if submission_time < contest.end_time:
                    counters["n_contest_skipped"] += 1
                    continue
                short = submission["problemAlias"]
                if short not in problems_info:
                    counters["n_missed_problem"] += 1
                    continue
                row = names_result[name]

                submission_result = submission["score"]
                submission_info = {
                    "problem": short,
                    "submission_id": submission_id,
                    "submission_time": submission_time.timestamp(),
                    "verdict_full": submission["verdict"],
                    "verdict": "".join(filter(str.isupper, submission["verdict"])),
                    "max_memory_usage": submission["memory"],
                    "max_time_usage": submission["time"],
                    "time_in_seconds": submission["timeFromStart"] / 1000,
                    "language": submission["compiler"],
                    "test": submission["test"],
                }

                problem = get_item(row, ("problems", short, "upsolving"))
                submission_result_value = as_number(submission_result, default=0)
                problem_result_value = as_number(problem and problem.get("result"), default=0)
                if (
                    problem
                    and submission_result_value >= problem_result_value
                    and (
                        "submission_time" not in problem
                        or submission_info["submission_time"] < problem["submission_time"]
                    )
                ):
                    counters["n_updated"] += 1
                    problem.update(submission_info)
                    if "result" not in problem or submission_result_value > problem_result_value:
                        problem["result"] = submission_result_value

                submission_info["result"] = submission_result
                problem_info = deepcopy(problems_info[short])
                if contest_url:
                    problem_info["url"] = urljoin(contest_url, f"problems/{short}")
                row.setdefault("upsolving_submissions", []).append({
                    "contest": contest,
                    "problem": problem_info,
                    "info": submission_info,
                })
                row["_last_submission"] = max_with_none(row.get("_last_submission"), submission_time)
                counters["n_upsolving"] += 1
        if max_submission_time:
            submissions_info["last_upsolving_submission_time"] = max_submission_time.isoformat()
        if max_submission_id:
            submissions_info["last_upsolving_submission_id"] = max_submission_id

        sorted_counters = dict(sorted(counters.items(), key=lambda x: x[1], reverse=True))
        LOG.info(f"Upsolving submissions: {sorted_counters}")
        return sorted_counters

    def _get_account_renaming(self, contset_ids):
        headers = self._get_headers()
        if not headers:
            return {}

        name2logins = defaultdict(list)
        login2name = {}
        for contest_id in contset_ids:
            if not contest_id:
                continue

            try:
                page = 1
                page_size = 1000
                while True:
                    url = f"{Statistic.YANDEX_API_URL}/contests/{contest_id}/standings?page={page}&pageSize={page_size}"
                    standings_data = request_get(url, headers=headers, return_json=True)
                    processed_participant_ids = set()
                    participant_names = set()
                    n_rows = 0
                    for standings_row in standings_data["rows"]:
                        participant = standings_row["participantInfo"]
                        if participant["id"] in processed_participant_ids:
                            continue
                        processed_participant_ids.add(participant["id"])
                        n_rows += 1
                        name = participant["name"]
                        if name not in participant_names:
                            participant_names.add(name)
                        if login := participant.get("login"):
                            if login not in name2logins[name]:
                                name2logins[name].append(login)
                            login2name[login] = name
                    if n_rows < page_size:
                        break
                    page += 1
                url = f"{Statistic.YANDEX_API_URL}/contests/{contest_id}/participants"
                data = request_get(url, headers=headers, return_json=True)
            except FailOnGetResponse:
                continue
            for participant in data:
                name = participant["name"]
                if name in participant_names:
                    continue
                if login := participant.get("login"):
                    if login not in name2logins[name]:
                        name2logins[name].append(login)
                    login2name[login] = name
        LOG.info(f"Found {len(name2logins)} participant names and {len(login2name)} participant logins")
        return name2logins

    def _get_api_standings(self, contest_id) -> tuple[dict, dict] | None:
        headers = self._get_headers()
        if not headers:
            return None

        page = 1
        page_size = 1000
        result = {}
        problems_info = OrderedDict()
        while True:
            url = f"{Statistic.YANDEX_API_URL}/contests/{contest_id}/standings?page={page}&pageSize={page_size}"
            standings_data = request_get(url, headers=headers, return_json=True)
            if page == 1:
                for problem in standings_data["titles"]:
                    short = problem["title"]
                    problems_info[short] = {"short": short, "name": problem["name"]}
            for standings_row in standings_data["rows"]:
                participant = standings_row["participantInfo"]
                member = participant["login"]
                row = {"member": member, "name": participant["name"]}

                place_from = standings_row["placeFrom"][0]
                place_to = standings_row["placeTo"][0]
                if place_from == place_to:
                    row["place"] = place_from
                else:
                    row["place"] = f"{place_from}-{place_to}"
                row["solving"] = standings_row["score"]
                result[member] = row

                problems = row.setdefault("problems", {})
                for problem_result, problem_info in zip(standings_row["problemResults"], standings_data["titles"]):
                    status = problem_result["status"]
                    if status == "NOT_SUBMITTED":
                        continue
                    short = problem_info["title"]
                    problem = problems.setdefault(short, {})
                    problem["result"] = problem_result["score"]
                    problem["time"] = self.to_time(problem_result["submitDelay"] / 60, 2)
                    problem["time_in_seconds"] = problem_result["submitDelay"]
                    problem["verdict"] = status
            if len(standings_data["rows"]) < page_size:
                break
            page += 1
        return result, problems_info

    def _transfer_submission_infos(self, row, statistics_problems):
        problems = row["problems"]
        for short in statistics_problems:
            problems.setdefault(short, {})
        for short, problem in problems.items():
            if short not in statistics_problems:
                continue
            statistics_problem = statistics_problems[short]
            for key, value in statistics_problem.items():
                if (key in Statistic.SUBMISSION_FIELDS_MAPPING and key not in problem) or key in {
                    "_submission_infos",
                    "upsolving",
                }:
                    problem[key] = value

    def get_standings(self, users=None, statistics=None, **kwargs):
        if not hasattr(self, "season"):
            year = self.start_time.year - (0 if self.start_time.month > 8 else 1)
            season = f"{year}-{year + 1}"
        else:
            season = self.season

        result = {}
        problems_info = OrderedDict()
        standings_by_submissions = get_item(self.info, "standings.by_submissions")

        if not re.search(r"/[0-9]+/", self.standings_url):
            return {}

        name2logins = self._get_account_renaming([self.contest.key, self.contest.upsolving_key])

        for url, upsolving in (
            (self.standings_url, False),
            (normalize_standings_url(self.contest.upsolving_url), True),
        ):
            if not url:
                continue

            tqdm_pagination = None
            n_page = 1
            while True:
                page = request_get(url)

                if n_page == 1:
                    pages = re.findall(r'<a[^>]*href="[^"]*standings[^"]*p[^"]*=([0-9]+)"[^>]*>', page)
                    if pages:
                        max_page = max(map(int, pages))
                        tqdm_pagination = tqdm.tqdm(total=max_page, desc="fetch standings pages")

                match = re.search(
                    r'<table[^>]*class="[^"]*standings[^>]*>.*?</table>',
                    page,
                    re.MULTILINE | re.DOTALL,
                )
                if not match:
                    if standings_by_submissions:
                        LOG.warning(f"Not found table standings for {url}")
                        break
                    empty_message = re.search(
                        r'<div class="msg msg_type_info">\s*(?:<span[^>]*>.*?</span>)?'
                        r"\s*(?:Нет результатов|No results)\s*</div>",
                        page,
                        re.DOTALL,
                    )
                    if empty_message and not upsolving and n_page == 1 and not pages:
                        return {"action": "skip", "keep_results": True}
                    raise ExceptionParseStandings("Not found table standings")

                html_table = match.group(0)
                unnamed_fields = self.info.get("standings", {}).get("unnamed_fields", [])
                table = parsed_table.ParsedTable(html_table, unnamed_fields=unnamed_fields)

                for r in table:
                    row = {}
                    problems = row.setdefault("problems", {})
                    solved = 0
                    has_solved = False
                    for k, v in list(r.items()):
                        if "table__cell_role_result" in v.attrs["class"]:
                            letter = k.split(" ", 1)[0]
                            if letter == "X":
                                continue
                            if not upsolving:
                                p = problems_info.setdefault(letter, {"short": letter})
                                names = v.header.node.xpath(".//span/@title")
                                if len(names) == 1:
                                    name = html.unescape(names[0])
                                    sample = re.search(r"\((?P<full>[0-9]+)\s*балл.{,3}\)$", name, re.I)
                                    if sample:
                                        st, _ = sample.span()
                                        name = name[:st].strip()
                                        p["full_score"] = int(sample.group("full"))
                                    p["name"] = name

                            p = problems.setdefault(letter, {})
                            if upsolving:
                                p = p.setdefault("upsolving", {})
                            n = v.column.node
                            if n.xpath('img[contains(@class,"image_type_success")]'):
                                res = "+"
                                p["binary"] = True
                            elif n.xpath('img[contains(@class,"image_type_fail")]'):
                                res = "-"
                                p["binary"] = False
                            else:
                                res = v.value.split(" ", 1)[0]
                                res = res.replace(",", "")
                                res = res.replace("—", "-")
                                if not res.startswith("?") and res != "+" and as_number(res, force=True) is None:
                                    problems.pop(letter)
                                    continue
                            p["result"] = res
                            if " " in v.value:
                                p["time"] = v.value.split(" ", 1)[-1]
                            if "table__cell_firstSolved_true" in v.attrs["class"]:
                                p["first_ac"] = True
                            if "+" in res or res.startswith("100"):
                                solved += 1
                            with contextlib.suppress(ValueError):
                                has_solved = has_solved or ("+" not in res and float(res) > 0)
                        elif "table__cell_role_participant" in v.attrs["class"]:
                            title = v.column.node.xpath(".//@title")
                            name = str(title[0]) if title else v.value.replace(" ", "", 1)
                            row["name"] = name
                            row["member"] = name if " " not in name else f"{name} {season}"

                            country = v.column.node.xpath(".//div[contains(@class,'country-flag')]/@title")
                            if country:
                                row["country"] = str(country[0])

                        elif "table__cell_role_place" in v.attrs["class"]:
                            row["place"] = v.value
                        elif "table__header_type_penalty" in v.attrs["class"]:
                            row["penalty"] = int(v.value) if re.match(r"^-?[0-9]+$", v.value) else v.value
                        elif "table__header_type_score" in v.attrs["class"]:
                            row["solving"] = as_number(v.value.replace(",", ""))
                    if has_solved:
                        row["solved"] = {"solving": solved}
                    if not problems:
                        continue

                    member = row["member"]

                    def set_member(new_member, row=row):
                        nonlocal member
                        if member == new_member:
                            return
                        if statistics and member in statistics:
                            statistics[new_member] = statistics.pop(member)
                            row["previous_member"] = member
                        member = new_member
                        row["member"] = member

                    if name2logins:
                        name = row["name"]
                        member_prefix = get_item(self.resource.info, "statistics.ensure_login_for_member_prefix")
                        if member_prefix and member.startswith(member_prefix) and name not in name2logins:
                            raise ExceptionParseStandings(f"Not found {name}({member}) in name2logins")
                        logins = name2logins[name]
                        row["_logins"] = logins
                        for login in logins:
                            if member in result:
                                break
                            set_member(login)
                            if "previous_member" in row:
                                break
                    elif self.resource.has_standings_renamed_account and (
                        renaming := self.resource.accountrenaming_set.filter(old_key=member).first()
                    ):
                        set_member(renaming.new_key)

                    statistics_problems = get_item(statistics, (member, "problems"), {})

                    if upsolving:
                        if member not in result:
                            for field in "place", "penalty", "solving":
                                row.pop(field, None)
                            row["_no_update_n_contests"] = True
                            result[member] = row
                        else:
                            result_problems = result[member]["problems"]
                            for short, problem in problems.items():
                                p = result_problems.setdefault(short, {})
                                if is_improved_solution(problem["upsolving"], p):
                                    p["upsolving"] = problem["upsolving"]

                        if self.contest.submissions_info and statistics_problems:
                            for short, problem in problems.items():
                                if not (upsolving := get_item(problem, "upsolving")):
                                    continue
                                if not (old_upsolving := get_item(statistics_problems, (short, "upsolving"))):
                                    continue
                                if as_number(upsolving["result"]) != as_number(old_upsolving["result"]):
                                    continue
                                upsolving.update(old_upsolving)
                        continue

                    self._transfer_submission_infos(row, statistics_problems)

                    result[member] = row
                if tqdm_pagination:
                    tqdm_pagination.update()
                n_page += 1
                match = re.search(
                    f'<a[^>]*href="(?P<href>[^"]*standings[^"]*p[^"]*={n_page})"[^>]*>',
                    page,
                )
                if not match:
                    break
                url = urljoin(url, match.group("href"))
            if tqdm_pagination:
                tqdm_pagination.close()

        hidden_fields = set(Locator.location_fields)
        default_locations = get_item(self.resource, "info.standings.default_locations")
        with Locator(default_locations=default_locations) as locator:
            for row in tqdm.tqdm(result.values(), desc="fetch locations"):
                if "country" in row:
                    continue
                name = row["name"]
                match = re.search(r",\s*(?P<address>[^,]+)$", name)
                if not match:
                    continue
                address = match.group("address")
                location = locator.get_location_dict(address, lang="ru")
                if not location:
                    continue
                row.update(location)

        standings_by_submissions = standings_by_submissions and not result
        if standings_by_submissions:
            api_standings = self._get_api_standings(self.key)
            if not api_standings:
                raise ExceptionParseStandings("Fail to get standings by submissions")
            result, problems_info = api_standings
            for member, row in result.items():
                statistics_problems = get_item(statistics, (member, "problems"), {})
                self._transfer_submission_infos(row, statistics_problems)

        names_result = {row["name"]: row for row in result.values()}
        submission_infos, submissions_percentage = self._get_submission_infos(names_result)
        whois = self.info.setdefault("_whois", {})
        contest_ips = set()
        contest_n_ips = set()
        contest_whois = defaultdict(set)

        for row in result.values():
            name = row["name"]
            if name not in submission_infos:
                continue

            row["problems"] = self.merge_dict(submission_infos[name], row["problems"])

            row.update(get_ip_fields(row["problems"]))
            contest_ips.update(row["_ips"])
            contest_n_ips.add(row["_n_ips"])

            for ip in row["_ips"]:
                if ip not in whois:
                    lookup = IPWhois(ip).lookup_whois()
                    nets = lookup.get("nets")
                    if not nets:
                        continue
                    net = nets[0]
                    description = net.get("description")
                    if description:
                        description = re.sub(r"\n\s*", "; ", description)
                    whois[ip] = {
                        "name": net.get("name"),
                        "range": net.get("range"),
                        "description": description,
                        "country": net.get("country"),
                    }
                for field, value in whois[ip].items():
                    if value:
                        key = f"_whois_{field}"
                        row_values = row.setdefault(key, [])
                        row_values.append(value)
                        contest_whois[key].add(value)

        upsolving_counters = self._get_upsolving_submissions(self.contest, problems_info, names_result)

        if standings_by_submissions:
            removed_members = [member for member, row in result.items() if not row["problems"]]
            for member in removed_members:
                result.pop(member)

        standings = {
            "result": result,
            "url": self.standings_url,
            "problems": list(problems_info.values()),
            "hidden_fields": list(hidden_fields),
            "parsed_percentage": submissions_percentage,
            "submissions_info": self.contest.submissions_info,
        }

        if upsolving_counters:
            counters = standings.setdefault("counters", {})
            counters["upsolving"] = upsolving_counters

        if contest_ips:
            info_fields = standings.setdefault("info_fields", [])
            info_fields.extend(["_ips", "_n_ips", "_whois"])
            standings["_ips"] = sorted(contest_ips)
            standings["_n_ips"] = sorted(contest_n_ips)
            standings["_whois"] = whois
            for field, values in contest_whois.items():
                info_fields.append(field)
                standings[field] = sorted(values)

        now = timezone.now()
        if now < self.end_time < now + timedelta(hours=2) and submissions_percentage and submissions_percentage < 100:
            standings["timing_statistic_delta"] = timedelta(minutes=1)

        return standings
