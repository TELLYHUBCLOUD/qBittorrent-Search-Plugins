#VERSION: 1.00
#AUTHORS: Sophist-UK

import json
import re
from helpers import download_file, retrieve_url
from novaprinter import prettyPrinter


class therarbg_api(object):
    url = 'https://therarbg.com'
    name='The RarBG API'

    supported_categories = {
        'all':      '',
        'anime':    'anime',
        'books':    'books',
        'games':    'games',
        'movies':   'movies',
        'music':    'music',
        'software': 'apps',
        'tv':       'tv',
    }

    # Get a free key at https://therarbg.com/developers/#keys
    # The key should be of the form 'trb_...'
    RARBG_API_KEY = 'YOUR_therarbg_API_KEY'

    def download_torrent(self, info):
        print(download_file(info))

    def search(self, what, cat='all'):
        keywords = what.replace('&', '+').replace('?', '+').replace('%20', '+')
        keywords = re.sub(r'\s+', ' ', keywords).strip()

        cat = self.supported_categories[cat.lower()]
        cat = '&category='+cat if cat else ''

        api = '&apikey='+self.RARBG_API_KEY if self.RARBG_API_KEY.startswith('trb_') else ''

        page = 1

        while True:
            api_url = '{}/api/v1/search?clean=1&sort=seeders&limit=50&page={}{}{}&q={}'.format(
                self.url, page, api, cat, keywords.replace(' ', '+')
             )
            try:
                response = retrieve_url(api_url)
                data = json.loads(response)
            except Exception:
                break

            torrents = data.get('results', [])
            if not torrents:
                break

            for torrent in torrents:
                link = torrent.get('magnet')
                if not link:
                    continue
                result = {
                    'link':       link,
                    'name':       torrent.get('name', 'Unknown'),
                    'size':       self._format_size(torrent.get('size', -1)),
                    'seeds':      int(torrent.get('seeders', 0)),
                    'leech':      int(torrent.get('leechers', 0)),
                    'engine_url': self.url,
                    'desc_link':  torrent.get('url', self.url),
                    'pub_date':   torrent.get('added', ''),
                }
                prettyPrinter(result)

            if len(torrents) < 50:
                break
            page += 1

    def _format_size(self, size_bytes):
        try:
            size_bytes = int(size_bytes)
        except (TypeError, ValueError):
            return '-1'
        if size_bytes < 0:
            return '-1'
        elif size_bytes < 1024 ** 2:
            return '{:.1f} KB'.format(size_bytes / 1024)
        elif size_bytes < 1024 ** 3:
            return '{:.1f} MB'.format(size_bytes / (1024 ** 2))
        else:
            return '{:.2f} GB'.format(size_bytes / (1024 ** 3))
