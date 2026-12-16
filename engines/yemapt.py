# VERSION: 1.0
# AUTHORS: mustangpt
"""qBittorrent Nova search engine for YemaPT."""

import gzip
import json
import os
import re
import sys
import tempfile
from email.utils import parsedate_to_datetime
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from typing import ClassVar
from urllib.parse import unquote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree as ET

from novaprinter import prettyPrinter

BASE = "https://www.yemapt.org"
DETAIL = BASE + "/#/torrent/detail/"
KEY_PATH = "/openApi/torrent/generateDownloadKey.json?id="
LIMIT = 100
MAX_BYTES = 32 * 1024 * 1024
ERRORS = (
    EOFError,
    ValueError,
    OSError,
    HTTPException,
    ET.ParseError,
    KeyError,
    TypeError,
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def authkey():
    key = os.getenv("YEMAPT_AUTHKEY", "").strip()
    if not key:
        config = Path(__file__).with_suffix(".json")
        key = json.loads(config.read_text(encoding="utf-8"))["authkey"]
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Missing API Auth Key")
    return key.strip()


def request(path, key=None):
    headers = {"User-Agent": "qBittorrent-YemaPT/1.0", "Accept-Encoding": "gzip"}
    if key:
        headers["Authorization"] = key
    req = Request(BASE + path, data=b"" if key else None, headers=headers)
    with build_opener(NoRedirect).open(req, timeout=20) as response:
        if response.headers.get("Content-Encoding") == "gzip":
            with gzip.GzipFile(fileobj=response) as stream:
                data = stream.read(MAX_BYTES + 1)
        else:
            data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Response exceeds size limit")
    return data


def results(query, category):
    params = {"t": "search", "q": query, "apikey": authkey(), "limit": LIMIT}
    if category:
        params["cat"] = category
    seen = set()
    for offset in range(0, 5 * LIMIT, LIMIT):
        params["offset"] = offset
        path = "/openApi/torznab/api?" + urlencode(params)
        try:
            data = request(path)
        except (IncompleteRead, EOFError):
            # Retry a truncated feed once. Never repeat a download or a token POST.
            data = request(path)
        feed = ET.fromstring(data)
        if feed.tag != "rss":
            raise ValueError("Invalid feed")
        items = feed.findall("./channel/item")
        before = len(seen)
        for item in items:
            attrs = {a.get("name"): a.get("value") for a in item.findall("{*}attr")}
            tid = attrs.get("torrentid") or item.findtext("comments", "").split("/")[-1]
            title = " ".join(item.findtext("title", "").replace("|", " ").split())
            if not title or not re.fullmatch("[1-9][0-9]*", tid) or tid in seen:
                continue
            seen.add(tid)
            try:
                pub_date = int(
                    parsedate_to_datetime(item.findtext("pubDate", "")).timestamp()
                )
            except (TypeError, ValueError, OverflowError):
                pub_date = -1
            yield {
                "name": title,
                "engine_url": BASE,
                "desc_link": DETAIL + tid,
                "link": BASE + KEY_PATH + tid,
                "pub_date": pub_date,
                "seeds": int(attrs.get("seeders", "-1")),
                "leech": int(attrs.get("leechers", "-1")),
                "size": attrs.get("size") or item.findtext("size", "-1"),
            }
        if len(items) < LIMIT or len(seen) == before:
            break


class yemapt:
    name = "YemaPT"
    url = BASE
    supported_categories: ClassVar[dict[str, str]] = {
        "all": "",
        "movies": "2000",
        "music": "3000",
        "software": "4000",
        "games": "4050",
        "tv": "5000",
        "anime": "5070",
        "books": "7000",
    }

    def search(self, what, cat="all"):
        try:
            for result in results(
                unquote(what), self.supported_categories[cat.lower()]
            ):
                prettyPrinter(result)
        except ERRORS:
            # Never surface a URL containing a credential in Nova's logs.
            print("YemaPT search failed. Check API Auth Key or quota.", file=sys.stderr)

    def download_torrent(self, download_url):
        if not re.fullmatch(re.escape(BASE + KEY_PATH) + "[1-9][0-9]*", download_url):
            return
        try:
            obj = json.loads(request(download_url[len(BASE) :], authkey()))
            if (
                not isinstance(obj, dict)
                or obj.get("success") is not True
                or not isinstance(obj.get("data"), str)
                or not obj["data"]
            ):
                return
            raw = request("/api/torrent/download1?" + urlencode({"token": obj["data"]}))
            if not (raw.startswith(b"d") and raw.endswith(b"e") and b"4:info" in raw):
                return
            with tempfile.NamedTemporaryFile(delete=False, suffix=".torrent") as out:
                out.write(raw)
            print(out.name, download_url)
        except ERRORS:
            print("YemaPT download failed.", file=sys.stderr)
