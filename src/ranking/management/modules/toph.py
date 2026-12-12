#!/usr/bin/env python

import collections
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor as PoolExecutor
from copy import deepcopy
from datetime import timedelta

import yaml
from lxml import etree

from clist.templatetags.extras import as_number, slug
from logify import live as tqdm
from ranking.management.modules.common import LOG, REQ, BaseModule, parsed_table
from ranking.management.modules.excepts import ExceptionParseAccounts, ExceptionParseStandings, FailOnGetResponse


class Statistic(BaseModule):
    def get_standings(self, users=None, statistics=None, **kwargs):
        try:
            page = REQ.get(self.url)
        except FailOnGetResponse as e:
            if e.code == 404:
                return {"action": "delete", "force": True}
            raise e

        try:
            page = REQ.get(f"/problems/contests/{self.key}")
        except FailOnGetResponse as e:
            if e.code == 404:
                raise ExceptionParseStandings("not found problems") from e
            raise e

        table = parsed_table.ParsedTable(html=page)
        contest_problems = []
        with_letter = True
        writers = collections.defaultdict(int)
        for r in table:
            problem = {}
            name = r["Problem"]
            column = name.column
            title = column.node.xpath(".//*[@class='plist__name']")[0]
            name = title.xpath("text()")[0]
            name = re.sub(r"\s+", " ", name).strip()
            problem["name"] = name
            if not re.match(r"^[A-Z][0-9]*\.", name):
                with_letter = False

            href = title.xpath('.//a[starts-with(@href,"/p/")]/@href')
            if href:
                url = urllib.parse.urljoin(REQ.last_url, href[0])
                problem["url"] = url
                problem["code"] = url.strip("/").split("/")[-1]

            if (difficulty := r.get("Difficulty")) and difficulty.value:
                problem["difficulty"] = slug(difficulty.value)

            problem["writers"] = column.node.xpath('.//a[contains(@class,"handle")]/text()')
            for writer in problem["writers"]:
                writers[writer] += 1

            tags = problem.setdefault("tags", [])
            for tag in column.node.xpath('.//a[contains(@href,"/tags/")]/text()'):
                tag = re.sub(r"([^A-Z])([A-Z])", r"\1-\2", tag).lower()
                tags.append(tag)
            contest_problems.append(problem)
        if with_letter:
            for problem in contest_problems:
                short, name = [s.strip() for s in problem["name"].split(".", 1)]
                problem["name"] = name
                problem["short"] = short

        writers = [w for w, _ in sorted(writers.items(), key=lambda r: -r[1])]

        standings_url = self.url.strip("/") + "/standings"
        next_url = standings_url

        def has_mark(v, mark: str) -> bool:
            return bool(
                v.column.node.xpath(f'.//img[contains(@src,"/{mark}.svg")]')
                or v.column.node.xpath(f'.//*[contains(@href,"#{mark}")]')
            )

        urls = []
        results = {}
        problems_info = collections.OrderedDict()
        n_page = 1
        has_penalty = False
        rank = 0
        while next_url:
            page = REQ.get(next_url)
            table = parsed_table.ParsedTable(html=page)
            for r in table:
                to_get_handle = False
                row = {}
                problems = row.setdefault("problems", {})
                pind = 0
                rank += 1
                for k, v in r.items():
                    if k == "#":
                        row["place"] = v.value
                    elif not k:
                        name, *_infos, score = v

                        texts = name.column.node.xpath('.//a[contains(@class,"handle")]/text()')
                        row["name"] = str(texts[0]) if texts else name.value
                        hrefs = name.column.node.xpath('.//a[contains(@href,"/u/")]/@href')
                        if hrefs:
                            row["member"] = [h.rstrip("/").split("/")[-1] for h in hrefs]
                            row["info"] = {"is_virtual": False}
                            if len(row["member"]) > 1:
                                row["name"] = re.sub(r"\s+,", ",", name.value)
                                row["team_id"] = f"{self.pk}_{rank}"
                                row["_members"] = [{"account": m} for m in row["member"]]
                        else:
                            to_get_handle = True
                            row["member"] = f"{row['name']}, {row['place']}, {self.start_time.year}"
                            row["info"] = {"is_virtual": True, "_name_instead_key": True}
                            row["_name_instead_key"] = True

                        for field in v:
                            flag = field.row.node.xpath(".//span[contains(@class,'flag')]/@class")
                            if flag:
                                for f in flag[0].split():
                                    if f == "flag-icon":
                                        continue
                                    for p in "flag-icon-", "flag-":
                                        if f.startswith(p):
                                            row["country"] = f[len(p) :]
                                            break

                        row["solving"], penalty = score.column.node.xpath(".//text()")
                        if not penalty.isdigit():
                            penalty = str(score.column.node.xpath(".//*[@title]/@title")[-1]).lower()

                            try:
                                data = yaml.safe_load(re.sub(r"\s*[,;]\s*", "\n", penalty))
                                if isinstance(data, dict):
                                    for key, value in data.items():
                                        row.setdefault(key, as_number(value))
                                else:
                                    match = re.search(r"\b[.0-9]+\b", penalty)
                                    if match:
                                        penalty = match.group(0)
                            except Exception as e:
                                LOG.warning(f"Failed to parse penalty = {penalty}: {e}")
                        row.setdefault("penalty", as_number(penalty))
                        has_penalty |= bool(penalty)

                        for field in v:
                            if "rating" in field.attrs.get("class", "").split():
                                cs = field.column.node.xpath(".//*/@class")
                                if cs:
                                    cs = cs[0].split()
                                    if "fa-angle-double-up" in cs or "font-green" in cs:
                                        row["rating_change"] = int(field.value)
                                        break
                                    if "fa-angle-double-down" in cs or "text-muted" in cs:
                                        row["rating_change"] = -int(field.value)
                                        break
                            trendup = has_mark(field, "trendup") or has_mark(field, "trending-up")
                            trenddown = has_mark(field, "trenddown") or has_mark(field, "trending-down")
                            if trendup or trenddown:
                                value = field.value.split()[-1]
                                if trendup:
                                    row["rating_change"] = int(value)
                                elif trenddown:
                                    row["rating_change"] = -int(value)
                                break
                    else:
                        letter = k.rsplit(" ", 1)[0].strip()
                        if letter not in problems_info:
                            problems_info[letter] = {"short": letter}
                        if (
                            len(letter) == 1
                            or re.match(r"^[A-Z][0-9]+$", letter)
                            or (
                                pind < len(contest_problems)
                                and (
                                    contest_problems[pind].get("name") == letter
                                    or contest_problems[pind].get("short") == letter
                                )
                            )
                        ):
                            is_first_ac = has_mark(v, "star")
                            is_accepted = has_mark(v, "check") or is_first_ac
                            is_hidden = has_mark(v, "question")
                            is_failed = has_mark(v, "cross")
                            if v.value or is_hidden or is_failed:
                                title = v.column.node.xpath(".//div[@title]/@title")
                                if title:
                                    title = title[0]
                                    if "," in title:
                                        variables = yaml.safe_load(re.sub(r",\s*", "\n", title.lower()))
                                        time = int(variables["minutes"])
                                        attempt = int(variables["rejections"]) + 1
                                    else:
                                        _, time, attempt = title.split()
                                        time = int(time)
                                        attempt = sum(map(int, re.findall(r"[0-9]+", attempt)))
                                else:
                                    time, attempt = None, None

                                p = problems.setdefault(letter, {})

                                divs = v.column.node.xpath('.//a[contains(@href,"submissions")]/div/text()')
                                if is_hidden:
                                    result = "?"
                                elif len(divs) == 2 and divs[0]:
                                    result = divs[0].strip()
                                    cs = v.column.node.xpath('.//a[contains(@href,"submissions")]/div/@class')
                                    if result != "0" and cs:
                                        cs = cs[0].split()
                                        if "font-orange" in cs:
                                            p["partial"] = True
                                    p["attempts"] = attempt
                                    if isinstance(row.get("penalty"), int):
                                        penalty = row["penalty"]
                                        row["penalty"] = f"{penalty // 60:02}:{penalty % 60:02}"
                                elif not is_accepted and v.value:
                                    score, *_ = v.value.split()
                                    result = int(score)
                                    p["partial"] = not bool(v.column.node.xpath('.//*[contains(@class,"font-green")]'))
                                    solved = row.setdefault("solved", {"solving": 0})
                                    if not p["partial"]:
                                        solved["solving"] += 1
                                    if attempt > 1:
                                        p["penalty"] = attempt - 1
                                elif attempt is not None:
                                    result = ("+" if attempt == 1 else f"+{attempt - 1}") if time else f"-{attempt}"
                                elif is_failed:
                                    result = 0
                                    p["binary"] = False
                                else:
                                    raise ExceptionParseStandings(f"Unknown result = {v.value}")
                                if time:
                                    time = f"{time // 60:02}:{time % 60:02}"
                                    p["time"] = time
                                p["result"] = result

                                hrefs = v.column.node.xpath('.//a[contains(@href,"submissions")]/@href')
                                if hrefs:
                                    url = urllib.parse.urljoin(next_url, hrefs[0])
                                    p["url"] = url
                                    if to_get_handle:
                                        urls.append((row["member"], url))
                                        to_get_handle = False

                                if is_first_ac:
                                    p["first_ac"] = True
                        pind += 1
                if not problems:
                    continue

                if isinstance(row["member"], list):
                    rows = []
                    members = row["member"]
                    for member in members:
                        r = deepcopy(row)
                        r["member"] = member
                        rows.append(r)

                else:
                    rows = [row]

                for row in rows:
                    handle = row["member"]
                    if users and handle not in users:
                        continue

                    stats = statistics.get(handle, {})
                    for f in "old_rating", "rating_change", "new_rating":
                        if f in stats and f not in row:
                            row[f] = stats[f]

                    results[handle] = row
            n_page += 1
            match = re.search(rf'<a[^>]*href="(?P<href>[^"]*standings[^"]*|\?[^"]*)"[^>]*>{n_page}</a>', page)
            next_url = urllib.parse.urljoin(next_url, match.group("href")) if match else None

        if not has_penalty:
            for r in results.values():
                r.pop("penalty", None)

        if urls:

            def fetch(info):
                member, url = info
                return member, REQ.get(url)

            with PoolExecutor(max_workers=20) as executor, tqdm.tqdm(total=len(urls), desc="handling") as pbar:
                for member, page in executor.map(fetch, urls):
                    t = parsed_table.ParsedTable(html=page)
                    t = next(iter(t))
                    handle = t["Author"].value
                    results[handle] = results.pop(member)
                    results[handle]["member"] = handle
                    pbar.update()

        problems = []
        for info, contest_info in zip(problems_info.values(), contest_problems):
            info.update(contest_info)
            problems.append(info)

        ret = {
            "url": standings_url,
            "problems": problems,
            "result": results,
            "writers": writers,
        }

        return ret

    @staticmethod
    def get_users_infos(users, resource, accounts, pbar=None):
        def fetch_ratings(user, account):
            if account.info.get("is_virtual"):
                return user, False, None
            try:
                page = REQ.get(f"https://toph.co/u/{user}/ratings")
            except FailOnGetResponse as e:
                if e.code == 404:
                    return user, None, None
                return user, False, None

            table = parsed_table.ParsedTable(
                html=page,
                xpath="//table[.//th[normalize-space()='Contest'] and .//th[normalize-space()='Rating']]//tr",
            )
            if not table.table:
                raise ExceptionParseAccounts("Missing ratings table on Toph profile")
            ratings = {}
            info = {}
            for url in etree.HTML(page).xpath("//link[@rel='canonical']/@href"):
                path = urllib.parse.urlparse(url).path
                match = re.fullmatch(r"/u/(?P<username>[^/]+)/ratings/?", path)
                if match and match.group("username").lower() == user.lower():
                    info["_canonical_key"] = match.group("username")
                    break
            for row in table:
                href = row["Contest"].column.node.xpath(".//a/@href")[0]
                key = href.rstrip("/").split("/")[-1]
                rating = int(row["Rating"].value)
                ratings[key] = {"new_rating": rating}
                info.setdefault("rating", rating)

            matches = re.finditer(
                r"""
                 <div[^>]*class="?value"?[^>]*>(?P<value>[^<]*)</div>[^<]*
                 <div[^>]*class="?title"?>(?P<key>[^<]*)</div>
            """,
                page,
                re.DOTALL | re.VERBOSE,
            )
            for match in matches:
                key = match.group("key").lower()
                value = match.group("value")
                info[key] = value

            matches = re.finditer(r'<div\s*class="?(?P<title>[a-z]+)"?\s*>(?P<value>[^<]*)</div>', page)
            for match in matches:
                key = match.group("title").strip()
                value = match.group("value").strip()
                if key in ("value", "title", "spacer") or not value:
                    continue
                info[key] = value

            return user, info, ratings

        with PoolExecutor(max_workers=8) as executor:
            for user, info, ratings in executor.map(fetch_ratings, users, accounts):
                if pbar:
                    pbar.update()
                if not info:
                    if info is None:
                        yield {"delete": True}
                    else:
                        yield {"skip": True, "delta": timedelta(days=365)}
                    continue
                ret = {
                    "info": info,
                    "contest_addition_update_params": {
                        "update": ratings,
                        "by": "key",
                    },
                }
                if canonical_key := info.pop("_canonical_key", None):
                    ret["canonical_key"] = canonical_key
                    if user != canonical_key:
                        ret["rename"] = canonical_key
                yield ret
