# VERSION: 1.1
# AUTHORS: RepackDeck (https://repackdeck.com)
# LICENSE: MIT
# DESCRIPTION: Official RepackDeck lossless PC game catalog search plugin for qBittorrent.
#              Queries RepackDeck's public JSON API and resolves verified magnet links on download.

import json
import re
import urllib.parse
import urllib.request

try:
    from novaprinter import prettyPrinter
except ImportError:
    def prettyPrinter(dictionary):
        print(dictionary)


_USER_AGENT = "RepackDeck-qBittorrent-Plugin/1.1 (+https://repackdeck.com/en/embed)"
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:/\s*\d+(?:\.\d+)?\s*)?(TB|GB|MB|KB)\b", re.IGNORECASE)
_SLUG_RE = re.compile(r"/game/([^/?#]+)")


def _extract_size(text):
    if not text:
        return "-1"
    match = _SIZE_RE.search(str(text))
    if not match:
        return "-1"
    return f"{match.group(1)} {match.group(2).upper()}"


def _fetch_json(url, timeout=15):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class repackdeck(object):
    url = "https://repackdeck.com"
    name = "RepackDeck"
    supported_categories = {
        "all": "all",
        "games": "games",
    }

    def download_torrent(self, info):
        match = _SLUG_RE.search(info or "")
        if not match:
            return
        slug = urllib.parse.unquote(match.group(1)).strip()
        if not slug:
            return
        api_url = f"{self.url}/api/game?slug={urllib.parse.quote(slug, safe='')}"
        try:
            data = _fetch_json(api_url, timeout=15)
        except Exception:
            return

        magnets = data.get("magnet_urls") or []
        for entry in magnets:
            magnet = entry.get("url") if isinstance(entry, dict) else entry
            if isinstance(magnet, str) and magnet.startswith("magnet:"):
                print(f"{magnet.strip()} {info}")
                return

    def search(self, what, cat="all"):
        raw_query = urllib.parse.unquote_plus((what or "").strip())
        if not raw_query:
            return
        api_url = f"{self.url}/api/suggest?q={urllib.parse.quote_plus(raw_query)}&limit=30"
        try:
            data = _fetch_json(api_url, timeout=15)
        except Exception:
            return

        results = []
        if isinstance(data, list) and len(data) >= 4:
            titles = data[1] if isinstance(data[1], list) else []
            descs = data[2] if isinstance(data[2], list) else []
            urls = data[3] if isinstance(data[3], list) else []
            for idx, page_url in enumerate(urls):
                if not isinstance(page_url, str) or "/game/" not in page_url:
                    continue
                title = str(titles[idx]).strip() if idx < len(titles) else ""
                desc = str(descs[idx]).strip() if idx < len(descs) else ""
                if title:
                    results.append((title, _extract_size(desc), page_url.strip()))
        elif isinstance(data, dict):
            for g in data.get("games") or data.get("items") or []:
                slug = (g.get("slug") or "").strip()
                title = (g.get("title") or slug).strip()
                if not slug or not title:
                    continue
                size_label = _extract_size(g.get("size") or "")
                results.append((title, size_label, f"{self.url}/en/game/{slug}"))

        for title, size_label, page_url in results:
            clean_url = page_url.replace("|", "")
            prettyPrinter(
                {
                    "link": clean_url,
                    "name": f"{title} [Lossless PC Repack]",
                    "size": size_label,
                    "seeds": -1,
                    "leech": -1,
                    "engine_url": self.url,
                    "desc_link": clean_url,
                }
            )
