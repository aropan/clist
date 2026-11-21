#!/usr/bin/env python3


import logging
import random
import re
from collections import defaultdict
from io import StringIO
from itertools import islice
from os import getenv
from urllib.error import HTTPError
from urllib.request import Request

from requests.models import Response
from requests.structures import CaseInsensitiveDict
from requests.utils import default_headers, get_encoding_from_headers

from utils.http_limits import RequestBudget, build_bounded_opener, open_response, read_body
from utils.parsed_table import ParsedTable

_MAX_SOURCE_BYTES = 4 * 1024**2


def _load_source(url):
    headers = default_headers()
    headers["Accept-Encoding"] = "gzip, deflate, br"
    opener = build_bounded_opener()
    budget = RequestBudget(timeout=30, wire_bytes=_MAX_SOURCE_BYTES, body_bytes=_MAX_SOURCE_BYTES)
    with open_response(opener, Request(url, headers=dict(headers)), budget, timeout=10) as response:
        if isinstance(response, HTTPError):
            raise response
        result = Response()
        result._content = read_body(response, budget)
        result.headers = CaseInsensitiveDict(response.headers)
        result.encoding = get_encoding_from_headers(result.headers)
        return result


class Proxy(dict):
    def __init__(self, **kwargs):
        proxy = kwargs.pop("proxy")
        super().__init__(**kwargs)
        self["addr"], self["port"] = proxy.split(":")

    def __getattr__(self, key):
        return self[key]


class ProxyList:
    MAX_SOURCE_ENTRIES = 20_000

    @staticmethod
    def is_proxy(proxy):
        return re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", proxy)

    @staticmethod
    def _get_proxy_from_html():
        urls = [
            "https://free-proxy-list.net",
            "https://sslproxies.org",
            # 'https://www.proxynova.com/proxy-server-list/',
            # 'https://proxydb.net/?protocol=https',
            # 'https://spys.one/en/free-proxy-list/',
        ]
        for url in urls:
            source = url.split("/")[2]
            try:
                response = _load_source(url)
                table = ParsedTable(
                    response.content,
                    xpath="(//table[.//th[normalize-space()='IP Address' or normalize-space()='IP:Port']])[1]//tr",
                    header_mapping={"IP Address": "ip", "IP:Port": "proxy"},
                )
                for row in islice(table, ProxyList.MAX_SOURCE_ENTRIES):
                    row = {k.lower(): v.value for k, v in row.items()}
                    if "https" in row:
                        is_https = row["https"].lower() in {"true", "1", "t", "y", "yes"}
                    elif "type" in row:
                        is_https = row["type"].lower() == "https"
                    else:
                        raise ValueError(f"Unknown proxy type in {row}")
                    if is_https:
                        proxy = row.get("proxy") or f"{row['ip']}:{row['port']}"
                        yield Proxy(proxy=proxy, source=source)
            except Exception as e:
                logging.warning(f"Failed to get proxies from {url}: {e}")

    @staticmethod
    def _get_proxy_from_json():
        urls = [
            (
                "https://api.proxyscrape.com/v3/free-proxy-list/get?request=displayproxies&protocol=https&proxy_format=ipport&format=json&limit=500",
                "proxies",
            ),
            (
                "https://proxylist.geonode.com/api/proxy-list?limit=500&page=1&sort_by=lastChecked&sort_type=desc&protocols=http,https",
                "data",
            ),
        ]
        for url, key in urls:
            source = url.split("/")[2]
            try:
                table = _load_source(url).json()[key]
                for row in islice(table, ProxyList.MAX_SOURCE_ENTRIES):
                    yield Proxy(proxy=f"{row['ip']}:{row['port']}", source=source)
            except Exception as e:
                logging.warning(f"Failed to get proxies from {url}: {e}")

    @staticmethod
    def _get_proxy_from_text():
        urls = [
            "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
            "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
        ]
        for url in urls:
            source = "/".join(url.split("/")[3:5])
            try:
                response = _load_source(url)
                addresses = filter(ProxyList.is_proxy, map(str.strip, StringIO(response.text)))
                for address in islice(addresses, ProxyList.MAX_SOURCE_ENTRIES):
                    yield Proxy(proxy=address, source=source)
            except Exception as e:
                logging.warning(f"Failed to get proxies from {url}: {e}")

    @staticmethod
    def get():
        proxy = getenv("REQUESTER_PROXY")
        if proxy and ":" in proxy:
            return [Proxy(proxy=proxy, source="env")]

        logging.info("Getting proxy list...")
        proxies = []
        proxies.extend(ProxyList._get_proxy_from_html())
        proxies.extend(ProxyList._get_proxy_from_json())
        proxies.extend(ProxyList._get_proxy_from_text())
        random.shuffle(proxies)

        sources = defaultdict(int)
        skipped = defaultdict(int)
        ret = []
        for proxy in proxies:
            if sources[proxy.source] < 50:
                sources[proxy.source] += 1
                ret.append(proxy)
            else:
                skipped[proxy.source] += 1
        logging.info(f"Got {len(proxies)} proxies: {sources}, skipped: {skipped}")
        return ret
