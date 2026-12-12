#!/usr/bin/env python

import bisect
import json
import os
import re
import zlib
from base64 import b64decode, b64encode
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor as PoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from functools import partial
from math import isclose
from pprint import pprint
from statistics import mean
from urllib.parse import urljoin

import pytz
from django.core.cache import cache
from django.utils.html import format_html, format_html_join
from django.utils.timezone import now

from clist.templatetags.extras import md_escape
from logify import live as tqdm
from ranking.management.modules.common import REQ, BaseModule
from ranking.management.modules.excepts import ExceptionParseStandings, FailOnGetResponse
from utils.ratelimiter import RateLimiter

LEAGUE_ICONS = {
    "wood": "🪵",
    "bronze": "🥉",
    "silver": "🥈",
    "gold": "🥇",
    "legend": "👑",
}


def league_message(league):
    icon = LEAGUE_ICONS.get(league.split()[0].lower(), "")
    return f"{icon}`{md_escape(league)}`"


class Statistic(BaseModule):
    def get_standings(self, users=None, statistics=None, **kwargs):
        page = REQ.get(
            self.host + "services/Challenge/findWorldCupByPublicId",
            post=f'["{self.key}"]',
            content_type="application/json",
        )
        data = json.loads(page)
        challenge = data.get("challenge", {})
        clash_hubs = challenge.get("clashHubs")
        is_clash = bool(clash_hubs)
        escape_url = challenge.get("externalUrl", "")
        is_escape = "://escape." in escape_url
        is_battle = challenge.get("type") == "BATTLE"

        selected_users = list(map(str, users)) if users is not None else None
        requested_users = set(selected_users) if selected_users is not None else None
        target_users = None
        if requested_users and not is_clash and not is_escape:
            accounts = {
                str(account.key): account for account in self.resource.account_set.filter(key__in=requested_users)
            }
            users_with_public_handles = []
            seen_public_handles = set()
            for user in selected_users:
                account = accounts.get(user)
                public_handle = account.info.get("profile_url", {}).get("public_handle") if account else None
                if not public_handle:
                    break
                if public_handle not in seen_public_handles:
                    users_with_public_handles.append((user, public_handle))
                    seen_public_handles.add(public_handle)
            else:
                target_users = users_with_public_handles

        @RateLimiter(max_calls=10, period=1)
        def get_leaderboard(url, column="", value="", limit=None, public_handle=None):
            active = "true" if column else "false"
            filt = f'{{"active":{active},"column":"{column}","filter":"{value}"}}'
            if is_clash:
                post = f'[1,{filt},null,true,"global",{clash_hubs[0]["clashHubId"]}]'
            elif is_escape:
                handle = escape_url.split("/")[-1]
                post = (
                    '{"operationName":"GeneralLeaderboard","variables":{"handle":"'
                    + handle
                    + '","limit":'
                    + str(limit)
                    + ',"fromEventStart":true},"query":"query GeneralLeaderboard($handle: '
                    "String!, $groupIds: [String!], $fromEventStart: Boolean, $search: "
                    "String, $limit: Int) { liveEventLeaderboard( eventHandle: $handle "
                    "groupIds: $groupIds fromEventStart: $fromEventStart search: $search "
                    "limit: $limit ) { totalCount teams { id group { id name } rank "
                    "timeSinceEventStart gameSession { id status previousElapsedTime "
                    "timePenalty hints { category unlocked total } players(type: Player) "
                    "{ id creationTime type alive user { id nickname avatar type company "
                    '{ id region } } } checkpoints { id completed } } teamName } } } "}'
                )
            else:
                public_handle_value = f'"{public_handle}"' if public_handle else "null"
                post = f'["{self.key}",{public_handle_value},"global",{filt}]'
            page = REQ.get(url, post=post, content_type="application/json")
            data = json.loads(page)
            return data

        if is_clash:
            url = self.host + "services/Leaderboards/getClashLeaderboard"
        elif is_escape:
            url = urljoin(escape_url, "/graphql")
        else:
            url = self.host + "services/Leaderboards/getFilteredChallengeLeaderboard"

        initial_public_handle = target_users[0][1] if target_users else None
        data = get_leaderboard(url, limit=1, public_handle=initial_public_handle)

        standings_url = os.path.join(self.url, "leaderboard")

        countries = None
        leagues_names = None
        page = REQ.get(standings_url)
        matches = re.finditer(r'<script[^>]*src="(?P<js>[^"]*static[^"]*\.codingame[^"]*\.js)"[^>]*>', page)
        for match in matches:
            page = REQ.get(match.group("js"), detect_charsets=None)
            if countries is None:
                m = re.search(r'const t={EN:(?P<countries>\[{id:"[^"]*",name:"[^"]*"},.*?}]),[A-Z]{2}:', page)
                if m:
                    countries = m.group("countries")
                    countries = countries.replace("id:", '"id":')
                    countries = countries.replace("name:", '"name":')
                    countries = json.loads(countries)
                    countries = [c["id"] for c in countries]
            if leagues_names is None and (m := re.search(r'"league":(?P<array>{"league":.*?})[^"]', page)):
                leagues = json.loads(m.group("array"))
                leagues.pop("league", None)
                leagues_names = [league.split()[0].title() for league in leagues.values()]
            if countries is not None and leagues_names is not None:
                break

        if countries is None:
            raise ExceptionParseStandings("not found countries")

        def get_league_index(league):
            index = league["divisionCount"] - league["divisionIndex"] - 1 + league.get("divisionOffset", 0)
            return index

        def get_league_name(league):
            nonlocal leagues_names
            if leagues_names is None:
                raise ExceptionParseStandings("not found leagues_names")
            index = get_league_index(league)
            number = index - len(leagues_names) + 2
            return f"{leagues_names[-1]} {number}" if number >= 1 else leagues_names[index]

        leagues = data.get("leagues")
        if leagues:
            leagues = [get_league_name(league) for league in reversed(leagues.values())]

        languages = list(data.get("programmingLanguages", {}).keys())

        grouped_team = False
        opening = {}
        percentages = []
        has_codinpoints = False
        now_timestamp = int(now().timestamp())
        with PoolExecutor(max_workers=8) as executor:
            hidden_fields = {"league_index", "agent_id", "rank"}
            hidden_scoring_fields = ["_league_index", "_solving"]
            progress_fields = ["_agent_id", "_league", "_best_place"]
            result = {}
            has_percentage = False

            def process_data(data):
                nonlocal hidden_fields
                nonlocal result
                nonlocal opening
                nonlocal has_codinpoints
                nonlocal has_percentage
                n_rows = 0
                for row in data["users"]:
                    n_rows += 1
                    if "codingamer" not in row:
                        continue
                    info = row.pop("codingamer")
                    public_handle = info.pop("publicHandle")
                    row.update(info)
                    row.pop("testSessionHandle", None)

                    info["profile_url"] = {"public_handle": public_handle}
                    handle = str(info.pop("userId"))
                    if requested_users and handle not in requested_users:
                        continue
                    if handle in result:
                        continue
                    r = result.setdefault(handle, OrderedDict())
                    r["member"] = handle
                    r["rank"] = row.pop("rank")
                    r["info"] = info

                    if "league" in row:
                        league = row.pop("league")
                        r["league_index"] = get_league_index(league)
                        r["league"] = get_league_name(league)
                        r["league_rank"] = row.pop("localRank")

                        if "openingDate" in league:
                            league_name = leagues_names[league["openingLeaguesCount"] - 1]
                            opening[league_name] = {
                                "title": f"Presumably the opening of the {league_name.title()} League",
                                "date": league["openingDate"] / 1000,
                            }

                    for field, out in (
                        ("score", "solving"),
                        ("criteriaScore", "solving"),
                        ("programmingLanguage", "language"),
                        ("clashes_count", "clashes_count"),
                        ("pseudo", "name"),
                        ("countryId", "country"),
                        ("agentId", "agent_id"),
                    ):
                        if field in row:
                            r[out] = row.pop(field)

                    if "updateTime" in row:
                        row["update_time"] = row.pop("updateTime") / 1000
                    if "creationTime" in row:
                        row["submit_time"] = row.pop("creationTime") / 1000
                    if "duration" in row:
                        row["duration"] = self.to_time(row["duration"] / 1000, 3)

                    row.pop("avatar", None)
                    for k, v in row.items():
                        if k not in r:
                            r[k] = v
                            hidden_fields.add(k)

                    stat = (statistics or {}).get(handle)
                    if stat:
                        for field in ["codinpoints", "_score_history", *progress_fields, *hidden_scoring_fields]:
                            if field in stat and field not in r:
                                r[field] = stat[field]

                    if "percentage" in r:
                        r["percentage"] = min(r["percentage"], 100)
                        if requested_users is None:
                            percentages.append(r["percentage"])
                        if is_battle and r["percentage"] < 100:
                            r["_score_percentage"] = {
                                "percent": r["percentage"] / 100,
                                "score": r["solving"],
                            }
                            if r.get("league_index") == r.get("_league_index") and "_solving" in r:
                                r["_score_percentage"]["delta_score"] = r["solving"] - r["_solving"]
                                r["solving"] = r["_solving"]
                            has_percentage = True

                    has_codinpoints |= bool(row.get("codinpoints"))
                return n_rows

            def process_escape_data(data):
                nonlocal result
                nonlocal hidden_fields

                game_session = data.pop("gameSession")
                for k, v in game_session.items():
                    if k not in data:
                        data[k] = v

                row = defaultdict()

                players = data.pop("players")
                row["place"] = data.pop("rank")
                row["name"] = data.pop("teamName")
                row["team_id"] = data.pop("id")
                score = data.pop("timeSinceEventStart")
                row["solving"] = score
                row["time"] = self.to_time(score // 1000, 3)

                for k, v in data.items():
                    if k not in row:
                        row[k] = v
                        hidden_fields.add(k)

                row["_members"] = [{"name": p["user"]["nickname"]} for p in players]

                for member in row["_members"]:
                    r = deepcopy(row)
                    handle = member["name"]
                    r["member"] = handle
                    result[handle] = r

            def search_user(handle):
                data = REQ.get(
                    self.host + "/services/search/search",
                    post=f'["{handle}", "en", "USER"]',
                    content_type="application/json",
                    return_json=True,
                )
                for rec in data:
                    if rec["name"] == handle and rec["type"] == "USER":
                        break
                else:
                    return None

                public_handle = rec["id"]
                data = REQ.get(
                    self.host + "/services/CodinGamer/findCodingamePointsStatsByHandle",
                    post=f'["{public_handle}"]',
                    content_type="application/json",
                    return_json=True,
                )

                result[handle].setdefault("info", {})["profile_url"] = {"public_handle": public_handle, "name": handle}

                return str(data["codingamer"]["userId"])

            if is_escape:
                limit = min(500, data["data"]["liveEventLeaderboard"]["totalCount"])
                data = get_leaderboard(url, limit=limit)
                data = data["data"]["liveEventLeaderboard"]
                for team in data["teams"]:
                    process_escape_data(team)

                names_mapping = {}
                if statistics is not None:
                    for row in statistics.values():
                        for member in row["_members"]:
                            if "account" in member:
                                names_mapping[member["name"]] = member["account"]

                names = [name for name in result if name not in names_mapping]

                names_mapping.update(dict(self.resource.account_set.filter(name__in=names).values_list("name", "key")))

                names = [name for name in names if name not in names_mapping]

                for name, key in tqdm.tqdm(
                    zip(names, executor.map(search_user, names)),
                    total=len(names),
                    desc="search names",
                ):
                    if key is None:
                        continue
                    names_mapping[name] = key

                result = {names_mapping[k]: v for k, v in result.items() if k in names_mapping}
                for row in result.values():
                    row["member"] = names_mapping[row["member"]]
                    for member in row["_members"]:
                        if member["name"] in names_mapping:
                            member["account"] = names_mapping[member["name"]]
                grouped_team = True
            else:
                process_data(data)

                if target_users:
                    remaining_users = target_users[1:]
                    for user, public_handle in tqdm.tqdm(
                        remaining_users,
                        total=len(remaining_users),
                        desc="users",
                    ):
                        if user not in result:
                            process_data(get_leaderboard(url, public_handle=public_handle))
                elif len(data["users"]) >= 1000:
                    leagues_ = [league.lower().replace(" ", "") for league in leagues]
                    fetch_data = partial(get_leaderboard, url, "LEAGUE")
                    n_rows = []
                    for data in tqdm.tqdm(executor.map(fetch_data, leagues_), total=len(leagues_), desc="leagues"):
                        n_rows.append(process_data(data))

                    if not n_rows or max(n_rows) >= 1000:
                        fetch_data = partial(get_leaderboard, url, "LANGUAGE")
                        for data in tqdm.tqdm(
                            executor.map(fetch_data, languages), total=len(languages), desc="languages"
                        ):
                            process_data(data)

                        fetch_data = partial(get_leaderboard, url, "COUNTRY")
                        for data in tqdm.tqdm(
                            executor.map(fetch_data, countries), total=len(countries), desc="countries"
                        ):
                            process_data(data)

                scores = defaultdict(list)
                if has_percentage and requested_users is None:
                    for r in result.values():
                        r["order"] = (r.get("league_index", float("inf")), -r["solving"])
                    last_rank = None
                    last_order = None
                    for rank, r in enumerate(sorted(result.values(), key=lambda r: r["order"]), start=1):
                        scores[r.get("league_index")].append(r["solving"])
                        order = r.pop("order")
                        if order != last_order:
                            last_rank = rank
                            last_order = order
                        r["place"] = last_rank
                    for league_scores in scores.values():
                        league_scores.reverse()
                else:
                    for r in result.values():
                        r["place"] = r.pop("rank")

                for r in result.values():
                    if "percentage" not in r:
                        continue
                    if r["percentage"] < 100:
                        if (score_percentage := r.get("_score_percentage")) and (
                            league_scores := scores.get(r.get("league_index"))
                        ):
                            right_idx = bisect.bisect_right(league_scores, score_percentage["score"])
                            percentage_place = len(league_scores) - right_idx + 1
                            score_percentage["rank"] = percentage_place
                            score_percentage["delta_rank"] = r["place"] - percentage_place
                        continue

                    for hidden_field in hidden_scoring_fields:
                        field = hidden_field.lstrip("_")
                        if field in r:
                            r[hidden_field] = r[field]
                        else:
                            r.pop(hidden_field, None)

                    if requested_users is not None:
                        continue

                    place = r["place"]
                    league = r.get("league")
                    previous_league = r.get("_league")
                    previous_best_place = r.get("_best_place")
                    agent_updated = r.get("agent_id") != r.get("_agent_id")
                    league_changed = league != previous_league

                    if previous_best_place is not None:
                        if league_changed and league and previous_league:
                            message = (
                                f"{{account}} moved to {league_message(league)} league"
                                f" from {league_message(previous_league)}, place `{place}`"
                            )
                            r.setdefault("_subscription_messages", []).append({
                                "type": "league_change",
                                "message": message,
                            })
                        elif not league_changed and agent_updated and place < previous_best_place:
                            in_league = f" in {league_message(league)} league" if league else ""
                            message = f"{{account}} improved place `{previous_best_place}` → `{place}`{in_league}"
                            r.setdefault("_subscription_messages", []).append({
                                "type": "best_place",
                                "message": message,
                            })
                    elif statistics and (
                        r["member"] not in statistics
                        or (statistics[r["member"]].get("percentage", 100) < 100 and not r.get("_score_history"))
                    ):
                        in_league = f" in {league_message(league)} league" if league else ""
                        message = f"{{account}} entered the leaderboard, place `{place}`{in_league}"
                        r.setdefault("_subscription_messages", []).append({
                            "type": "first_submission",
                            "message": message,
                        })

                    if previous_best_place is None or league_changed:
                        r["_best_place"] = place
                    elif agent_updated:
                        r["_best_place"] = min(previous_best_place, place)
                    r["_league"] = league
                    if "agent_id" in r:
                        r["_agent_id"] = r["agent_id"]
                    else:
                        r.pop("_agent_id", None)

                    score_history = r.setdefault("_score_history", [])
                    if (
                        not agent_updated
                        and score_history
                        and score_history[-1]["score"] == r["solving"]
                        and score_history[-1]["rank"] == r["place"]
                        and score_history[-1]["timestamp"] > self.end_time.timestamp()
                    ):
                        continue

                    score_history.append({
                        "timestamp": now_timestamp,
                        "score": r["solving"],
                        "rank": r["place"],
                        **({"league": r["league"]} if "league" in r else {}),
                        **({"updated": True} if agent_updated else {}),
                    })

        fixed_fields = [
            ("league", "league"),
            ("league_rank", "league_rank"),
            ("language", "language"),
            ("clashes_count", "clashes_count"),
            ("duration", "duration"),
        ]

        if self.end_time > now():
            hidden_fields.discard("submit_time")
            fixed_fields.append(("submit_time", "submit_time"))
        if self.end_time > now() or not has_codinpoints:
            hidden_fields.add("codinpoints")
        hidden_fields = list(hidden_fields)

        standings = {
            "url": standings_url,
            "result": result,
            "fields_types": {"update_time": ["timestamp"], "submit_time": ["timestamp"]},
            "fields_values": {},
            "hidden_fields": hidden_fields,
            "info_fields": ["leagues", "_challenge", "_has_versus", "_opening"],
            "leagues": leagues,
            "_challenge": challenge,
            "_opening": sorted(opening.values(), key=lambda o: o["date"]),
            "options": {
                "fixed_fields": fixed_fields,
            },
            "grouped_team": grouped_team,
            "is_rated": False,
        }

        if self.end_time < now():
            standings["options"]["medals"] = [
                {"name": "gold", "count": 1},
                {"name": "silver", "count": 1},
                {"name": "bronze", "count": 1},
            ]

        if percentages and self.end_time < now() < self.end_time + timedelta(days=1):
            percentage = mean(percentages)
            if not isclose(percentage, 100):
                standings["fields_values"]["percentage"] = round(percentage, 2)
                standings["timing_statistic_delta"] = timedelta(minutes=30)
                standings["options"].pop("medals", None)

        if is_battle:
            standings["_has_versus"] = {"enable": True}

        return standings

    def get_users_infos(users, resource=None, accounts=None, pbar=None):
        def fetch_ratings(user, account):
            handle = account.info.get("profile_url", {}).get("public_handle")
            if not handle:
                return user, False, None

            try:
                url = urljoin(resource.profile_url, "/services/CodinGamer/findCodingamePointsStatsByHandle")
                points_stats = json.loads(REQ.get(url, post=f'["{handle}"]', content_type="application/json"))

                url = urljoin(resource.profile_url, "/services/CodinGamer/getMyConsoleInformation")
                infos = json.loads(REQ.get(url, post=f'["{user}"]', content_type="application/json"))
            except FailOnGetResponse as e:
                if e.code == 404:
                    return user, None, None
                return user, False, None

            for history_field in "rankHistorics", "rankHistory":
                hist = points_stats["codingamePointsRankingDto"].pop(history_field, None)
                if hist:
                    break
            info = points_stats.pop("codingamer")
            info.setdefault("points", {}).update(points_stats.pop("codingamePointsRankingDto"))
            info.update({k: v for k, v in points_stats.items() if not isinstance(v, list)})

            if "pseudo" in info:
                info["name"] = info["pseudo"]

            if hist:
                dates = [h["date"] for h in hist]
                rating_data = []
                prev_rating = None
                n_bins = resource.info["ratings"]["chartjs"]["n_bins"]
                size = max(len(dates) // n_bins, 1)
                for offset in range(0, len(dates), size):
                    chunk = list(range(offset, min(len(dates), offset + size)))
                    ratings = [hist[idx].get("points", 0) for idx in chunk]
                    # new_rating = round(sum(ratings) / len(ratings), 2)
                    new_rating = ratings[-1]
                    st = chunk[0]
                    fn = chunk[-1]
                    r = {
                        "timestamp": dates[fn],
                        "new_rating": new_rating,
                        "name": (f"{st + 1}" if st == fn else f"{st + 1}-{fn + 1}") + f" of {len(dates)}",
                        "rank_rating": hist[fn]["rank"],
                        "place": f"{hist[fn]['rank']:,}",
                        "total": f"{hist[fn]['total']:,}",
                    }
                    if prev_rating is not None:
                        r["rating_change"] = round(new_rating - prev_rating, 2)
                    prev_rating = new_rating
                    rating_data.append(r)

                rating_data_str = json.dumps(rating_data)
                rating_data_zip = zlib.compress(rating_data_str.encode("utf-8"))
                rating_data_b64 = b64encode(rating_data_zip).decode("ascii")
                info["_rating_data"] = rating_data_b64

                if rating_data:
                    info.update({
                        "rating": rating_data[-1]["new_rating"],
                        "rank_rating": rating_data[-1]["rank_rating"],
                    })

            ratings = {}
            challenges = infos.get("challenges", [])
            for challenge in challenges:
                rating = ratings.setdefault(challenge["publicId"], {})
                rating["codinpoints"] = challenge["points"]
            return user, info, ratings

        with PoolExecutor(max_workers=8) as executor:
            for user, info, ratings in executor.map(fetch_ratings, users, accounts):
                if pbar:
                    pbar.update()
                if not info:
                    if info is None:
                        yield {"delete": True}
                    else:
                        yield {"skip": True}
                    continue
                ret = {
                    "info": info,
                    "contest_addition_update_params": {
                        "update": ratings,
                        "by": "key",
                        "clear_rating_change": True,
                    },
                }
                if info.get("userId") is not None:
                    ret["canonical_key"] = str(info["userId"])
                    if user != ret["canonical_key"]:
                        ret["rename"] = ret["canonical_key"]
                yield ret

    def get_versus(self, statistic, use_cache=True):
        agent_id = statistic.addition.get("agent_id")
        user_id = statistic.addition.get("user_id")
        if user_id is None:
            return False, "Missing CodinGame user ID"

        if use_cache:
            cache_key = f"codingame__versus_data_v2__{statistic.pk}"
            if cache_key in cache:
                return True, cache.get(cache_key)

        url = self.host + "services/gamesPlayersRanking/findLastBattlesByAgentId"
        data = json.loads(REQ.get(url, post=f"[{agent_id}, null]", content_type="application/json"))
        if not data:
            url = self.host + "services/Leaderboards/getCodinGamerChallengeRanking"
            data = json.loads(REQ.get(url, post=f'[{user_id},"{self.key}",null]', content_type="application/json"))
            agent_id = data["agentId"]
            try:
                url = self.host + "services/gamesPlayersRanking/findLastBattlesByAgentId"
                data = json.loads(REQ.get(url, post=f"[{agent_id}, null]", content_type="application/json"))
            except FailOnGetResponse as e:
                return False, str(e)
        if not data:
            return False, "Not found versus data"

        stats = {}
        my = stats.setdefault(str(user_id), defaultdict(int))
        for gidx, game in zip(reversed(range(len(data))), data):
            if not game.get("done"):
                continue
            for me in game["players"]:
                if me.get("userId") != user_id:
                    continue
                players = sorted(game["players"], key=lambda p: p["position"])
                for opponent in game["players"]:
                    opponent_id = opponent.get("userId")
                    if opponent_id == user_id:
                        continue

                    players_info = []
                    for player in players:
                        player_info = format_html("{}#{}", player.get("nickname") or "?", player["position"] + 1)
                        if player is me:
                            player_info = format_html("<strong>{}</strong>", player_info)
                        elif player is not opponent:
                            player_info = format_html('<small class="text-muted">{}</small>', player_info)
                        players_info.append(player_info)

                    game_info = {
                        "url": self.host + f"/replay/{game['gameId']}",
                        "index": gidx + 1,
                        "game_id": game["gameId"],
                        "players": format_html_join(" vs ", "{}", ((player,) for player in players_info)),
                    }

                    if me["position"] == opponent["position"]:
                        result = "draw"
                    else:
                        result = "win" if me["position"] < opponent["position"] else "lose"
                    game_info["result"] = result
                    rows = [my]
                    if opponent_id is not None:
                        rows.append(stats.setdefault(str(opponent_id), defaultdict(int)))
                    for row in rows:
                        row["total"] += 1
                        row[result] += 1
                        row.setdefault("games", []).append(game_info)
        cache_time_seconds = 300
        results = {
            "stats": stats,
            "games": {
                "fields": ["index", "players", "game_id"],
            },
            "cache_time": (now() + timedelta(seconds=cache_time_seconds)).timestamp(),
        }
        if use_cache:
            cache.set(cache_key, results, timeout=cache_time_seconds)
        return True, results

    @staticmethod
    def get_rating_history(rating_data, stat, resource, date_from=None, date_to=None):
        rating_data_zip = b64decode(rating_data.encode("ascii"))
        rating_data_str = zlib.decompress(rating_data_zip).decode("utf-8")
        rating_data = json.loads(rating_data_str)

        ret = []
        for data in rating_data:
            data["date"] = datetime.utcnow().fromtimestamp(data["timestamp"] / 1000).replace(tzinfo=pytz.utc)
            data["date_format"] = "%b %-d, %Y"
            ret.append(data)
        return ret


def run(*args):
    from clist.models import Contest
    from ranking.models import Statistics

    contest = Contest.objects.get(key="spring-challenge-2021")
    qs = Statistics.objects.filter(contest=contest, account__name="aropan").order_by("place_as_int")
    for statistic in qs:
        status, data = Statistic(contest=contest).get_versus(statistic, use_cache=False)
        if status:
            pprint(data.pop("stats", None))
        pprint(data)
