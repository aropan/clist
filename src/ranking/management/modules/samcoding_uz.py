import json
import re
from collections import defaultdict
from contextlib import suppress
from copy import deepcopy
from datetime import timedelta
from urllib.parse import quote, urlsplit

import arrow
from django.db import transaction

from clist.templatetags.extras import get_statistic_stats, is_improved_solution, is_solved
from ranking.management.modules.common import REQ, BaseModule
from ranking.management.modules.excepts import ExceptionParseAccounts, ExceptionParseStandings, FailOnGetResponse
from ranking.utils import create_upsolving_statistic

API_URL = "https://samcoding.uz/api/"
JSON_HEADERS = {"Accept": "application/json", "Accept-Language": "en"}
SUBMISSIONS_PAGE_SIZE = 100
UPSOLVING_VERSION = 1
PENDING_VERDICTS = {"Waiting", "Pending", "In Queue", "Queued", "Running", "Compiling"}


def parse_verdict(value):
    if not isinstance(value, str) or not value:
        return {"verdict": value}
    match = re.fullmatch(r"(.+?)(?:\s+#(\d+))?", value)
    name, test = match.groups()
    if name == "Accepted":
        verdict = "AC"
    elif name.isupper():
        verdict = name
    else:
        verdict = "".join(word[0].upper() for word in name.split())
    parsed = {"verdict": verdict, "verdict_full": value}
    if test is not None:
        parsed["test"] = int(test)
    return parsed


def get_page(url, page, *, page_size=None):
    params = f"{'&' if '?' in url else '?'}page={page}"
    if page_size:
        params += f"&pageSize={page_size}"
    data = REQ.get(url + params, headers=JSON_HEADERS, return_json=True)
    return validate_page(data, page, url + params)


def validate_page(data, page, url):
    if (
        not isinstance(data, dict)
        or data.get("page") != page
        or not isinstance(data.get("pagesCount"), int)
        or not isinstance(data.get("data"), list)
    ):
        raise ExceptionParseStandings(f"Unexpected API page: {url}")
    return data


def get_contest_data(url, *, allow_pending=False):
    try:
        data = REQ.get(url, headers=JSON_HEADERS, return_json=True)
    except FailOnGetResponse as e:
        if not allow_pending or e.code != 400:
            raise
        with suppress(ValueError, RecursionError):
            data = json.loads(e.response or "")
            if isinstance(data, dict) and data.get("status") == "error":
                return None
        raise
    if not isinstance(data, dict):
        raise ExceptionParseStandings(f"Unexpected contest response: {url}")
    return data


def get_rating_changes(url):
    data = get_contest_data(url, allow_pending=True)
    if data is None:
        return None
    if data.get("status") == "ok" and isinstance(data.get("result"), list):
        return data["result"]
    data = validate_page(data, 1, url)
    total = data.get("total")
    pages = data["pagesCount"]
    changes = list(data["data"])
    for page in range(2, pages + 1):
        data = get_page(url, page)
        if data.get("total") != total or data["pagesCount"] != pages:
            raise ExceptionParseStandings(f"Inconsistent rating changes pagination: {url}", preserve_reparse=True)
        changes.extend(data["data"])
    if len(changes) != total:
        raise ExceptionParseStandings(f"Incomplete rating changes: {url}", preserve_reparse=True)
    return changes


def parse_submission(item):
    return {
        "submission_id": item["id"],
        "language": item["language"],
        "exec_time": f"{item['time_used']} ms",
        "memory_usage": f"{item['memory_used']} KB",
        **parse_verdict(item["verdict"]),
    }


def merge_problems(contest_problems, clist_problems):
    problems = {
        item["letter"]: {
            "short": item["letter"],
            "name": item["problem_title"],
            "url": item["url"],
            "full_score": item["score"],
        }
        for item in contest_problems
    }
    for item in clist_problems:
        short = item["short"]
        problem = problems.setdefault(short, {"short": short})
        for field in ("name", "url", "full_score", "archive_url", "tags"):
            if item.get(field) is not None:
                problem[field] = item[field]
    return problems


def restore_upsolving(get_problem, statistics, problems):
    for member, old_row in statistics.items():
        for short, old_problem in old_row.get("problems", {}).items():
            if short not in problems or "upsolving" not in old_problem:
                continue
            problem = get_problem(member, short, upsolve=True)
            problem["upsolving"] = deepcopy(old_problem["upsolving"])


class Statistic(BaseModule):
    def get_standings(self, users=None, statistics=None, more_statistics=None, **kwargs):
        contest_url = f"{API_URL}contests/{quote(str(self.key), safe='')}/"
        contest_data = get_contest_data(contest_url)
        if not isinstance(contest_data.get("problems"), list):
            raise ExceptionParseStandings(f"Unexpected contest response: {contest_url}")
        if not isinstance(contest_data.get("is_rating"), bool):
            raise ExceptionParseStandings(f"Missing or invalid is_rating: {contest_url}", preserve_reparse=True)
        if contest_data["status"] == "upcoming":
            return {"action": "skip"}
        format_type = contest_data.get("format_type")
        if format_type not in {"icpc", "ioi"}:
            raise ExceptionParseStandings(f"Unexpected contest format: {format_type}")

        finished = contest_data["status"] == "finished"
        clist_url = contest_url + "clist-standings/"
        clist_data = get_contest_data(clist_url, allow_pending=not finished)
        if clist_data is None:
            return {"action": "skip", "keep_results": True}
        if (
            clist_data.get("status") != "ok"
            or not isinstance(clist_data.get("problems"), list)
            or not isinstance(clist_data.get("standings"), list)
        ):
            raise ExceptionParseStandings(f"Unexpected standings response: {clist_url}")
        statistics = statistics or {}
        clist_rows = {item["member"]: item for item in clist_data["standings"]}
        problems = merge_problems(contest_data["problems"], clist_data["problems"])
        full_scores = {short: problem["full_score"] for short, problem in problems.items()}
        result = self._get_standings_rows(contest_url, clist_rows, format_type, full_scores, statistics)
        standings = {
            "url": clist_data["url"],
            "standings_kind": "icpc" if format_type == "icpc" else "scoring",
            "problems": list(problems.values()),
            "result": result,
        }
        if finished and contest_data["is_rating"]:
            ratings_url = contest_url + "rating-changes/"
            changes = get_rating_changes(ratings_url)
            if changes is not None:
                self._apply_rating_changes(ratings_url, result, changes)
            else:
                # Reject incomplete problem lists before advancing the submission cursor.
                missing = {p["short"] for p in self.info.get("problems") or []} - problems.keys()
                if missing:
                    raise ExceptionParseStandings(
                        f"Missing problems {sorted(missing)}: {contest_url}", preserve_reparse=True
                    )
                standings.update(keep_results=True, keep_rating_fields=True)

        def get_problem(member, short, *, upsolve):
            if not upsolve:
                return result.get(member, {}).get("problems", {}).get(short)
            if member not in result:
                # An upsolve can belong to a participant omitted from a partial table.
                saved = (more_statistics or {}).get(member)
                if standings.get("keep_results") and saved:
                    row = result[member] = deepcopy(statistics[member])
                    row.update(member=member, place=saved["place"], solving=saved["score"])
                    if saved["_no_update_n_contests"]:
                        row["_no_update_n_contests"] = True
                else:
                    result[member] = {"member": member, "place": None, "_no_update_n_contests": True}
            return result[member].setdefault("problems", {}).setdefault(short, {})

        restore_upsolving(get_problem, statistics, problems)
        submissions_info = self._update_contest_submissions(
            contest_url + "submissions/", get_problem, format_type, full_scores
        )
        if users:
            standings["result"] = {member: result[member] for member in users if member in result}
        elif submissions_info is not None:
            standings["submissions_info"] = submissions_info
        return standings

    def _get_standings_rows(self, contest_url, clist_rows, format_type, full_scores, statistics):
        standings_url = contest_url + "standings/"
        result = {}
        data = get_page(standings_url, 1)
        if "total" not in data or type(data["total"]) is not int or data["total"] < 0:
            raise ExceptionParseStandings(f"Invalid standings total: {standings_url}", preserve_reparse=True)
        total = data["total"]
        pages = data["pagesCount"]
        if pages < 0 or (total and not pages):
            raise ExceptionParseStandings(f"Invalid standings page count: {standings_url}", preserve_reparse=True)
        page = 1
        while True:
            for item in data["data"]:
                member = item.get("username")
                if not member:
                    raise ExceptionParseStandings(f"Missing username on {standings_url}?page={page}")
                if member not in clist_rows:
                    raise ExceptionParseStandings(
                        f"Missing member {member} on {contest_url}clist-standings/", preserve_reparse=True
                    )
                if member in result:
                    raise ExceptionParseStandings(
                        f"Duplicate standings member {member}: {standings_url}", preserve_reparse=True
                    )
                row = result[member] = {"member": member}
                row["place"] = clist_rows[member]["place"]
                if row["place"] is None:
                    row["_no_update_n_contests"] = True
                if format_type == "icpc":
                    row["solving"] = item["solved_count"]
                    row["penalty"] = item["penalty"]
                else:
                    row["solving"] = item["total_score"]
                    row["solved_count"] = item["solved_count"]
                if name := " ".join(filter(None, (item.get("first_name"), item.get("last_name")))):
                    row["name"] = name
                if country := item.get("country_code"):
                    row["country"] = country.upper()

                row_problems = row.setdefault("problems", {})
                for short, task in item["problems_data"].items():
                    if short not in full_scores:
                        raise ExceptionParseStandings(
                            f"Unknown problem {short} on {standings_url}", preserve_reparse=True
                        )
                    old_problem = statistics.get(member, {}).get("problems", {}).get(short, {})
                    row_problems[short] = self._parse_problem_result(task, format_type, old_problem)

            if page >= pages:
                break
            page += 1
            data = get_page(standings_url, page)
            if data.get("total") != total or data["pagesCount"] != pages:
                raise ExceptionParseStandings(
                    f"Inconsistent standings pagination: {standings_url}", preserve_reparse=True
                )
        if len(result) != total:
            raise ExceptionParseStandings(
                f"Incomplete standings: expected {total}, got {len(result)} on {standings_url}", preserve_reparse=True
            )
        for member, clist_row in clist_rows.items():
            if clist_row["place"] is not None and member not in result:
                raise ExceptionParseStandings(
                    f"Ranked member {member} missing from standings: {standings_url}", preserve_reparse=True
                )
        return result

    def _parse_problem_result(self, task, format_type, old_problem):
        attempts = task["attempts"]
        if format_type == "icpc":
            if task["solved"]:
                problem = {"result": "+" if attempts == 1 else f"+{attempts - 1}"}
            else:
                problem = {"result": f"-{attempts}"}
        else:
            problem = {"result": task["score"], "attempts": attempts}
            if not task["solved"]:
                problem["partial"] = True
        if task.get("time") is not None and (format_type == "ioi" or task["solved"]):
            problem["time"] = self.to_time(task["time"], 2)
        if old_problem.get("result") == problem["result"]:
            for field in (
                "submission_id",
                "language",
                "verdict",
                "verdict_full",
                "test",
                "exec_time",
                "memory_usage",
            ):
                if field in old_problem:
                    problem[field] = old_problem[field]
            if old_problem.get("verdict"):
                problem.update(parse_verdict(old_problem.get("verdict_full", old_problem["verdict"])))
        return problem

    def _apply_rating_changes(self, ratings_url, result, changes):
        rated_handles = set()
        for change in changes:
            if (
                not isinstance(change, dict)
                or str(change.get("contestId")) != str(self.key)
                or not isinstance(change.get("handle"), str)
                or not isinstance(change.get("oldRating"), int)
                or not isinstance(change.get("newRating"), int)
            ):
                raise ExceptionParseStandings(f"Unexpected rating change: {ratings_url}")
            handle = change["handle"]
            if handle in rated_handles:
                raise ExceptionParseStandings(
                    f"Duplicate rating change for {handle}: {ratings_url}", preserve_reparse=True
                )
            rated_handles.add(handle)
            if handle not in result:
                raise ExceptionParseStandings(
                    f"Rated member {handle} missing from standings: {ratings_url}", preserve_reparse=True
                )
            row = result[handle]
            row["old_rating"] = change["oldRating"]
            row["new_rating"] = change["newRating"]
            row["rating_change"] = row["new_rating"] - row["old_rating"]

    def _update_contest_submissions(self, submissions_url, get_problem, format_type, full_scores):
        try:
            metadata = get_page(submissions_url, 1, page_size=1)
        except FailOnGetResponse as e:
            if e.code == 403:
                return None
            raise

        submissions_info = deepcopy(getattr(self.contest, "submissions_info", {}) or {})
        if submissions_info.get("upsolving_version") != UPSOLVING_VERSION:
            submissions_info = {"upsolving_version": UPSOLVING_VERSION}
        last_submission_id = submissions_info.get("last_submission_id", -1)
        pending_submission_ids = set(submissions_info.get("pending_submission_ids", []))
        stop_id = min(last_submission_id, min(pending_submission_ids, default=last_submission_id))
        total = metadata.get("total")
        if not isinstance(total, int) or total < 0:
            raise ExceptionParseStandings(f"Unexpected submissions count: {submissions_url}")
        last_page = (total + SUBMISSIONS_PAGE_SIZE - 1) // SUBMISSIONS_PAGE_SIZE
        if total:
            latest = get_page(submissions_url, total, page_size=1)["data"]
            if len(latest) != 1 or not isinstance(latest[0].get("id"), int):
                raise ExceptionParseStandings(f"Unexpected latest submission: {submissions_url}")
            if latest[0]["id"] <= last_submission_id and not pending_submission_ids:
                last_page = 0
        newest_id = last_submission_id
        new_count = 0
        previous_min_id = None
        for page in range(last_page, 0, -1):
            data = get_page(submissions_url, page, page_size=SUBMISSIONS_PAGE_SIZE)
            submissions = data["data"]
            if data.get("total") != total:
                raise ExceptionParseStandings(f"Submissions changed during pagination: {submissions_url}")
            if not submissions:
                raise ExceptionParseStandings(f"Empty submissions page: {submissions_url}?page={page}")
            ids = [item["id"] for item in submissions]
            if ids != sorted(ids) or (previous_min_id is not None and ids[-1] >= previous_min_id):
                raise ExceptionParseStandings(f"Submissions out of order: {submissions_url}?page={page}")
            previous_min_id = ids[0]
            newest_id = max(newest_id, ids[-1])
            for item in submissions:
                if item["id"] <= last_submission_id and item["id"] not in pending_submission_ids:
                    continue
                if item["id"] > last_submission_id:
                    new_count += 1
                if item.get("verdict") in PENDING_VERDICTS:
                    pending_submission_ids.add(item["id"])
                    continue
                pending_submission_ids.discard(item["id"])
                self._apply_contest_submission(item, get_problem, format_type, full_scores)
            if ids[0] <= stop_id:
                break
        if newest_id > last_submission_id:
            submissions_info["last_submission_id"] = newest_id
            submissions_info["count"] = submissions_info.get("count", 0) + new_count
        if pending_submission_ids:
            submissions_info["pending_submission_ids"] = sorted(pending_submission_ids)
        else:
            submissions_info.pop("pending_submission_ids", None)
        return submissions_info

    def _apply_contest_submission(self, item, get_problem, format_type, full_scores):
        member = item.get("username")
        if not member:
            return
        short = item.get("problem")
        if short not in full_scores:
            raise ExceptionParseStandings(f"Unknown problem {short} in submission {item['id']}", preserve_reparse=True)
        is_upsolve = item.get("is_upsolve")
        if is_upsolve is None:
            is_upsolve = item.get("relative_time_seconds", 0) > self.contest.duration.total_seconds()
        problem = get_problem(member, short, upsolve=is_upsolve)
        if is_upsolve:
            upsolving = parse_submission(item)
            if format_type == "icpc":
                upsolving["result"] = "+" if item.get("verdict") == "Accepted" else "-"
            else:
                upsolving["result"] = item["score"]
                if item["score"] < full_scores[short]:
                    upsolving["partial"] = True
            previous = problem.get("upsolving", {})
            if (
                not previous
                or is_improved_solution(upsolving, previous)
                or (
                    upsolving["result"] == previous.get("result")
                    and upsolving.get("partial") == previous.get("partial")
                    and item["id"] > previous.get("submission_id", -1)
                )
            ):
                problem["upsolving"] = upsolving
            return
        if problem is None or "result" not in problem:
            return
        if format_type == "icpc":
            solved = problem["result"].startswith("+")
            accepted = item.get("verdict") == "Accepted"
            if solved != accepted:
                return
        elif problem["result"] != item.get("score"):
            return
        if item["id"] <= problem.get("submission_id", -1):
            return
        problem.pop("test", None)
        problem.update(parse_submission(item))

    @staticmethod
    @transaction.atomic()
    def update_submissions(account, resource, with_submissions=False, **kwargs):
        info = deepcopy(account.submissions_info or {})
        last_id = info.get("last_submission_id", -1)
        pending_ids = set(info.get("pending_submission_ids", []))
        stop_id = min(last_id, min(pending_ids, default=last_id))
        newest_id = last_id
        count = info.get("count", 0)
        contests = {}
        problems = {}
        contest_formats = {}
        candidates = defaultdict(list)
        ret = defaultdict(int)

        def get_contest(key):
            key = str(key)
            if key not in contests:
                contests[key] = resource.contest_set.filter(key=key).first()
            return contests[key]

        url = f"{API_URL}submissions/?user={quote(account.key, safe='')}"
        page = 1
        previous_min_id = None
        total = None
        while True:
            data = get_page(url, page, page_size=SUBMISSIONS_PAGE_SIZE)
            if page == 1:
                total = data.get("total")
            if not isinstance(total, int) or total < 0 or data.get("total") != total:
                raise ExceptionParseAccounts(f"Submissions changed during pagination: {url}")
            submissions = data["data"]
            if not submissions:
                if total:
                    raise ExceptionParseAccounts(f"Empty submissions page: {url}&page={page}")
                break
            ids = [item["id"] for item in submissions]
            if ids != sorted(set(ids), reverse=True) or (previous_min_id is not None and ids[0] >= previous_min_id):
                raise ExceptionParseAccounts(f"Submissions out of order: {url}&page={page}")
            previous_min_id = ids[-1]
            newest_id = max(newest_id, ids[0])

            for item in submissions:
                submission_id = item["id"]
                if submission_id <= last_id and submission_id not in pending_ids:
                    continue
                if item.get("username", "").lower() != account.key.lower():
                    raise ExceptionParseAccounts(f"Unexpected submission user: {url}")
                if submission_id > last_id:
                    count += 1
                submission_time = arrow.get(item["created_at"]).datetime
                if account.last_submission is None or submission_time > account.last_submission:
                    account.last_submission = submission_time
                if not item.get("status") or item["status"] in PENDING_VERDICTS:
                    pending_ids.add(submission_id)
                    continue
                pending_ids.discard(submission_id)

                contest = get_contest(item["contest_id"]) if item.get("contest_id") is not None else None
                if item.get("contest_id") is not None and contest is None:
                    ret["missing_contests"] += 1
                    continue
                if contest is not None and submission_time < contest.end_time:
                    continue

                uid = item["problem_uid"]
                if uid not in problems:
                    problem_url = f"{API_URL}problems/{quote(uid, safe='')}/"
                    try:
                        problem_data = REQ.get(problem_url, headers=JSON_HEADERS, return_json=True)
                    except FailOnGetResponse as e:
                        if e.code != 404:
                            raise
                        problem_data = None
                    if problem_data is not None and (
                        not isinstance(problem_data, dict) or problem_data.get("uid") != uid
                    ):
                        raise ExceptionParseAccounts(f"Unexpected problem response: {problem_url}")
                    problems[uid] = problem_data
                problem_data = problems[uid]
                problem_path = urlsplit((problem_data or {}).get("url", "")).path
                match = re.fullmatch(r"/problems/([^/]+)/([^/]+)/?", problem_path)
                if not match:
                    ret["missing_problems"] += 1
                    continue
                contest_key, short = match.groups()
                if contest is None:
                    contest = get_contest(contest_key)
                if contest is None:
                    ret["missing_contests"] += 1
                    continue
                if submission_time < contest.end_time:
                    continue
                problem_info = next((p for p in contest.problems_list if p["short"] == short), None)
                if contest.key != contest_key or problem_info is None:
                    ret["missing_problems"] += 1
                    continue

                if contest.pk not in contest_formats:
                    format_type = {"icpc": "icpc", "scoring": "ioi"}.get(contest.standings_kind)
                    if format_type is None:
                        contest_url = f"{API_URL}contests/{quote(contest.key, safe='')}/"
                        contest_data = REQ.get(contest_url, headers=JSON_HEADERS, return_json=True)
                        format_type = contest_data.get("format_type") if isinstance(contest_data, dict) else None
                        if format_type not in {"icpc", "ioi"}:
                            raise ExceptionParseAccounts(f"Unexpected contest format: {contest_url}")
                    contest_formats[contest.pk] = format_type

                upsolving = parse_submission(item | {"language": item["language_name"], "verdict": item["status"]})
                accepted = item["status"] == "Accepted"
                if contest_formats[contest.pk] == "ioi":
                    if accepted:
                        full_score = problem_info.get("full_score")
                        if not isinstance(full_score, (int, float)) or full_score <= 0:
                            raise ExceptionParseAccounts(f"Missing full score: contest={contest.key}, problem={short}")
                        upsolving["result"] = full_score
                    else:
                        upsolving.update(result=0, partial=True)
                else:
                    upsolving["result"] = "+" if accepted else "-"
                upsolving["submission_time"] = submission_time.timestamp()
                candidates[contest].append((short, upsolving))
                if with_submissions:
                    ret.setdefault("submissions", []).append({
                        "contest": contest,
                        "problem": problem_info,
                        "info": upsolving,
                    })

            if ids[-1] <= stop_id or page >= data["pagesCount"]:
                break
            page += 1

        # Fetch and lock fresh statistics only after all HTTP requests have finished.
        ret["n_contests"] = 0
        for contest in sorted(candidates, key=lambda c: c.pk):
            statistic, _ = create_upsolving_statistic(
                resource=resource, contest=contest, account=account, select_for_update=True
            )
            updated = False
            for short, upsolving in candidates[contest]:
                problem = statistic.addition.setdefault("problems", {}).setdefault(short, {})
                if is_solved(problem):
                    continue
                previous = problem.get("upsolving", {})
                # The account API has no scores, so a rejection cannot replace a known partial score.
                if previous.get("partial") and not is_solved(upsolving):
                    continue
                if not is_improved_solution(upsolving, previous):
                    continue
                problem["upsolving"] = upsolving
                updated = True
                ret["n_updated"] += 1

            if updated:
                update_fields = ["addition"]
                for field, value in get_statistic_stats(statistic.addition, solving=statistic.solving).items():
                    if getattr(statistic, field) != value:
                        setattr(statistic, field, value)
                        update_fields.append(field)
                statistic.save(update_fields=update_fields)
                ret["n_contests"] += 1
        info.update(last_submission_id=newest_id, count=count)
        if pending_ids:
            info["pending_submission_ids"] = sorted(pending_ids)
        else:
            info.pop("pending_submission_ids", None)
        account.submissions_info = info
        account.save(update_fields=["submissions_info", "last_submission"])
        return ret

    @staticmethod
    def get_users_infos(users, resource, accounts, pbar=None):
        for member in users:
            url = f"{API_URL}users/{quote(member, safe='')}/"
            try:
                data = REQ.get(url, headers=JSON_HEADERS, return_json=True)
            except FailOnGetResponse as e:
                if e.code == 404:
                    yield {"delete": True}
                else:
                    yield {"skip": True, "delta": timedelta(days=1)}
                if pbar:
                    pbar.update()
                continue

            if not isinstance(data, dict) or data.get("username", "").lower() != member.lower():
                raise ExceptionParseAccounts(f"Unexpected profile response: {url}")
            info = {"name": " ".join(filter(None, (data.get("first_name"), data.get("last_name"))))}
            for field in ("avatar", "country", "city", "school", "first_name", "last_name", "tg_link", "cf_link"):
                if data.get(field):
                    info[field] = data[field]
            if isinstance(data.get("rating"), dict):
                for field in ("rating", "max_rating", "rating_color", "rating_name"):
                    if data["rating"].get(field) is not None:
                        info[field] = data["rating"][field]

            ret = {"info": info, "canonical_key": data["username"]}
            if member != data["username"]:
                ret["rename"] = data["username"]
            if pbar:
                pbar.update()
            yield ret
