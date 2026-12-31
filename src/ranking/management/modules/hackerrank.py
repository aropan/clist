import collections
import copy
import json
import re
from concurrent.futures import ThreadPoolExecutor as PoolExecutor
from datetime import timedelta
from time import sleep
from urllib.parse import quote, urljoin

from clist.templatetags.extras import as_number, get_item, get_problem_key
from logify.live import tqdm
from ranking.management.modules.common import LOG, REQ, UNCHANGED, BaseModule, utc_now
from ranking.management.modules.excepts import ExceptionParseStandings, FailOnGetResponse
from utils.ratelimiter import RateLimiter


class Statistic(BaseModule):
    DELAY = 1
    MAX_WORKERS = 8
    CHALLENGES_PER_PAGE = 50

    @staticmethod
    def get(url):
        n_attempts = 0
        while True:
            try:
                Statistic.DELAY *= 0.9
                Statistic.DELAY = max(0.5, min(Statistic.DELAY, 10))
                sleep(Statistic.DELAY)
                page = REQ.get(url)
                break
            except FailOnGetResponse as e:
                n_attempts += 1
                if e.code == 429 and n_attempts < 10:
                    Statistic.DELAY *= 1.5
                    continue
                raise e
        return page

    def _get_challenges(self, offset=0):
        api_url = self.url.rstrip("/").replace("/contests/", "/rest/contests/")
        url = f"{api_url}/challenges?offset={offset}&limit={self.CHALLENGES_PER_PAGE}"
        return json.loads(self.get(url))

    @staticmethod
    def _problem_result(score, problem_info):
        result = {"result": score}
        if "full_score" in problem_info:
            result["partial"] = score < problem_info["full_score"]
        return result

    def _standings_page_batch(self, total_pages, pages_limit, standings):
        pages_limited = total_pages > pages_limit
        saved_offset = self.info.get("_pages_offset", 1)
        offset = saved_offset if pages_limited and 1 <= saved_offset <= total_pages else 1
        batch = range(offset, offset + min(pages_limit, total_pages))
        standings["keep_results"] = pages_limited
        if batch.stop <= total_pages:
            standings.update(_pages_offset=batch.stop, require_statistics_update=True, skip_problem_rating=True)
        elif saved_offset != 1:
            standings["_pages_offset"] = 1
        if "_pages_offset" in standings:
            standings["result_info_fields"] = ["_pages_offset"]
        return batch

    @classmethod
    def _fetch_remaining_pages(cls, batch, total_pages, fetch_page, desc, page_map=map):
        pages = range(max(2, batch.start), min(batch.stop, total_pages + 1))
        with tqdm(total=len(pages), desc=desc) as pbar:
            for data in page_map(fetch_page, pages):
                yield data
                pbar.set_postfix(delay=f"{cls.DELAY:.5f}", refresh=False)
                pbar.update()

    def _get_orchestrate_standings(self, statistics):
        contest_url = self.url.rstrip("/")
        challenges = self._get_challenges()["models"]
        if len(challenges) != 1:
            raise ExceptionParseStandings(
                f"Expected one Orchestrate challenge, found {len(challenges)}", preserve_reparse=True
            )
        challenge = challenges[0]
        api_url = self.host + f"community/hackathon/leaderboard?contest_id={self.key}&challenge_id={challenge['id']}"

        @RateLimiter(max_calls=1, period=2)
        def fetch_page(page):
            response = json.loads(self.get(f"{api_url}&page={page}"))
            data = response.get("data")
            if response.get("error") or not data or not (data.get("show_leaderboard") or data.get("results_announced")):
                raise ExceptionParseStandings("Orchestrate leaderboard is unavailable", preserve_reparse=True)
            entries = data.get("entries", [])
            if "pagination" not in data:
                if data.get("total_participants", 0) > len(entries):
                    raise ExceptionParseStandings("Incomplete Orchestrate leaderboard", preserve_reparse=True)
                data["pagination"] = {"page": 1, "total_pages": 1}
            if not entries or data["pagination"]["page"] != page:
                raise ExceptionParseStandings(f"Missing Orchestrate leaderboard page {page}", preserve_reparse=True)
            return data

        data = fetch_page(1)
        stages = {}
        released = set()
        for stage in data.get("evaluation", {}).get("stages", []):
            key = stage["key"]
            problem = stages[key] = {"short": key, "name": stage["label"]}
            if stage.get("max_score") is not None:
                problem["full_score"] = stage["max_score"]
            if stage["released"]:
                released.add(key)

        if not stages and self.info.get("problems"):
            raise ExceptionParseStandings("Missing Orchestrate evaluation stages", preserve_reparse=True)

        result = {}
        hacker_pages = {}
        breakdowns = {}
        unnamed = []

        def add_entry(handle, entry):
            row = result[handle] = {"member": handle, "place": entry["rank"], "solving": entry["score"]}
            if entry.get("display_name"):
                row["name"] = entry["display_name"]
            for field in ("country", "medal", "hacker_id", "rank_improved"):
                if entry.get(field) is not None:
                    row[field] = entry[field]
            breakdowns[handle] = entry.get("breakdown") or {}

        def process_page(data):
            page = data["pagination"]["page"]
            for entry in data["entries"]:
                hacker_id = entry.get("hacker_id")
                if hacker_id is not None and hacker_pages.setdefault(hacker_id, page) != page:
                    raise ExceptionParseStandings(
                        f"Repeated hacker_id {hacker_id} on page {page}", preserve_reparse=True
                    )
                if handle := (entry.get("username") or "").strip():
                    add_entry(handle, entry)
                else:
                    unnamed.append(entry)

        standings = {
            "url": f"{contest_url}/challenges/{challenge['slug']}/leaderboard",
            "result": result,
            "problems": list(stages.values()),
            "hidden_fields": ["hacker_id", "rank_improved"],
            "skip_problem_rating": not data.get("is_final", False),
        }
        process_page(data)
        total_pages = data["pagination"]["total_pages"]
        total_items = data["pagination"].get("total_items")
        stage_releases = {key: key in released for key in stages}
        batch = self._standings_page_batch(total_pages, self.resource.info["statistics"]["pages_limit"], standings)
        pages_fetched = 1
        for page in self._fetch_remaining_pages(batch, total_pages, fetch_page, "getting Orchestrate pages"):
            pagination = page["pagination"]
            if pagination["total_pages"] != total_pages or pagination.get("total_items") != total_items:
                raise ExceptionParseStandings(
                    f"Orchestrate pagination changed on page {pagination['page']}", preserve_reparse=True
                )
            page_stages = get_item(page, "evaluation.stages")
            if page_stages is not None and {s["key"]: s["released"] for s in page_stages} != stage_releases:
                raise ExceptionParseStandings(
                    f"Orchestrate stages changed on page {pagination['page']}", preserve_reparse=True
                )
            process_page(page)
            pages_fetched += 1

        if pages_fetched == total_pages and total_items is not None and len(hacker_pages) != total_items:
            raise ExceptionParseStandings(
                f"Expected {total_items} Orchestrate participants, got {len(hacker_pages)}", preserve_reparse=True
            )

        if unnamed:
            saved_handles = {}
            for handle, stat in statistics.items():
                hacker_id = stat.get("hacker_id")
                if hacker_id is not None and handle != stat.get("_old_key"):
                    saved_handles[hacker_id] = handle if hacker_id not in saved_handles else None
            for entry in unnamed:
                handle = saved_handles.get(entry.get("hacker_id"))
                if handle and handle not in result:
                    add_entry(handle, entry)
                else:
                    standings["keep_results"] = True

        incomplete = {handle for handle, scores in breakdowns.items() if not released.issubset(scores)}
        missing = incomplete - statistics.keys()
        saved_problems = {}
        if missing and (history := get_item(self, "contest.statistics_set")):
            saved_problems = dict(
                history.filter(account__key__in=missing).values_list("account__key", "addition__problems")
            )
        for handle, breakdown in breakdowns.items():
            if handle in incomplete:
                problems = get_item(statistics, (handle, "problems"), saved_problems.get(handle)) or {}
                for key, problem in problems.items():
                    breakdown.setdefault(key, problem.get("result"))
            for key, score in breakdown.items():
                if key in released and score is not None:
                    result[handle].setdefault("problems", {})[key] = self._problem_result(score, stages[key])
        return standings

    def get_standings(self, users=None, statistics=None, **kwargs):
        standings_url = self.url.rstrip("/") + "/leaderboard"

        per_page = 100
        if "/contests/" in self.url:
            kind = get_item(self.info, "parse.kind") or get_item(self, "contest.kind")
            if kind == "orchestrate":
                return self._get_orchestrate_standings(statistics or {})
            api_standings_url_format = standings_url.replace("/contests/", "/rest/contests/")
            api_standings_url_format += "?offset={offset}&limit={limit}"
            fetching_problems = True
        elif "/competitions/" in self.url:
            url = self.host + f"api/hrw/resources/{self.key}?include=leaderboard"
            page = REQ.get(url)
            data = json.loads(page)
            entry_id = data["included"][0]["id"]
            api_standings_url_format = self.host + f"api/hrw/resources/leaderboards/{entry_id}/leaderboard_entries"
            api_standings_url_format += "?page[limit]={limit}&page[offset]={offset}"
            fetching_problems = False
        else:
            raise ExceptionParseStandings(f"Unusual url = {self.url}")

        @RateLimiter(max_calls=1, period=2)
        def fetch_page(page):
            offset = (page - 1) * per_page
            url = api_standings_url_format.format(offset=offset, limit=per_page)
            page = Statistic.get(url)
            data = json.loads(page)
            data["rows"] = data["models"] if "models" in data else data["data"]
            data["total"] = data["meta"]["record_count"] if "meta" in data else data["total"]
            data["pages"] = (data["total"] - 1) // (per_page) + 1
            return data

        result = {}
        hidden_fields = set()
        schools = {}

        def process_data(data):
            school_ids = set()
            for r in data["rows"]:
                if isinstance(r.get("attributes"), dict):
                    r = r["attributes"]

                def get(*fields, r=r):
                    for f in fields:
                        if f in r:
                            return r.pop(f)
                    return None

                handle = get("hacker", "name")
                if handle is None:
                    continue
                row = result.setdefault(handle, collections.OrderedDict())
                row["member"] = handle
                score = get("score", "solved_challenges")
                if score is None:
                    score = get("percentage_score") * 100
                row["solving"] = score
                row["place"] = get("rank", "leaderboard_rank")
                time = get("time_taken", "time_taken_seconds")
                if time:
                    row["time"] = self.to_time(time, 3)

                country = get("country")
                if country:
                    row["country"] = country

                avatar_url = get("avatar")
                if avatar_url:
                    row["info"] = {"avatar_url": avatar_url}

                if statistics and handle in statistics:
                    stat = statistics[handle]
                    for k in ("old_rating", "rating_change", "new_rating", "problems"):
                        if k in stat:
                            row[k] = stat[k]

                challenges = r.pop("challenges", None) or []
                for challenge in challenges:
                    attempts = challenge["submissions"]
                    if not attempts:
                        continue

                    time_taken = challenge["time_taken"]
                    problems = row.setdefault("problems", {})
                    problem_key = get_problem_key(problems_infos[challenge["slug"]])
                    problem = problems.setdefault(problem_key, {})
                    if time_taken:
                        problem["time"] = self.to_time(time_taken, 3)
                        problem["time_in_seconds"] = time
                        problem["result"] = f"+{attempts - 1}" if attempts > 1 else "+"
                    else:
                        problem["result"] = f"-{attempts}"
                    penalty = challenge["penalty"]
                    if penalty:
                        problem["penalty_time"] = penalty

                for k, v in r.items():
                    if k not in row and v is not None:
                        row[k] = v
                        hidden_fields.add(k)

                if "school_id" in row and row["school_id"] not in schools:
                    school_ids.add(row["school_id"])

            if school_ids:
                query = ",".join(school_ids)
                url = self.host + f"community/v1/schools?page[limit]={len(school_ids)}&filter[unique_id]={query}"
                page = REQ.get(url)
                data = json.loads(page)
                for s in data["data"]:
                    schools[s["id"]] = s["attributes"]["name"]

            for row in result.values():
                if "school_id" in row and "school" not in row and row["school_id"] in schools:
                    row["school"] = schools[row["school_id"]]

        def fetch_problems():
            problems_url = self.url.rstrip("/") + "/challenges"
            offset = 0
            ret = collections.OrderedDict()
            data = None
            while True:
                try:
                    data = self._get_challenges(offset)
                except FailOnGetResponse as e:
                    if e.code == 404:
                        break
                    raise e
                previous_count = len(ret)
                for problem_model in data["models"]:
                    code = problem_model.pop("id")
                    slug = problem_model.pop("slug")
                    problem_info = {
                        "code": code,
                        "name": problem_model.pop("name"),
                        "slug": slug,
                        "url": f"{problems_url}/{slug}/problem",
                    }
                    full_score = problem_model.pop("max_score", None)
                    if full_score:
                        problem_info["full_score"] = full_score
                    for tag in problem_model.pop("tag_names"):
                        problem_info.setdefault("tags", []).append(tag.lower())
                    problem_info["_more_fields"] = problem_model
                    ret[code] = problem_info
                if len(ret) - previous_count < self.CHALLENGES_PER_PAGE:
                    break
                offset += self.CHALLENGES_PER_PAGE
            if data is not None and data["total"] != len(ret):
                raise ExceptionParseStandings(f"Not all problems are fetched: {len(ret)} of {data['total']}")

            return ret

        def process_problem_data(data, problem_info):
            for r in data["rows"]:
                handle = r.pop("hacker")
                if handle not in result:
                    if statistics and handle in statistics:
                        row = copy.deepcopy(statistics[handle])
                        row["place"] = UNCHANGED
                        row["solving"] = UNCHANGED
                    else:
                        row = {}
                    row["member"] = handle
                    result[handle] = row
                problem = self._problem_result(as_number(r["score"]), problem_info)
                time = r.get("time_taken")
                if time:
                    problem["time"] = self.to_time(time, 3)
                    problem["time_in_seconds"] = time
                language = r.get("language")
                if language:
                    problem["language"] = language

                problem_key = get_problem_key(problem_info)
                problems = result[handle].setdefault("problems", {})
                problems[problem_key] = problem

        try:
            data = fetch_page(1)
        except FailOnGetResponse as e:
            if e.code == 404:
                return {"action": "delete"}
            raise e

        problems_infos = collections.OrderedDict()
        with_submissions = False

        if data.get("contest_challenges"):
            for challenge in data["contest_challenges"]:
                slug = challenge["slug"]
                problems_infos[slug] = {
                    "short": challenge["letter"],
                    "name": challenge["name"],
                    "slug": slug,
                    "url": f"{self.url}/challenges/{slug}/problem",
                }

        if fetching_problems and not problems_infos:
            problems_infos = fetch_problems()
            with_submissions = True

        process_data(data)

        pages_limit = self.resource.info["statistics"]["pages_limit"]
        total_pages = data["pages"]
        pages_limited = total_pages > pages_limit
        if pages_limited:
            pages_offset = self.info.get("_pages_offset", 1)
            LOG.warning(f"Limit number of pages from {total_pages} to {pages_limit}, offset = {pages_offset}")
        is_over = self.end_time < utc_now()
        with_submissions = with_submissions and (is_over or not pages_limited) and len(problems_infos)
        if with_submissions:
            pages_limit = max(1, round(pages_limit / (len(problems_infos) / 4 + 1)))
            LOG.warning(f"Limit number of pages with submissions = {pages_limit}")
        pagination = {}
        batch = self._standings_page_batch(total_pages, pages_limit, pagination)
        with PoolExecutor(max_workers=Statistic.MAX_WORKERS) as executor:
            for data in self._fetch_remaining_pages(batch, total_pages, fetch_page, "getting pages", executor.map):
                process_data(data)

            if with_submissions:
                for problem_info in problems_infos.values():
                    standings_problem_url = re.sub(r"/problem$", "/leaderboard", problem_info["url"])
                    api_standings_url_format = standings_problem_url.replace("/contests/", "/rest/contests/")
                    api_standings_url_format += "?offset={offset}&limit={limit}"

                    first_page = fetch_page(1)
                    process_problem_data(first_page, problem_info)
                    desc = f"getting pages {problem_info['slug']}"
                    for data in self._fetch_remaining_pages(batch, first_page["pages"], fetch_page, desc, executor.map):
                        process_problem_data(data, problem_info)

        n_empty_problems = 0
        for row in result.values():
            n_empty_problems += bool(row.get("solving") and not row.get("problems"))
        skip_problem_rating = problems_infos and n_empty_problems >= len(result) * 0.1

        standings = {
            "result": result,
            "hidden_fields": list(hidden_fields),
            "problems": list(problems_infos.values()),
            "skip_problem_rating": skip_problem_rating,
            "url": standings_url,
            **pagination,
        }

        return standings

    @staticmethod
    def get_users_infos(users, resource, accounts, pbar=None):
        @RateLimiter(max_calls=Statistic.MAX_WORKERS, period=1)
        def fetch_profile(user):
            url = urljoin(resource.url, f"/rest/contests/master/hackers/{quote(user, safe='')}/profile")
            try:
                page = Statistic.get(url)
            except FailOnGetResponse as e:
                code = e.code
                if code == 404:
                    return None
                return {}
            page = page.replace(r"\u0000", "")
            data = json.loads(page)
            if not data:
                return None
            data = data["model"]

            username = quote(data["username"], safe="")
            url = urljoin(resource.url, f"/rest/hackers/{username}/rating_histories_elo")
            try:
                page = Statistic.get(url)
            except FailOnGetResponse as e:
                if e.code != 404:
                    raise
                data["ratings"] = None
            else:
                data["ratings"] = json.loads(page)["models"]
            return data

        with PoolExecutor(max_workers=Statistic.MAX_WORKERS) as executor:
            profiles = executor.map(fetch_profile, users)
            for user, data in zip(users, profiles):
                if pbar:
                    pbar.update()
                if not data:
                    if data is None:
                        yield {"delete": True}
                    else:
                        yield {"skip": True}
                    continue

                data = {k: v for k, v in data.items() if v is not None and (v or not isinstance(v, str))}

                info = {}

                country = data.pop("country", None)
                if country:
                    info["country"] = country

                school = data.pop("school", None)
                if school:
                    info["school"] = school

                avatar_url = data.pop("avatar", None)
                if avatar_url:
                    info["avatar_url"] = avatar_url

                name = data.pop("name", None)
                if name is not None:
                    name = name.strip()
                    name = re.sub(r"\s+", " ", name)
                info["name"] = name

                contest_addition_update = {}

                ratings = data.pop("ratings", None)
                if ratings is None:
                    info["delta"] = timedelta(days=1)
                elif ratings:
                    for category in ratings:
                        last_rating = None
                        for rating in category["events"]:
                            update = collections.OrderedDict()
                            new_rating = int(rating["rating"])
                            if last_rating is not None:
                                update["old_rating"] = last_rating
                                update["rating_change"] = new_rating - last_rating
                            update["new_rating"] = new_rating
                            last_rating = new_rating

                            for field in ("contest_slug", "contest_name"):
                                if rating.get(field):
                                    update["_group"] = rating[field]
                                    break

                            contest_name = rating["contest_name"]
                            for contest_key in {contest_name, contest_name.strip()}:
                                contest_addition_update[contest_key] = update

                        if last_rating is not None and category["category"].lower() == "algorithms":
                            info["rating"] = last_rating

                info["extra"] = data

                ret = {"info": info, "canonical_key": data["username"]}
                if contest_addition_update:
                    ret["contest_addition_update_params"] = {
                        "update": contest_addition_update,
                        "by": "title",
                        "clear_rating_change": True,
                    }

                if user != data["username"]:
                    ret["rename"] = data["username"]

                yield ret
