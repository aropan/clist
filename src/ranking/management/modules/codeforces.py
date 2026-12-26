import html
import json
import os
import re
from collections import OrderedDict, defaultdict
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha512
from itertools import chain
from random import choice
from string import ascii_lowercase
from time import time
from typing import ClassVar
from urllib.parse import urlencode, urljoin, urlparse

import pytz
from django.db.models import Min

from clist.templatetags.extras import as_number, get_division_problems, get_problem_short, is_solved, scoreformat, slug
from pyclist.middleware import RedirectException
from ranking.management.modules import conf
from ranking.management.modules.common import LOG, REQ, UNCHANGED, BaseModule, parsed_table, utc_now
from ranking.management.modules.excepts import (
    ExceptionParseAccounts,
    ExceptionParseStandings,
    FailOnGetResponse,
    InitModuleException,
)
from ranking.utils import create_upsolving_statistic
from utils.aes import AESModeOfOperation
from utils.http_limits import ResponseSizeLimitError
from utils.mathutils import min_with_none
from utils.ratelimiter import RateLimiter
from utils.strings import strip_tags
from utils.timetools import parse_datetime

API_KEYS = conf.CODEFORCES_API_KEYS
DEFAULT_API_KEY = API_KEYS[API_KEYS["__default__"]]
SUBDOMAIN = ""
_API_QUERY_LIMITERS = {}


def api_query(
    method,
    params,
    api_key=DEFAULT_API_KEY,
    prev_time_queries=None,
    api_url_format="https://codeforces.com/api/%s",
):
    if prev_time_queries is None:
        prev_time_queries = _API_QUERY_LIMITERS
    url = api_url_format % method
    key, secret = api_key
    params = dict(params)
    params.setdefault("lang", "en")

    if method == "contest.standings" and (contest_id := params.get("contestId")) and re.match(r"^\d{1,5}$", contest_id):
        new_params = {"contestId": contest_id}
        params.pop("contestId")
        LOG.warning(f"Ignore params {params} for method contest.standings")
        params = new_params
    else:
        params.update({"time": int(time()), "apiKey": key})
        url_encode = "&".join((f"{k}={v}" for k, v in sorted(params.items())))
        api_sig_prefix = "".join(choice(ascii_lowercase) for x in range(6))
        api_sig = f"{api_sig_prefix}/{method}?{url_encode}#{secret}"
        # Codeforces requires SHA-512 for API request signatures; this is not password storage.
        params["apiSig"] = api_sig_prefix + sha512(api_sig.encode("utf8")).hexdigest()
    url += "?" + urlencode(params)

    limiter = prev_time_queries.setdefault((key, secret), RateLimiter(max_calls=1, period=2))

    md5_file_cache = url
    for k in ("apiSig", "time"):
        md5_file_cache = re.sub(f"{k}=[0-9a-z]+", "", md5_file_cache)

    paginated = method in {"contest.status", "user.status"} and "from" in params
    for attempt in reversed(range(5)):
        try:
            ret = REQ.get(
                url,
                md5_file_cache=md5_file_cache,
                caching=False if paginated else None,
                last_info=not paginated,
                return_json=True,
                send_limiter=limiter,
            )
        except FailOnGetResponse as e:
            if e.code == 503 and attempt:
                continue
            try:
                ret = json.loads(e.response)
            except json.decoder.JSONDecodeError:
                ret = {"status": str(e)}
            ret["code"] = e.code
        except json.decoder.JSONDecodeError as e:
            if attempt:
                continue
            ret = {"status": str(e)}
        break
    ret.setdefault("status", "EMPTY")
    return ret


def _status_pages(fetch, count, error, *, limit=None, after_id=None):
    """Read Codeforces submissions newest first, retrying oversized responses at the same offset."""
    start = 1
    last_id = None
    while limit is None or start <= limit:
        if limit is not None:
            count = min(count, limit - start + 1)
        try:
            page = fetch({"from": start, "count": count})
        except ResponseSizeLimitError as exc:
            if count <= 1:
                raise error(str(exc)) from exc
            count //= 2
            continue
        if len(page) > count:
            raise error("oversized page")
        if after_id is not None:
            # Stop at the saved cursor before deduplication looks ahead to the next page.
            page = [s for s in page if s["id"] > after_id]
        if len(page) < count:
            yield page
            return
        # Only full pages must advance. A short final page can repeat the previous tail.
        oldest_id = min(s["id"] for s in page)
        if last_id is not None and oldest_id >= last_id:
            raise error("repeated page")
        last_id = oldest_id
        yield page
        start += count


def _get(url, *args, lang="en", return_url=False, **kwargs):
    if SUBDOMAIN and SUBDOMAIN not in url:
        url = url.replace("://codeforces.", f"://{SUBDOMAIN}codeforces.", 1)
    url = urljoin(url, f"?lang={lang}")
    page, last_url = REQ.get(url, *args, return_url=True, **kwargs)
    if 'document.cookie="RCPC="+toHex(slowAES.decrypt(c,2,a,b))+";' in page:
        matches = re.findall(r'(?P<var>[a-z]+)=toNumbers\("(?P<value>[^"]*)"\)', page)
        variables = {}
        for variable, value in matches:
            variables[variable] = [int(value[i : i + 2], 16) for i in range(0, len(value), 2)]

        size = len(variables["a"])
        ret = AESModeOfOperation().decrypt(variables["c"], None, 2, variables["a"], size, variables["b"])
        rcpc = "".join(("0" if x < 16 else "") + hex(x)[2:] for x in map(ord, ret))
        REQ.add_cookie("RCPC", rcpc)

        result = re.search(r'document.location.href="(?P<url>[^"]*)"', page)
        url = result.group("url")
        page, last_url = REQ.get(url, *args, return_url=True, **kwargs)
        REQ.save_cookie()
    return (page, last_url) if return_url else page


class Statistic(BaseModule):
    ARCHIVE_LIMIT = 100_000
    SUBMISSIONS_PAGE_SIZE = 75_000
    SUBMISSION_METRICS: ClassVar = {
        "testset": "testset",
        "passedTestCount": "passed_test_count",
        "timeConsumedMillis": "max_time_usage",
        "memoryConsumedBytes": "max_memory_usage",
    }
    OFFICIAL_PARTICIPANT_TYPES: ClassVar = {"CONTESTANT"}
    PARTICIPANT_TYPES = OFFICIAL_PARTICIPANT_TYPES | {"OUT_OF_COMPETITION"}
    SUBMISSION_URL_FORMAT_ = "{url}/submission/{sid}"
    PROBLEM_STATUS_URL_FORMAT_ = "/problemset/status/{cid}/problem/{short}"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.is_spectator_ranklist = self.standings_url and "spectator/ranklist" in self.standings_url
        self.is_blitz_cup = "blitz-cup" in self.key or self.contest.elimination_tournament_info
        if self.is_spectator_ranklist or self.is_blitz_cup:
            return

        cid = self.key
        if ":" in cid:
            cid, api = cid.split(":", 1)
            self.api_key = api.split(":") if ":" in api else API_KEYS[api]
        else:
            self.api_key = DEFAULT_API_KEY
        if not re.match(r"^[0-9]+$", cid):
            raise InitModuleException(f"Contest id {cid} should be number")
        self.cid = cid

    def get_standings_from_html(self, url=None, with_exception=True):
        url = urljoin(self.url, url or self.standings_url)
        page = _get(url)
        regex = """<table[^>]*standings[^>]*>.*?</table>"""
        match = re.search(regex, page, re.DOTALL)
        if not match:
            if with_exception:
                raise ExceptionParseStandings("Not found table")
            return None
        html_table = match.group(0)
        mapping = {
            "#": "place",
            "Who": "name",
            "=": "solving",
            "Penalty": "penalty",
        }
        table = parsed_table.ParsedTable(html_table, header_mapping=mapping)

        season = self.get_season()

        problems_info = OrderedDict()
        result = {}
        for r in table:
            row = {}
            problems = row.setdefault("problems", {})
            for k, v in r.items():
                ks = k.split()
                if len(ks[0]) == 1:
                    short = ks[0]
                    problems_info.setdefault(short, {"short": short})
                    if len(ks) == 2 and (full_score := as_number(ks[1], force=True)):
                        problems_info[short]["full_score"] = full_score
                    if v.value:
                        p = problems.setdefault(short, {})
                        v = v.value
                        if " " in v:
                            v, p["time"] = v.split()
                        p["result"] = v
                elif k == "name":
                    f = v.column.node.xpath('.//img[@class="standings-flag"]/@title')
                    if f:
                        row["country"] = f[0]
                    a = v.column.node.xpath(".//a")
                    if not a:
                        row[k] = v.value
                        row["member"] = row["name"] + " " + season
                    else:
                        for el in a:
                            href = el.attrib.get("href")
                            if not href:
                                continue
                            key, val = href.strip("/").split("/")
                            if key == "team":
                                row["name"] = el.text
                                row["team_id"] = val
                                row["_account_url"] = urljoin(url, href)
                            elif key == "profile":
                                row.setdefault("members", []).append(val)
                elif v.value:
                    if k == "penalty":
                        row[k] = int(v.value)
                    elif v.value:
                        row[k] = v.value

            if "solving" not in row:
                continue

            if "members" in row:
                if "team_id" in row:
                    row["_members"] = [{"account": m} for m in row["members"]]
                for member in row.pop("members"):
                    result[member] = deepcopy(row)
                    result[member]["member"] = member
            else:
                result[row["member"]] = row

        standings = {
            "result": result,
            "url": url,
            "problems": list(problems_info.values()),
        }

        match = re.search(r'<span class="contest-status">([^<]*)</span>', page)
        if match:
            standings["status"] = slug(match.group(1))

        return standings

    @staticmethod
    def process_submission(submission, result, upsolve, contest):
        contest_url = contest.url.replace("contests", "contest")

        info = {
            "submission_id": submission["id"],
            "url": Statistic.SUBMISSION_URL_FORMAT_.format(url=contest_url, sid=submission["id"]),
            "external_solution": True,
        }

        if "verdict" in submission:
            v = submission["verdict"].upper()
            info["verdict"] = "".join(s[0].upper() for s in v.split("_")) if len(v) > 3 else v.upper()

        if "programmingLanguage" in submission:
            info["language"] = submission["programmingLanguage"]

        if "creationTimeSeconds" in submission:
            info["submission_time"] = submission["creationTimeSeconds"]

        metrics = {field: submission[key] for key, field in Statistic.SUBMISSION_METRICS.items() if key in submission}
        info.update(metrics)
        is_accepted = info.get("verdict") == "OK"
        if not is_accepted and "passedTestCount" in submission:
            info["test"] = submission["passedTestCount"] + 1

        updated = False
        party = submission["author"]
        for member in party["members"]:
            if "handle" not in member:
                continue
            handle = member["handle"]
            if handle not in result:
                continue
            r = result[handle]
            problems = r.setdefault("problems", {})
            k = submission["problem"]["index"]
            p = problems.setdefault(k, {})

            if upsolve:
                p = p.setdefault("upsolving", {})

            update_result = "result" not in p or is_solved(p["result"]) < is_accepted
            if (
                update_result
                or "submission_id" not in p
                or (p["submission_id"] > info["submission_id"] and is_accepted)
            ):
                if p.get("submission_id") != info["submission_id"]:
                    for field in ("test", *Statistic.SUBMISSION_METRICS.values()):
                        p.pop(field, None)
                if update_result:
                    p["binary"] = is_accepted
                    p["result"] = int(is_accepted)
                p.update(info)
                updated = True
            elif p["submission_id"] == info["submission_id"] and any(p.get(k) != v for k, v in metrics.items()):
                p.update(metrics)
                updated = True
            if not upsolve and "binary" in p and p.get("submission_id") == submission["id"]:
                seconds = submission.get("relativeTimeSeconds")
                if seconds is not None:
                    p["time_in_seconds"] = seconds
                    p["time"] = Statistic.to_time(seconds // 60, num=2)
            r = as_number(p.get("result"), force=True)
            p["partial"] = "binary" not in p and not is_accepted and p.get("partial", True) and r and r > 0

        if updated:
            info["updated"] = True
        info["binary"] = is_accepted
        info["result"] = int(is_accepted)
        info["is_accepted"] = is_accepted
        return info

    def get_blitz_cup_standings(self):
        if "_bracket_data_url" in self.info:
            return self.get_blitz_cup_standings_from_json()
        return self.get_blitz_cup_standings_from_html()

    def get_blitz_cup_standings_from_json(self):
        now_timestamp = utc_now().timestamp()
        data = REQ.get(self.info["_bracket_data_url"], return_json=True)
        result = {}
        last_round = {}
        problems_infos = {}
        delay = None
        for match in data["matches"]:
            round_data = {}
            for field in "index", "status", "start_time":
                round_data[field] = match.pop(field)
            if round_data["status"] == "in_progress":
                delay = min_with_none(delay, 60)
            if round_data["start_time"] and (delta := round_data["start_time"] - now_timestamp) > 0:
                delay = min_with_none(delay, delta)
            problem_name = match.pop("group_name")
            problem_short = problem_name
            round_data["problem"] = problem_name
            problems_infos[problem_name] = {"name": problem_name}
            advancing_members = round_data.setdefault("advancing_members", [])
            if match.get("winner"):
                advancing_members.append(match["winner"])

            single_matches = match.get("single_matches") or []
            from_rounds = round_data.setdefault("from_rounds", [])
            for handle in match["participants"]:
                if isinstance(handle, dict) and "from_match" in handle:
                    from_rounds.append(handle["from_match"])
                if not isinstance(handle, str):
                    continue
                if handle in last_round:
                    from_rounds.append(last_round[handle]["index"])
                last_round[handle] = round_data
                row = result.setdefault(handle, {"member": handle})
                row["solving"] = row.get("solving", 0) + 1
                problems = row.setdefault("problems", {})
                problem = problems.setdefault(problem_short, {})
                for single_match in single_matches:
                    single_match = deepcopy(single_match)
                    participant_idx = single_match["participants"].index(handle)
                    for field in "participants", "score", "results":
                        arr = single_match[field]
                        if arr:
                            val = arr.pop(participant_idx)
                            arr.insert(0, val)
                    problem["result"] = " : ".join(map(scoreformat, single_match["score"]))
                    if handle in advancing_members:
                        problem["result_verdict"] = "accepted"
                    elif single_match["status"] != "finished":
                        problem["result_verdict"] = "hidden"
                    else:
                        problem["result_verdict"] = "rejected"
                    if spectator_ranklist := single_match.get("spectator_ranklist"):
                        problem["standings_url"] = self.resource.href() + "spectator/ranklist/" + spectator_ranklist
                    if round_data["start_time"] and round_data["start_time"] > now_timestamp:
                        problem["start_time"] = round_data["start_time"]
        for handle, row in result.items():
            if handle in last_round[handle]["advancing_members"]:
                row["solving"] += 1

        last_rank, last_score = None, None
        for idx, row in enumerate(sorted(result.values(), key=lambda r: r["solving"], reverse=True), start=1):
            score = row["solving"]
            if score != last_score:
                last_rank = idx
                last_score = score
            row["place"] = last_rank

        standings = {
            "result": result,
            "problems": list(problems_infos.values()),
            "elimination_tournament_info": {},
        }
        if delay is not None:
            standings["timing_statistic_delta"] = timedelta(seconds=delay)
            standings["force_timing_statistic_delta"] = True
        return standings

    def get_blitz_cup_standings_from_html(self):
        page = _get(self.standings_url, lang="ru")
        content = re.search(r'<div[^>]*class="content"[^>]*>.*?</div>', page, re.DOTALL).group(0)
        matches = re.finditer(r"<(?P<tag>li|h3)>(?P<content>.*?)</(?:li|h3)>", content)
        result = {}
        problem_infos = {}
        member_rounds = defaultdict(list)
        elimination_rounds = []
        delay = None
        now = utc_now()
        for match in matches:
            tag = match.group("tag")
            if tag == "h3":
                contest_day = strip_tags(match.group("content"))
                continue
            match = match.group("content")
            members = re.findall(r'<a[^>]*href="[^"]*profile/([^"]*)"[^>]*>', match)

            winners_of = re.search(r"winners?\s*of\s*(\d+)\s*and\s*(\d+)", match, re.IGNORECASE)
            if winners_of and len(members) < 2:
                members = []
                for winner_of in [winners_of.group(1), winners_of.group(2)]:
                    winner_of = int(winner_of) - 1
                    members.extend(elimination_rounds[winner_of]["advancing_members"])

            if not members:
                continue

            if re.search(r"\brematch\b", match, re.IGNORECASE):
                elimination_round = elimination_rounds.pop()
                for member in elimination_round["advancing_members"]:
                    member_rounds[member].pop()
                for member in elimination_round["members"]:
                    result[member]["problems"].pop(str(elimination_round["problem"]), None)

            if scoreboard := re.search(r'<a[^>]*href="(?P<url>[^"]*/spectator/ranklist/[^"]*)"[^>]*>', match):
                scoreboard_url = scoreboard.group("url")
                match_result = self.get_standings_from_html(scoreboard_url, with_exception=False)
                scoreboard_url = urljoin(self.url, scoreboard_url)
                scoreboard_status = (match_result or {}).get("status") or ""
            else:
                match_result = None
                scoreboard_url = None

            if contest_time_match := re.search(r'<a[^>]*class="contest-time"[^>]*href="(?P<url>[^"]*)"[^>]*>', match):
                contest_time = parse_datetime(contest_time_match.group("url")).timestamp()
            elif contest_time and (contest_time_match := re.search(r"[^;()]*UTC\s*[+-][^;()]*", match)):
                contest_time = f"{self.start_time.year!s} {contest_day} {contest_time_match.group()}"
                contest_time = parse_datetime(contest_time).timestamp()
            else:
                contest_time = None
            if (
                contest_time
                and contest_time > now.timestamp()
                and (delay is None or contest_time - now.timestamp() < delay)
            ):
                delay = contest_time - now.timestamp()

            advancing_members = members.copy()
            for member in members:
                row = result.setdefault(member, {"member": member})
                problems = row.setdefault("problems", {})

                short = str(len(problems) + 1)
                if short not in problem_infos:
                    problem_infos[short] = {"short": short}

                problem = problems.setdefault(short, {"blitz_round": match_result})
                if contest_time:
                    problem["start_time"] = int(contest_time)
                if scoreboard_url:
                    problem["standings_url"] = scoreboard_url
                if match_result:
                    round_result = match_result["result"][member]
                    score = str(round_result["solving"])
                    for opponent in members:
                        if opponent == member:
                            continue
                        opponent_result = match_result["result"][opponent]
                        score = f"{score} : {opponent_result['solving']}"
                    if "running" in scoreboard_status:
                        problem["result"] = f"?{score}"
                        delay = timedelta(minutes=5).total_seconds()
                    else:
                        problem["status"] = score
                        problem["binary"] = as_number(round_result["place"]) == 1
                        problem["result"] = int(problem["binary"])
                        if not problem["binary"]:
                            advancing_members.remove(member)
                else:
                    problem["result_verdict"] = "hidden"

            round_idx = len(elimination_rounds)
            previous_rounds = []
            for member in members:
                if member not in member_rounds:
                    continue
                if (member_round := member_rounds[member][-1]) not in previous_rounds:
                    previous_rounds.append(member_round)
            elimination_round = {
                "round": int(short),
                "problem": short,
                "members": members,
                "match": match_result,
                "previous": previous_rounds,
                "start_time": contest_time,
                "scoreboard_url": scoreboard_url,
                "advancing_members": advancing_members,
            }
            elimination_rounds.append(elimination_round)
            for member in advancing_members:
                member_rounds[member].append(round_idx)

        def bracket_dfs(elimination_round, indices):
            for previous in elimination_round.pop("previous"):
                bracket_dfs(elimination_rounds[previous], indices)
            indices[elimination_round["round"]] += 1
            elimination_round["index"] = indices[elimination_round["round"]]
            elimination_round["n_rows"] = 2 ** (elimination_round["round"] - 1)

        bracket_dfs(elimination_rounds[-1], defaultdict(int))
        elimination_rounds.sort(key=lambda r: (r["round"], r["index"]))

        for row in result.values():
            row["solving"] = sum(1 for p in row["problems"].values() if p.get("binary"))
            row["order"] = (row["solving"], len(row["problems"]))

        last_score, last_rank = None, None
        for rank, row in enumerate(sorted(result.values(), key=lambda x: x["order"], reverse=True), start=1):
            score = row.pop("order")
            if last_score != score:
                last_score = score
                last_rank = rank
            row["place"] = last_rank

        problems = list(problem_infos.values())
        round_names = ["Final", "Semifinal", "Quarterfinal"]
        for index, problem in enumerate(reversed(problems), start=0):
            problem["name"] = round_names[index] if index < len(round_names) else f"R{2 ** (index + 1)}"
            problem["ignore"] = True

        standings = {
            "result": result,
            "problems": problems,
            "elimination_tournament_info": {
                "rounds": elimination_rounds,
            },
        }
        if delay is not None:
            standings["timing_statistic_delta"] = timedelta(seconds=delay)
            standings["force_timing_statistic_delta"] = True

        return standings

    def _get_submissions(self, users, limit):
        def error(message):
            return ExceptionParseStandings(f"contest.status: {message}", preserve_reparse=True)

        def fetch(params):
            data = api_query("contest.status", params={"contestId": self.cid, **params}, api_key=self.api_key)
            if data["status"] != "OK":
                raise error(data.get("comment", data["status"]))
            if not isinstance(data.get("result"), list):
                raise error("invalid submissions")
            return data["result"]

        if users:
            # Teammates can return the same submission with an updated verdict.
            submissions = (s for user in users for s in fetch({"handle": user}))
            return self._ordered_submissions([submissions]), True

        pages = _status_pages(fetch, limit or self.SUBMISSIONS_PAGE_SIZE, error, limit=limit)
        if limit:
            # Archived standings need to know whether the history is complete before restoring saved results.
            pages = list(pages)
            return self._ordered_submissions(pages), sum(map(len, pages)) < limit
        return self._ordered_submissions(pages), True

    @staticmethod
    def _ordered_submissions(pages):
        # Delay each page until the next one has supplied any newer verdicts for overlapping IDs.
        pending = {}
        for page in chain(pages, [[]]):
            current = {s["id"]: s for s in page}
            for sid in sorted(pending.keys() - current.keys(), reverse=True):
                yield pending[sid]
            pending = current

    def get_standings(self, users=None, statistics=None, **kwargs):
        now = utc_now()

        def parse_points_info(points_info):
            if not points_info:
                return None
            return float(points_info.split("/")[0])

        if self.is_spectator_ranklist:
            return self.get_standings_from_html()

        if self.is_blitz_cup:
            return self.get_blitz_cup_standings()

        contest_url = self.url.replace("contests", "contest")
        standings_url = contest_url.rstrip("/") + "/standings"

        selected_handles = set(users or ())
        participant_types = self.PARTICIPANT_TYPES.copy()
        is_gym = "/gym/" in self.url
        if is_gym:
            participant_types.add("VIRTUAL")

        limit = self.ARCHIVE_LIMIT if self.end_time + timedelta(days=100) < now else None

        result = {}

        domain_users = {}
        if "_domain_users" in self.info:
            for user in self.info["_domain_users"]:
                user = deepcopy(user)
                domain_users[user.pop("login")] = user

        problems_info = OrderedDict()
        all_special = True
        for unofficial in [True]:
            params = {
                "contestId": self.cid,
                "showUnofficial": str(unofficial).lower(),
            }
            if users:
                params["handles"] = ";".join(users)
            if limit:
                params["count"] = limit

            data = api_query(method="contest.standings", params=params, api_key=self.api_key)

            if data["status"] != "OK":
                if data.get("code") == 400:
                    return {"action": "delete"}
                raise ExceptionParseStandings(data["status"])

            phase = data["result"]["contest"].get("phase", "FINISHED").upper()
            contest_type = data["result"]["contest"]["type"].upper()
            duration_seconds = data["result"]["contest"].get("durationSeconds")

            result_problems = data["result"]["problems"]
            for p in result_problems:
                d = {"short": p["index"], "name": p["name"]}
                if "points" in p:
                    d["full_score"] = p["points"]
                tags = p.get("tags")
                if tags:
                    d["tags"] = tags
                all_special = all_special and any("special" in tag for tag in (tags or []))
                d["url"] = urljoin(standings_url.rstrip("/"), f"problem/{d['short']}")

                if not is_gym and not users:
                    status_url = self.PROBLEM_STATUS_URL_FORMAT_.format(cid=self.cid, short=d["short"])
                    status_url = urljoin(self.url, status_url)
                    try:
                        page = _get(status_url)
                        match = re.search(
                            r"<div[^>]*>\s*(?:Problem|Задача)\s*(?P<code>[0-9A-Z]+)\s*-(?P<name>[^\<]+)<", page
                        )
                    except FailOnGetResponse as e:
                        if e.code == 403:
                            match = None
                        else:
                            raise
                    if match:
                        d["code"] = match.group("code")
                        if self.cid not in d["code"]:
                            d["_no_problem_url"] = True
                        d["name"] = html.unescape(match.group("name")).strip()
                    elif len(self.contest.key) < 6:
                        d["code"] = f"{self.contest.key}{d['short']}"
                        same_problems = self.resource.problem_set.filter(
                            name=d["name"], start_time=self.contest.start_time
                        )
                        min_code = same_problems.aggregate(Min("key"))["key__min"]
                        if min_code:
                            d["code"] = min(min_code, d["code"])

                problems_info[d["short"]] = d

            # translation_params = {**params, 'lang': 'ru', 'count': 1}
            # translation_data = api_query(method='contest.standings', params=translation_params, api_key=self.api_key)
            # for p in translation_data['result']['problems']:
            #     short = p['index']
            #     if (not (problem_info := problems_info.get(short))
            #             or problem_info['name'] == p['name'] or not p['name']):
            #         continue
            #     translation = problem_info.setdefault('translation', {})
            #     translation = translation.setdefault('ru', {})
            #     translation['name'] = p['name']

            grouped = any(
                "teamId" in row["party"] and row["party"]["participantType"] in participant_types
                for row in data["result"]["rows"]
            )

            place = None
            last = None
            first_score = None
            last_score = None
            idx = 0
            teams_to_skip = set()
            for row in data["result"]["rows"]:
                party = row["party"]

                is_ghost = row.get("ghost") or (is_gym and not party["members"])
                if is_ghost:
                    name = party["teamName"]
                    party["members"] = [
                        {
                            "handle": f"{name} {self.get_season()}",
                            "name": name,
                        }
                    ]

                for member in party["members"]:
                    if "handle" not in member:
                        continue

                    upsolve = party["participantType"] not in participant_types
                    handle = member["handle"]
                    if selected_handles and handle not in selected_handles:
                        continue
                    r = result.setdefault(handle, OrderedDict())
                    r["member"] = handle

                    if is_gym:
                        r["ghost"] = is_ghost
                    if "room" in party:
                        r["room"] = as_number(party["room"])

                    r.setdefault("participant_type", []).append(party["participantType"])
                    r["_no_update_n_contests"] = not bool(participant_types & set(r["participant_type"]))
                    r["_skip_medal"] = not bool(Statistic.OFFICIAL_PARTICIPANT_TYPES & set(r["participant_type"]))

                    if is_ghost and member["name"]:
                        r["name"] = member["name"]
                        r["_no_update_name"] = True
                    elif grouped and ((not upsolve and not is_gym) or "name" not in r):
                        r["name"] = ", ".join(m["handle"] for m in party["members"])
                        if "teamId" in party:
                            r["team_id"] = party["teamId"]
                            r["name"] = f"{party['teamName']}"
                            r["_members"] = [{"account": m["handle"]} for m in party["members"]]
                            r["_account_url"] = urljoin(self.url, "/team/" + str(r["team_id"]))
                        r["_no_update_name"] = True
                    if domain_users and "=" in handle:
                        _, login = handle.split("=", 1)
                        r.update(domain_users.get(login, {}))

                    hack = row["successfulHackCount"]
                    unhack = row["unsuccessfulHackCount"]

                    problems = {}
                    if limit and statistics and handle in statistics:
                        problems = deepcopy(statistics[handle].get("problems", {}))
                    problems = r.setdefault("problems", problems)
                    for i, s in enumerate(row["problemResults"]):
                        k = result_problems[i]["index"]
                        points = float(s["points"])
                        if contest_type == "IOI" and "pointsInfo" in s:
                            new_points = parse_points_info(s["pointsInfo"])
                            if new_points is not None:
                                points = new_points

                        n = s.get("rejectedAttemptCount")
                        if n is not None and contest_type == "ICPC" and points + n > 0:
                            points = f"+{'' if n == 0 else n}" if points > 0 else f"-{n}"

                        u = upsolve
                        if s["type"] == "PRELIMINARY" and phase == "SYSTEM_TEST":
                            p = {"result": f"?{n + 1}"}
                        elif points or n:
                            if not points:
                                points = f"-{n}"
                                n = None
                            p = {"result": points}
                            if contest_type == "IOI":
                                full_score = problems_info[k].get("full_score")
                                if full_score:
                                    p["partial"] = points < full_score
                            elif contest_type == "CF" and n:
                                p["penalty_score"] = n
                        else:
                            continue

                        if "bestSubmissionTimeSeconds" in s and duration_seconds:
                            time = s["bestSubmissionTimeSeconds"]
                            if time > duration_seconds:
                                u = True
                            else:
                                p["time_in_seconds"] = time
                                p["time"] = self.to_time(time // 60, num=2)
                        a = problems.setdefault(k, {})
                        if u:
                            a["upsolving"] = p
                        else:
                            a.pop("binary", None)
                            a.update(p)

                    if row["rank"] and not upsolve:
                        score = row["points"]
                        if contest_type == "IOI" and "pointsInfo" in row:
                            new_points = parse_points_info(row["pointsInfo"])
                            if new_points is not None:
                                score = new_points

                        if is_gym:
                            r["place"] = row["rank"]
                        elif unofficial:
                            if users:
                                r["place"] = UNCHANGED
                            elif "team_id" not in r and not (participant_types & set(r["participant_type"])):
                                r["place"] = None
                            else:
                                if "team_id" in r:
                                    if r["team_id"] not in teams_to_skip:
                                        teams_to_skip.add(r["team_id"])
                                        idx += 1
                                else:
                                    idx += 1
                                value = (score, row.get("penalty"))
                                if last != value:
                                    last = value
                                    place = idx
                                r["place"] = place

                        if first_score is None:
                            first_score = score
                        if score:
                            last_score = score

                        r["solving"] = score
                        if contest_type == "ICPC":
                            r["penalty"] = row["penalty"]

                    if hack or unhack:
                        r["hack"] = {
                            "title": "hacks",
                            "successful": hack,
                            "unsuccessful": unhack,
                        }

        submissions, complete_submissions = self._get_submissions(users, limit)

        def rating_result(handle):
            if handle not in result:
                problems = {}
                if not complete_submissions and statistics and handle in statistics:
                    problems = deepcopy(statistics[handle].get("problems", {}))
                result[handle] = {"member": handle, "problems": problems}
            return result[handle]

        have_rating_changes = False
        missing_handles = selected_handles.difference(result, statistics or {})
        if (not selected_handles or missing_handles) and self.contest.end_time < now and not is_gym:
            data = api_query(method="contest.ratingChanges", params={"contestId": self.cid}, api_key=self.api_key)
            if data["status"] not in ["OK", "FAILED"]:
                LOG.warning(f"Missing rating changes = {data}")
            if data["status"] == "OK":
                have_rating_changes = True
                for row in data["result"]:
                    if str(row["contestId"]) != self.cid:
                        continue
                    handle = row["handle"]
                    if selected_handles and handle not in missing_handles:
                        continue
                    r = rating_result(handle)
                    r["old_rating"] = row["oldRating"]
                    r["new_rating"] = row["newRating"]
                    r["rating_rank"] = row["rank"]
                    r["rating_update_time"] = row["ratingUpdateTimeSeconds"]
        if statistics and (selected_handles or not have_rating_changes):
            for handle, row in statistics.items():
                if selected_handles and handle not in selected_handles:
                    continue
                if handle not in result and ("rating_rank" not in row or row.get("_old_key") == handle):
                    continue
                r = rating_result(handle)
                for field in ("old_rating", "new_rating", "rating_rank", "rating_update_time"):
                    if field in row:
                        r[field] = row[field]

        has_accepted = False
        attempts = defaultdict(int)
        for submission in submissions:
            party = submission["author"]
            upsolve = party["participantType"] not in participant_types
            if (
                "relativeTimeSeconds" in submission
                and duration_seconds
                and duration_seconds < submission["relativeTimeSeconds"]
            ):
                upsolve = True

            info = Statistic.process_submission(submission, result, upsolve, contest=self)

            if complete_submissions and not upsolve:
                short = submission["problem"]["index"]
                failed_first_pretest = (
                    submission.get("testset") == "PRETESTS" and submission.get("passedTestCount") == 0
                )
                count_attempt = not failed_first_pretest and submission.get("verdict") not in (
                    None,
                    "TESTING",
                    "COMPILATION_ERROR",
                    "SKIPPED",
                    "FAILED",
                )
                for member in party["members"]:
                    handle = member.get("handle")
                    if handle not in result:
                        continue
                    key = (handle, short)
                    # Newest first: count only unsuccessful attempts before the first acceptance.
                    if info["is_accepted"]:
                        attempts[key] = 0
                    else:
                        attempts[key] += int(count_attempt)

            has_accepted |= info["is_accepted"]
            if contest_type == "IOI" and info["is_accepted"] and "points" in submission:
                k = submission["problem"]["index"]
                problems_info[k].setdefault("full_score", submission["points"])

        result = {
            k: v
            for k, v in result.items()
            if v.get("hack") or v.get("problems") or "new_rating" in v or not v.get("_no_update_n_contests")
        }

        def to_score(x):
            return (
                (1 if x.startswith("+") or (not x.startswith("-") and not x.startswith("?") and float(x) > 0) else 0)
                if isinstance(x, str)
                else x
            )

        def to_solve(x):
            return not x.get("partial", False) and to_score(x.get("result", 0)) > 0

        for handle, r in result.items():
            upsolving_score = 0
            upsolving = 0
            solving = 0
            for short, a in r["problems"].items():
                count = attempts.get((handle, short), a.get("attempts"))
                if count:
                    a["attempts"] = count
                else:
                    a.pop("attempts", None)
                if "upsolving" in a and to_solve(a["upsolving"]) > to_solve(a):
                    upsolving_score += to_score(a["upsolving"]["result"])
                    upsolving += to_solve(a["upsolving"])
                else:
                    solving += to_solve(a)
            r.setdefault("solving", solving if "rating_rank" in r and contest_type == "ICPC" else 0)
            if abs(solving - r["solving"]) > 1e-9 or abs(upsolving - upsolving_score) > 1e-9:
                r["solved"] = {
                    "solving": solving,
                    "upsolving": upsolving,
                }

        standings = {
            "result": result,
            "url": standings_url,
            "problems": list(problems_info.values()),
            "hidden_fields": ["rating_rank", "rating_update_time"],
            "options": {
                "fixed_fields": [("hack", "Hacks")],
            },
        }
        if contest_type == "ICPC":
            standings["standings_kind"] = "icpc"
        if any("rating_update_time" in r for r in result.values()):
            standings["fields_types"] = {"rating_update_time": ["timestamp"]}

        if (
            contest_type == "IOI"
            and phase == "FINISHED"
            and not has_accepted
            and all("full_score" not in problem for problem in problems_info.values())
            and first_score is not None
        ):
            standings["default_problem_full_score"] = "max" if first_score > last_score else "min"

        if re.search(r"^educational codeforces round", self.name, re.IGNORECASE) or re.search(
            r"\<div\.\s*3\>", self.name, re.IGNORECASE
        ):
            standings["options"].setdefault("timeline", {}).update({
                "attempt_penalty": 10 * 60,
                "challenge_score": False,
            })

        if phase != "FINISHED" and self.end_time + timedelta(hours=1) > now:
            standings["timing_statistic_delta"] = timedelta(minutes=5)
        elif abs(self.end_time - now) < timedelta(minutes=15):
            standings["timing_statistic_delta"] = timedelta(minutes=10)
        elif phase == "SYSTEM_TEST" and self.end_time + timedelta(hours=48) > now:
            standings["timing_statistic_delta"] = timedelta(minutes=15)

        if grouped:
            standings["grouped_team"] = grouped

        if problems_info and all_special:
            standings["kind"] = "special"

        return standings

    @staticmethod
    def get_users_infos(users, resource=None, accounts=None, pbar=None):
        assert resource is None or "gym" not in resource.host

        len_limit = 2000
        total_len = 0
        for i in range(len(users)):
            total_len += len(users[i])
            if total_len > len_limit:
                yield from Statistic.get_users_infos(users[:i], pbar=pbar)
                yield from Statistic.get_users_infos(users[i:], pbar=pbar)
                return

        orig_users = list(users)

        removed = []
        for index, user in reversed(list(enumerate(users))):
            if "=" in user:
                removed.append((index, user))
                users.pop(index)
        removed.reverse()

        last_index = 0
        for _ in range(len(users) * 2):
            handles = ";".join(users)
            data = api_query(method="user.info", params={"handles": handles})
            if data["status"] == "OK":
                infos = data["result"]
                for index in range(len(users)):
                    users[index] = infos[index]["handle"]
                break
            if data["status"] == "FAILED" and (
                match := re.search(r"handles: User with handle (?P<handle>.*) not found", data["comment"])
            ):
                handle = match.group("handle")
                if handle not in users:
                    raise ExceptionParseAccounts(f"Not found handle = {handle}")
                location = REQ.geturl(f"https://{SUBDOMAIN}codeforces.com/profile/{handle}")
                index = users.index(handle)
                if location and urlparse(location).path.rstrip("/"):
                    target = location.rstrip("/").split("/")[-1]
                    users[index] = target
                else:
                    removed.append((index, users[index]))
                    users.pop(index)
                if pbar is not None:
                    pbar.update(index - last_index)
                    last_index = index
            else:
                raise NameError(f"data = {data}")
        else:
            if users:
                raise ValueError("Many failed query")
            infos = []

        if pbar is not None:
            pbar.update(len(users) - last_index)

        for index, user in removed:
            infos.insert(index, None)
            users.insert(index, user)

        assert len(infos) == len(users)

        parse_russian_name = "CODEFORCES_PARSE_RUSSIAN_NAME" in os.environ
        for data, user, orig in zip(infos, users, orig_users):
            if data is None:
                yield {"delete": True}
                continue
            if data:
                if data["handle"].lower() != user.lower():
                    raise ValueError(f"Do not match handle name for user = {user} and data = {data}")
                for field, default_photo in (("avatar", "/no-avatar.jpg"), ("titlePhoto", "/no-title.jpg")):
                    photo = data.get(field)
                    if not photo or photo.endswith(default_photo):
                        data.pop(field, None)
                    else:
                        # Keep the userpic host in the path; the resource selects the base URL.
                        data[field] = re.sub(
                            r"^(?:https?:)?/*(?:codeforces\.com/)?(?=userpic\.codeforces\.)", "", photo
                        )
                data["name"] = " ".join([data[f] for f in ["firstName", "lastName"] if data.get(f)])
            info = {"info": data}
            if data:
                info["canonical_key"] = data["handle"]

            if parse_russian_name:
                page = _get(f"https://{SUBDOMAIN}codeforces.com/profile/{user}", lang="ru")
                match = re.search(
                    r"""<div style="margin-top: 0.5em;">\s*"""
                    r"""<div style="font-size: 0.8em; color: #777;">(?P<name>[^<,]*)""",
                    page,
                )
                if match:
                    data["name_ru"] = match.group("name").strip()
            else:
                info["special_info_fields"] = {"name_ru"}

            if data and data["handle"] != orig:
                info["rename"] = data["handle"]
            yield info

    @staticmethod
    def get_source_code(contest, problem):
        if "url" not in problem:
            raise ExceptionParseStandings("Not found url")
        raise RedirectException()
        # page, last_url = _get(problem['url'], return_url=True)
        # if last_url != problem['url']:
        #     raise ExceptionParseStandings('Not allowed to view source code')
        # result = re.search('<pre[^>]*id="program-source-text"[^>]*class="(?P<class>[^"]*)"[^>]*>(?P<source>[^<]*)</pre>', page)  # ruff: ignore[line-too-long]
        # if not result:
        #     raise ExceptionParseStandings('Not found source code')
        # solution = html.unescape(result.group('source'))
        # ret = {'solution': solution}
        # for c in result.group('class').split():
        #     if c.startswith('lang-'):
        #         ret['lang_class'] = c
        # return ret

    @staticmethod
    def update_submissions(account, resource, with_submissions, pagination_size, **kwargs):
        initial_info = {"count": 0, "last_id": -1, **account.info.get("submissions_", {})}
        last_id = initial_info["last_id"]

        count = 10000 if last_id == -1 else 1000
        if pagination_size is not None and pagination_size > 0:
            count = min(count, pagination_size)

        def fetch(params):
            data = api_query(method="user.status", params={"handle": account.key, **params})
            if not isinstance(data.get("result"), list):
                raise ExceptionParseAccounts(data)
            return data["result"]

        info = initial_info.copy()
        stats_caches = {}
        ret = defaultdict(int)
        pages = _status_pages(fetch, count, ExceptionParseAccounts, after_id=last_id)
        for submission in Statistic._ordered_submissions(pages):
            if submission.get("verdict", "").upper() == "TESTING":
                # The next pass will revisit all newer submissions, so defer their notifications too.
                info = initial_info.copy()
                ret.pop("submissions", None)
                continue

            info["count"] += 1
            info["last_id"] = max(info["last_id"], submission["id"])

            party = submission["author"]
            participant_type = party["participantType"]
            upsolve = participant_type not in Statistic.PARTICIPANT_TYPES
            if not upsolve:
                continue

            contest_id = submission.get("contestId")
            if contest_id is None:
                continue

            if contest_id in stats_caches:
                contest, stat = stats_caches[contest_id]
                created = False
            else:
                contest = resource.contest_set.filter(key=contest_id).first()
                if contest is None:
                    continue
                stat, created = create_upsolving_statistic(resource=resource, contest=contest, account=account)
                stats_caches[contest_id] = contest, stat

            if "creationTimeSeconds" in submission:
                submission_time = datetime.fromtimestamp(submission["creationTimeSeconds"])
                submission_time = submission_time.replace(tzinfo=pytz.utc)
                if not account.last_submission or account.last_submission < submission_time:
                    account.last_submission = submission_time

            addition = stat.addition
            if created:
                participant_types = addition.setdefault("participant_type", [])
                if participant_type not in participant_types:
                    participant_types.append(participant_type)

            result = {account.key: deepcopy(addition)}
            submission_info = Statistic.process_submission(submission, result, upsolve=True, contest=contest)

            if with_submissions:
                problem_short = submission["problem"]["index"]
                for problem in get_division_problems(contest, addition):
                    if get_problem_short(problem) == problem_short:
                        break
                else:
                    raise ExceptionParseAccounts("Not found problem")

                ret.setdefault("submissions", []).append({
                    "contest": contest,
                    "problem": problem,
                    "info": submission_info,
                })

            if not submission_info.get("updated"):
                continue

            ret["n_updated"] += 1

            stat.addition = result[account.key]
            stat.save()

        account.info["submissions_"] = info
        account.save(update_fields=["info", "last_submission"])

        if stats_caches:
            ret["n_contests"] = len(stats_caches)
        return ret
