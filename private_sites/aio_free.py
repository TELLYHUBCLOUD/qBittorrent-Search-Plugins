#VERSION: 1.3.0
#NAME: AiO-Free
#DESCRIPTION: Standalone free torrent search across 75 public trackers, deduplicated
#AUTHOR: Alexey Efimov
import base64
import hashlib
import hmac
import http.client
import http.cookiejar
import ipaddress
import os
import queue
import random
import re
import signal
import socket
import ssl
import string
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import json
from datetime import datetime as _dt
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import quote, unquote, parse_qs as _pqs, urlparse as _up

sys.dont_write_bytecode = True

_sig_stop = threading.Event()

def _sigterm_handler(signum, frame):
	_sig_stop.set()
	sys.stdout.flush()
	sys.stderr.flush()

try:
	signal.signal(signal.SIGTERM, _sigterm_handler)
except Exception:
	pass

_cs = threading.local()
_cst = {}
_clock = threading.Lock()
_dedup = True
_mag_mode = ''
_perfect = True
_ddl = None
_NLIMIT = 20

_ssl_lock = threading.Lock()
_ssl_ctx_cache = [None, None]

def _ssl_ctx(insecure=False):
	idx = 1 if insecure else 0
	c = _ssl_ctx_cache[idx]
	if c is not None:
		return c
	with _ssl_lock:
		c = _ssl_ctx_cache[idx]
		if c is None:
			c = ssl.create_default_context()
			_sf = getattr(ssl, 'VERIFY_X509_STRICT', 0)
			if _sf:
				c.verify_flags &= ~_sf
			if insecure:
				c.check_hostname = False
				c.verify_mode = ssl.CERT_NONE
			_ssl_ctx_cache[idx] = c
		return c


_STRICT_HOSTS = ('github.com', 'githubusercontent.com', 'jsdelivr.net')
_HOST_CACHE = {}

_CGNAT_NET = ipaddress.ip_network('100.64.0.0/10')
_ALI_META = ipaddress.ip_address('100.100.100.200')

def _is_bad_ip(ip_obj):
	mapped = getattr(ip_obj, 'ipv4_mapped', None)
	if mapped is not None:
		ip_obj = mapped
	if ip_obj.version == 4 and (ip_obj in _CGNAT_NET or ip_obj == _ALI_META):
		return True
	return bool(ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified)

def _host_match(h, allowed):
	for ah in allowed:
		if isinstance(ah, re.Pattern):
			try:
				if ah.fullmatch(h):
					return True
			except Exception:
				pass
			continue
		ah = str(ah or '').strip().lower()
		if not ah:
			continue
		if h == ah or h.endswith('.' + ah):
			return True
	return False

def _is_remote_proxy():
	for k in ('qbt_socks_proxy', 'ALL_PROXY', 'all_proxy', 'HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy'):
		v = os.environ.get(k, '').strip().lower()
		if v.startswith(('socks5h://', 'socks4a://')):
			return True
	return False

def _is_socks_socket():
	if os.environ.get('qbt_socks_proxy', '').strip():
		return True
	return getattr(socket.socket, '__name__', '') == 'socksocket'

def _safe_url(u, allow_hosts=None):
	try:
		p = _up(str(u or '').strip())
		if p.scheme.lower() not in ('http', 'https'):
			return False
		h = (p.hostname or '').strip().lower().rstrip('.')
		if not h or h == 'localhost' or h.endswith(('.local', '.localhost', '.internal')):
			return False
		if allow_hosts is not None and not _host_match(h, allow_hosts):
			return False
		try:
			return not _is_bad_ip(ipaddress.ip_address(h))
		except ValueError:
			pass
		if _is_remote_proxy():
			return True
		now = time.time()
		c = _HOST_CACHE.get(h)
		if c and c[0] > now:
			return c[1]
		ok = False
		try:
			infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
			if infos:
				ok = True
				for info in infos:
					addr = info[4][0].split('%')[0]
					if _is_bad_ip(ipaddress.ip_address(addr)):
						ok = False
						break
		except Exception:
			ok = False
		_HOST_CACHE[h] = (now + (60 if ok else 5), ok)
		return ok
	except Exception:
		return False

def _allow_insecure(url, tls_insecure):
	if not tls_insecure:
		return False
	try:
		h = (_up(url).hostname or '').strip().lower().rstrip('.')
		return bool(h) and not _host_match(h, _STRICT_HOSTS)
	except Exception:
		return False

class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
	def __init__(self, allow_hosts=None):
		self._allow_hosts = allow_hosts
	def redirect_request(self, req, fp, code, msg, headers, newurl):
		if not _safe_url(newurl, allow_hosts=self._allow_hosts):
			raise urllib.error.HTTPError(newurl, 403, 'Blocked redirect', headers, None)
		return super().redirect_request(req, fp, code, msg, headers, newurl)

def _safe_conn_wrap(conn):
	orig_cc = getattr(conn, '_create_connection', socket.create_connection)
	def _checked_cc(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
		sock = orig_cc(address, timeout, source_address)
		if _is_socks_socket():
			return sock
		try:
			ip_str = sock.getpeername()[0].split('%')[0]
			u = f'http://[{ip_str}]' if ':' in ip_str else f'http://{ip_str}'
			if not _safe_url(u):
				sock.close()
				raise urllib.error.URLError('Blocked unsafe peer IP')
		except urllib.error.URLError:
			raise
		except Exception:
			pass
		return sock
	conn._create_connection = _checked_cc
	return conn

class _SafeHTTPHandler(urllib.request.HTTPHandler):
	def http_open(self, req):
		return self.do_open(lambda host, **kw: _safe_conn_wrap(http.client.HTTPConnection(host, **kw)), req)

class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
	def https_open(self, req):
		return self.do_open(lambda host, **kw: _safe_conn_wrap(http.client.HTTPSConnection(host, **kw)), req, context=self._context)

_MAX_RESP_BYTES = 4 * 1024 * 1024
def _read_cap(resp, limit=_MAX_RESP_BYTES):
	chunks = []
	total = 0
	while True:
		chunk = resp.read(65536)
		if not chunk:
			break
		total += len(chunk)
		if total > limit:
			raise ValueError('response too large')
		chunks.append(chunk)
	return b''.join(chunks)

def _gunzip_cap(raw, limit=_MAX_RESP_BYTES):
	dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
	out = dec.decompress(raw, limit + 1)
	if len(out) > limit or dec.unconsumed_tail:
		raise ValueError('gzip too large')
	tail = dec.flush(limit - len(out) + 1)
	if len(out) + len(tail) > limit:
		raise ValueError('gzip too large')
	return out + tail


def retrieve_url(url, headers=None, timeout=15, retries=None, post=None, enc='utf-8', slack=10, tls_insecure=False, allow_hosts=None):
	global _ddl
	if not _safe_url(url, allow_hosts=allow_hosts):
		return ""
	try:
		left0 = (_ddl - time.time()) if _ddl else 7.0
	except Exception:
		left0 = 7.0
	if retries is None:
		retries = 2 if left0 > 12 else (1 if left0 > 6 else 0)
	ev = getattr(_cs, 'event', None)
	ev_set = ev.is_set() if ev else False
	if ev_set:
		return ""
	if any(ord(c) > 127 for c in url):
		url = quote(url, safe=':/?&=#%+@')
	insec = _allow_insecure(url, tls_insecure)
	for attempt in range(retries + 1):
		if ev and ev.is_set():
			return ""
		try:
			left = (_ddl - time.time()) if _ddl else 7.0
		except Exception:
			left = 7.0
		if left < 3:
			return ""
		box = {}
		def _do(box=box, url=url, headers=headers, timeout=timeout, left=left, insec=insec):
			try:
				ctx = _ssl_ctx(insec)
				req_headers = {'User-Agent': _UA}
				if headers:
					req_headers.update(headers)
				req = urllib.request.Request(url, data=post, headers=req_headers)
				op = urllib.request.build_opener(_SafeRedirectHandler(allow_hosts), _SafeHTTPHandler(), _SafeHTTPSHandler(context=ctx))
				response = op.open(req, timeout=min(timeout, left))
				if ev and ev.is_set():
					box['r'] = ""
					return
				raw = _read_cap(response, _MAX_RESP_BYTES)
				if response.headers.get('Content-Encoding', '').lower() == 'gzip' or raw[:2] == b'\x1f\x8b':
					raw = _gunzip_cap(raw, _MAX_RESP_BYTES)
				box['r'] = raw.decode(enc, errors='ignore')
			except Exception as e:
				box['e'] = e
		t = threading.Thread(target=_do, daemon=True)
		t.start()
		t.join(min(timeout + slack, left))
		if not t.is_alive() and 'e' not in box:
			data = box.get('r', '')
			if data:
				return data
		if attempt < retries:
			time.sleep(1.0)
	return ""


TRACKER_DELAY = 0.5
_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'

def _new_opener(tls_insecure=False, allow_hosts=None):
	ctx = _ssl_ctx(tls_insecure)
	return urllib.request.build_opener(
		_SafeRedirectHandler(allow_hosts),
		urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
		_SafeHTTPHandler(),
		_SafeHTTPSHandler(context=ctx))

def _sget(opener, url, referer=None, allow_hosts=None):
	global _ddl
	if not _safe_url(url, allow_hosts=allow_hosts):
		return ""
	ev = getattr(_cs, 'event', None)
	if ev and ev.is_set():
		return ""
	headers = {'User-Agent': _UA}
	if referer:
		headers['Referer'] = referer
	for attempt in range(2):
		if ev and ev.is_set():
			return ""
		try:
			left = (_ddl - time.time()) if _ddl else 18.0
		except Exception:
			left = 18.0
		if left < 3:
			return ""
		box = {}
		def _do(box=box, url=url, headers=headers, opener=opener):
			try:
				req = urllib.request.Request(url, headers=headers)
				resp = opener.open(req, timeout=10)
				raw = _read_cap(resp, _MAX_RESP_BYTES)
				if resp.headers.get('Content-Encoding', '').lower() == 'gzip' or raw[:2] == b'\x1f\x8b':
					raw = _gunzip_cap(raw, _MAX_RESP_BYTES)
				box['r'] = raw.decode('utf-8', errors='ignore')
			except Exception as e:
				box['e'] = e
		t = threading.Thread(target=_do, daemon=True)
		t.start()
		t.join(min(18, left))
		if not t.is_alive() and 'e' not in box:
			return box.get('r', '')
		time.sleep(1.0)
	return ""

_rq = queue.Queue()
_seen = set()
_slock = threading.Lock()
_est = {}
_elock = threading.Lock()
_te = threading.local()

def _clean_str(v, max_len=500):
	s = re.sub(r'[\x00-\x1f\x7f|]+', ' ', str(v if v is not None else ''))
	s = re.sub(r'\s+', ' ', s).strip()
	return s[:max_len] if len(s) > max_len else s

try:
	import novaprinter
	_novaprinter_original = novaprinter.prettyPrinter
except ImportError:
	def _novaprinter_original(dictionary):
		outtext = "|".join((
			_clean_str(dictionary.get("link", ""), 2000),
			_clean_str(dictionary.get("name", ""), 500),
			_clean_str(dictionary.get("size", -1), 64) or "-1",
			_clean_str(dictionary.get("seeds", "?"), 32) or "?",
			_clean_str(dictionary.get("leech", "?"), 32) or "?",
			_clean_str(dictionary.get("engine_url", ""), 200),
			_clean_str(dictionary.get("desc_link", ""), 1000),
			_clean_str(dictionary.get("pub_date", 0), 32) or "0"
		))
		try:
			print(outtext, flush=True)
		except UnicodeEncodeError:
			if hasattr(sys.stdout, 'buffer'):
				sys.stdout.buffer.write((outtext + '\n').encode('utf-8', errors='replace'))
				sys.stdout.buffer.flush()
			else:
				print(outtext.encode('ascii', 'replace').decode('ascii'), flush=True)

def _emit_sys(name, engine_url='! Info', desc_link='', pub_date=9999999999, seeds='0', leech='0', size='0'):
	try:
		pd = int(pub_date or 0)
	except Exception:
		pd = 0
	_novaprinter_original({
		'link': 'magnet:?xt=urn:btih:0000000000000000000000000000000000000000',
		'name': _clean_str(name, 500),
		'size': _clean_str(size, 64) or '0',
		'seeds': _clean_str(seeds, 32) or '0',
		'leech': _clean_str(leech, 32) or '0',
		'engine_url': _clean_str(engine_url, 200),
		'desc_link': _clean_str(desc_link, 1000),
		'pub_date': pd,
	})


def _n_over():
	eng = getattr(_te, 'name', None)
	if not eng:
		return False
	with _clock:
		st = _cst.get(eng)
		return bool(st and st.get('raw', 0) >= _NLIMIT)

_SITE_BRACKET_TAGS = frozenset((
	'tgx', 'torrentgalaxy', 'eztv', 'eztvx', 'ettv', 'ethd', 'rutor',
	'nnmclub', 'nnm-club', 'rutracker', 'kinozal', '1337x', 'limetorrents',
	'torrenting', 'tamilmv', '1tamilblasters', 'tamilrockers', 'movierulz',
	'filmyzilla', 'vegamovies', 'katmoviehd', 'yts', 'yify', 'pirateiro',
	'glodls', 'knaben', 'uindex', 'therarbg', 'megapeer', 'selezen',
	'bitsearch', 'solidtorrents',
))

_SAFE_BRACKET_DOMAINS = frozenset(('asp.net', 'paint.net', 'vb.net', 'dot.net', 'mr.tv', 'dr.tv'))

_BRACKET_DOMAIN_RE = re.compile(
	r'^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|info|to|me|io|ru|is|cc|tv|in|fit|fun|lol|pro|club|site|top|xyz|vip|biz|su|bz|sx|ws|pw|li|ch|de|fr|es|it|nl|pl|cz|se|uk|eu|gg|ly|mx|re|tf|wf|yt|la|fm|kg|onion)(?:/\S*)?$'
)

_DEAD_TR_HOSTS = (
	'openbittorrent.com', 'publicbt.com', 'istole.it', 'ccc.de', 'demonii.com',
	'coppersurfer.tk', 'leechers-paradise.org', 'pow7.com', '9.rarbg.to', '9.rarbg.me',
	'ilibr.org', 'prq.to', 'tiny-vps.com', 'internetwarriors.net', 'cyberia.is',
	'pirateparty.gr', 'zer0day.to', 'grepler.com', 'mgtracker.org', 'demonoid.ph',
	'demonoid.pw', 'harry.lu', 'h33t.com', 'shadowshq.yi.org',
)

_FAST_TR_HOSTS = (
	'tracker.opentrackr.org', 'open.stealth.si', 'tracker.torrent.eu.org',
	'tracker.dler.org', 'bandito.byterunner.io', 'tracker.moeking.me',
	'retracker.lanta.me', 'tracker.bittor.pw', 'tracker.qu.ax', 'explodie.org',
)

_SHORT_TR_HOSTS = frozenset(('bit.ly', 'tinyurl.com', 't.co', 'goo.gl', 'clck.ru', 'is.gd', 'ow.ly'))

def _clean_release_name(raw_name):
	orig = str(raw_name if raw_name is not None else '').strip()
	if not orig or orig.startswith('! '):
		return orig
	s = orig
	if '&' in s:
		s = unescape(s)
	for _ in range(2):
		if re.search(r'%(?:20|5[bBdD]|28|29|25|2[bBfF]|3[aA])', s, re.IGNORECASE):
			ns = unquote(s)
			if ns == s:
				break
			s = ns
		else:
			break
	s = re.sub(r'[\U0001F300-\U0001FAFF\u2600-\u27BF]+', ' ', s)
	def _clean_br(m):
		inner = m.group(2) if m.group(2) is not None else m.group(3)
		low = inner.strip().lower()
		if not low:
			return ''
		if re.match(r'^(?:https?://|www\.|t\.me/|magnet:|@)', low):
			return ''
		if re.search(r'\b(?:downloaded\s+from|uploaded\s+by|visit\s+|mirror:|join\s+us|subscribe)\b', low):
			return ''
		if low in _SITE_BRACKET_TAGS:
			return ''
		if low not in _SAFE_BRACKET_DOMAINS and _BRACKET_DOMAIN_RE.fullmatch(low):
			return ''
		return m.group(0)
	s = re.sub(r'(\[([^\[\]]{1,120})\]|\(([^()]{1,120})\))', _clean_br, s)
	s = re.sub(r'^(?:https?://\S+|www\.[a-z0-9.-]+\.[a-z]{2,10}(?:/\S*)?|t\.me/\S+|(?:downloaded|torrent)\s+from\s+\S+|visit\s+\S+)\s*(?:[-–—|:]+\s*)*', '', s, flags=re.IGNORECASE)
	s = re.sub(r'(?:\s*[-–—|:]+\s*)*(?:https?://\S+|www\.[a-z0-9.-]+\.[a-z]{2,10}(?:/\S*)?|t\.me/\S+|(?:downloaded|torrent)\s+from\s+\S+|visit\s+\S+)\s*$', '', s, flags=re.IGNORECASE)
	s = re.sub(r'(?:https?://\S+|www\.[a-z0-9.-]+\.[a-z]{2,10}(?:/\S*)?)', ' ', s, flags=re.IGNORECASE)
	s = re.sub(r'\[\s*\]|\(\s*\)', ' ', s)
	s = re.sub(r'^[\s\-–—|:•·]+|[\s\-–—|:•·]+$', '', s)
	s = re.sub(r'\s{2,}', ' ', s).strip()
	if len(s) < 3 and len(orig) >= 3:
		return orig
	return s

def _host_matches(host, domains):
	for d in domains:
		if host == d or host.endswith('.' + d):
			return True
	return False

def _filter_trackers(trs):
	kept = {}
	order = []
	for idx, raw_tr in enumerate(trs):
		tr = unquote(str(raw_tr or '').replace('+', ' ')).strip()
		if not tr:
			continue
		try:
			p = _up(tr)
		except Exception:
			continue
		sch = (p.scheme or '').lower()
		if sch not in ('udp', 'http', 'https'):
			continue
		try:
			port = p.port
		except Exception:
			continue
		if port is not None and not (1 <= port <= 65535):
			continue
		hn = (p.hostname or '').strip().lower().rstrip('.')
		if not hn or ' ' in hn or len(hn) > 253:
			continue
		if hn == 'localhost' or hn.endswith(('.i2p', '.onion', '.local', '.localhost', '.internal', '.lan', '.home', '.arpa')):
			continue
		try:
			ip = ipaddress.ip_address(hn)
			if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
				continue
		except ValueError:
			if '.' not in hn:
				continue
		if _host_matches(hn, _SHORT_TR_HOSTS) or _host_matches(hn, _DEAD_TR_HOSTS):
			continue
		if re.search(r'(?:^|[?&])(?:utm_|ref=|aff=|fbclid=|gclid=)', p.query or '', re.IGNORECASE):
			continue
		path = p.path or ''
		if path.endswith('/announce/'):
			path = path[:-1]
		norm_netloc = f'[{hn}]' if ':' in hn else hn
		if port is not None:
			norm_netloc += f':{port}'
		norm_url = urllib.parse.urlunsplit((sch, norm_netloc, path, p.query or '', ''))
		key = (norm_netloc, path, p.query or '')
		if key in kept:
			if kept[key][0] == 'http' and sch == 'https':
				kept[key] = (sch, hn, norm_url, kept[key][3])
			continue
		kept[key] = (sch, hn, norm_url, idx)
		order.append(key)
	cands = [kept[k] for k in order]
	def _rank(item):
		sch, hn, _, orig_idx = item
		if _host_matches(hn, _FAST_TR_HOSTS):
			grp = 0 if sch == 'udp' else 1
		elif sch == 'udp':
			grp = 2
		elif sch == 'https':
			grp = 3
		else:
			grp = 4
		return (grp, orig_idx)
	cands.sort(key=_rank)
	return [item[2] for item in cands[:8]]

def _build_safe_magnet(head_parts, dn_val, dn_raw_mode, tail_parts, max_len=2000):
	if not head_parts:
		return ''
	prefix = 'magnet:?' + '&'.join(head_parts)
	dn_part = ''
	if dn_val:
		dn_part = 'dn=' + (dn_val if dn_raw_mode else quote(dn_val, safe=''))
		if len(prefix) + 1 + len(dn_part) > max_len:
			avail = max_len - len(prefix) - 4
			if avail > 0:
				raw_txt = unquote(dn_val.replace('+', ' ')) if dn_raw_mode else dn_val
				while raw_txt:
					enc = quote(raw_txt, safe='')
					if len(enc) <= avail:
						dn_part = 'dn=' + enc
						break
					step = max(1, len(raw_txt) // 4) if len(enc) > avail * 2 else 1
					raw_txt = raw_txt[:-step]
				else:
					dn_part = ''
			else:
				dn_part = ''
	res = prefix + ('&' + dn_part if dn_part else '')
	for part in tail_parts:
		if len(res) + 1 + len(part) <= max_len:
			res += '&' + part
		else:
			break
	return res[:max_len]

def _process_magnet(link, mode='', clean_dn=True):
	s = str(link or '').strip()
	if not s.lower().startswith('magnet:?'):
		return _clean_str(s, 2000)
	query = s[8:]
	xts = []
	seen_xt = set()
	sos = []
	dn_raw = ''
	trs = []
	others = []
	for seg in query.split('&'):
		if not seg or '=' not in seg:
			continue
		k, v = seg.split('=', 1)
		kl = k.strip().lower()
		if not kl or not v:
			continue
		if kl == 'xt':
			vl = v.lower()
			if vl not in seen_xt:
				seen_xt.add(vl)
				xts.append('xt=' + v)
		elif kl == 'so':
			sos.append('so=' + v)
		elif kl == 'dn':
			if not dn_raw:
				dn_raw = v
		elif kl == 'tr':
			trs.append(v)
		elif kl in ('xl', 'ws', 'as', 'xs', 'kt', 'mt', 'pe'):
			others.append(kl + '=' + v)
		elif not re.match(r'^(?:utm_|fbclid|gclid|ref|from|src)$', kl):
			others.append(k + '=' + v)
	if not xts:
		parts = [seg for seg in query.split('&') if seg and '=' in seg]
		res = 'magnet:?'
		for idx, seg in enumerate(parts):
			cand = res + (seg if idx == 0 else '&' + seg)
			if len(cand) <= 2000:
				res = cand
			else:
				break
		return res if len(res) > 8 else _clean_str(s, 2000)
	head_parts = xts + sos
	dn_val = dn_raw
	dn_is_raw = True
	if dn_raw and clean_dn:
		dn_dec = unquote(dn_raw.replace('+', ' '))
		dn_cleaned = _clean_release_name(dn_dec)
		dn_val = dn_cleaned
		dn_is_raw = False
	if mode == 'c':
		tail_parts = []
	elif mode == 'm':
		tail_parts = ['tr=' + quote(t, safe='') for t in _filter_trackers(trs)]
	else:
		tail_parts = ['tr=' + t for t in trs] + others
	return _build_safe_magnet(head_parts, dn_val, dn_is_raw, tail_parts, 2000)

def _cat_off_path(cat):
	try:
		base = os.path.dirname(os.path.abspath(__file__))
	except Exception:
		base = os.getcwd()
	return os.path.join(base, f'aio_free_{cat}.off')

def _cat_disabled(cat):
	return os.path.isfile(_cat_off_path(cat))

def _cat_set_off(cat, off):
	p = _cat_off_path(cat)
	try:
		if off:
			with open(p, 'w', encoding='utf-8') as f:
				f.write('1')
		elif os.path.isfile(p):
			os.remove(p)
		return True
	except Exception:
		return False

_PORNO_KEYS = frozenset((
	'd97', 'freejavtorrent', 'myporn', 'pornotorrent', 'pornrips',
	'pornxlab', 'rintor', 'sosulki', 'u3c3', 'xxxclub',
))
_ANIME_KEYS = frozenset((
	'acgrip', 'anibt', 'anidub', 'anilibria', 'animetosho', 'anirena',
	'bangumi', 'comicat', 'dmhy', 'ehentai', 'mikan', 'neko', 'nyaa',
	'shana', 'subs', 'sukebei', 'tokyotosho',
))

def _site_cat(site):
	c = str((site or {}).get('cat') or '').strip().lower()
	if c in ('porno', 'anime'):
		return c
	k = str((site or {}).get('key') or '').strip().lower()
	if k in _PORNO_KEYS:
		return 'porno'
	if k in _ANIME_KEYS:
		return 'anime'
	return ''

def _perf_off_path():
	try:
		base = os.path.dirname(os.path.abspath(__file__))
	except Exception:
		base = os.getcwd()
	return os.path.join(base, 'aio_free_perfect.off')

def _perf_disabled():
	return os.path.isfile(_perf_off_path())

def _perf_set_off(off):
	p = _perf_off_path()
	try:
		if off:
			with open(p, 'w', encoding='utf-8') as f:
				f.write('1')
		elif os.path.isfile(p):
			os.remove(p)
		return True
	except Exception:
		return False


def prettyPrinter(dictionary):
	global _dedup, _mag_mode, _perfect
	raw_link = _clean_str(dictionary.get('link') or '', 16000)
	if not raw_link or not (raw_link.startswith('magnet:?') or raw_link.startswith('http://') or raw_link.startswith('https://')):
		return
	raw_name = _clean_str(dictionary.get('name') or '', 500)
	if _perfect:
		raw_name = _clean_str(_clean_release_name(raw_name), 500)
	if raw_link.startswith('magnet:?'):
		link = _process_magnet(raw_link, _mag_mode, _perfect)
	else:
		link = _clean_str(raw_link, 2000)
	if not link:
		return
	dictionary['link'] = link
	dictionary['name'] = raw_name
	dictionary['size'] = _clean_str(dictionary.get('size') or '-1', 64) or '-1'
	dictionary['seeds'] = _clean_str(dictionary.get('seeds') or '?', 32) or '?'
	dictionary['leech'] = _clean_str(dictionary.get('leech') or '?', 32) or '?'
	dictionary['engine_url'] = _clean_str(dictionary.get('engine_url') or '', 200)
	dl = _clean_str(dictionary.get('desc_link') or '', 1000)
	if dl:
		dlp = _up(dl)
		if dlp.scheme.lower() not in ('http', 'https'):
			dl = ''
	dictionary['desc_link'] = dl
	try:
		dictionary['pub_date'] = int(dictionary.get('pub_date', 0) or 0)
	except Exception:
		dictionary['pub_date'] = 0
	engine = getattr(_te, 'name', None)
	if engine:
		with _clock:
			if engine not in _cst:
				_cst[engine] = {'raw': 0, 'deduped': 0}
			if _cst[engine]['raw'] >= _NLIMIT:
				return
			_cst[engine]['raw'] += 1
	link = dictionary.get('link', '')
	if _dedup and link.startswith('magnet:'):
		h = extract_hash_from_magnet(link)
		if h:
			with _slock:
				if h in _seen:
					return
				_seen.add(h)
	if engine:
		with _clock:
			_cst[engine]['deduped'] += 1
	_rq.put(dictionary)

def _drain_queue(result_q):
	count = 0
	while not result_q.empty():
		try:
			d = result_q.get_nowait()
			_novaprinter_original(d)
			count += 1
		except queue.Empty:
			break
	return count

def pp(l, n, s, se, le, u, d, p=0):
	try:
		s = str(s)
	except:
		s = '-1'
	try:
		se = str(se)
	except:
		se = '?'
	try:
		le = str(le)
	except:
		le = '?'
	try:
		p = int(p)
	except:
		p = 0
	prettyPrinter({'link': l, 'name': n, 'size': s, 'seeds': se,
				'leech': le, 'engine_url': u, 'desc_link': d, 'pub_date': p})

def _rd(items, fn, bs, dto, pause=0):
	st = {'ok': 0, 'empty': 0, 'no_magnet': 0, 'error': 0}
	bn = 0
	eng = getattr(_te, 'name', None)
	if eng:
		with _clock:
			left = _NLIMIT - _cst.get(eng, {}).get('raw', 0)
		if left <= 0:
			return st
		items = items[:left]
	def _run(it, st, _eng=eng):
		if _eng:
			_te.name = _eng
		try:
			fn(it, st)
		finally:
			_te.name = None
	for i in range(0, len(items), bs):
		if bn > 0 and pause:
			time.sleep(pause)
		bn += 1
		b = items[i:i + bs]
		th = []
		for it in b:
			t = threading.Thread(target=_run, args=(it, st), daemon=True)
			t.start()
			th.append(t)
		for t in th:
			t.join(timeout=dto + 5)
		st['error'] += sum(1 for t in th if t.is_alive())
	return st

def extract_hash_from_magnet(magnet_link):
	match = re.search(r'urn:btih:([a-fA-F0-9]{40}|[a-fA-F0-9]{32})', magnet_link)
	if match:
		return match.group(1).lower()
	match = re.search(r'urn:btih:([A-Za-z2-7]{32})', magnet_link)
	if match:
		try:
			return base64.b32decode(match.group(1).upper()).hex()
		except Exception:
			return match.group(1).lower()
	return None


_SITE_URLS = []

def _site_url_get(idx, fallback=''):
	for item in _SITE_URLS:
		if isinstance(item, tuple) and len(item) >= 2 and item[1] == idx:
			return item[0]
	return fallback


class UniversalEngine:
	url = ''
	def __init__(self, site, num):
		self.site = site
		self.num = num
		self.url = site.get('site', '')
		self._url_idx = num
		self._tls_insecure = bool(site.get('tls_insecure'))
		self._warn_tag = ''
		if str(self.url or '').lower().startswith('http://'):
			self._warn_tag = ' [HTTP]'
		elif self._tls_insecure or (isinstance(site.get('detail'), dict) and site['detail'].get('tls_insecure')):
			self._warn_tag = ' [no-TLS]'
		self.nick = 'U_' + site.get('key', f"u{num}")
		self.title = site.get('name', self.nick)
		self.slow = bool(site.get('slow'))
		ls = site.get('list')
		if not isinstance(ls, dict):
			ls = {}
		rows = ls.get('rows', r'(?!)')
		self._norows = 'rows' not in ls
		if not isinstance(rows, list):
			rows = [rows]
		self._res = []
		for r in rows:
			try:
				self._res.append(re.compile(r, re.S))
			except Exception as e:
				pass
		if not self._res:
			raise ValueError('no rows')
		self._re = self._res[0]
		try:
			self._lim = int(site.get('max_results', 0) or 0)
		except:
			self._lim = 0
		_SITE_URLS.append((self.url, num))
	def _emit(self, link, name, size, seeds, leech, desc_link='', pd=0):
		nm = str(name or '')
		if self._warn_tag and nm and not nm.endswith(self._warn_tag):
			nm += self._warn_tag
		pp(link, nm, size, seeds, leech, _site_url_get(self._url_idx, self.url), desc_link, pd)
	def _over(self):
		lim = self._lim if self._lim and self._lim < _NLIMIT else _NLIMIT
		with _clock:
			st = _cst.get(self.nick)
			return bool(st and st.get('raw', 0) >= lim)
	def search(self, what, cat='all'):
		_te.name = self.nick
		try:
			self._rseen = set()
			self._tls_insecure = bool(self.site.get('tls_insecure'))
			srcs = [self.site]
			if isinstance(self.site.get('second_source', ''), dict):
				srcs.append(self.site['second_source'])
			total = 0
			for src in srcs:
				if src is not self.site:
					if src.get('if_empty') and total > 0:
						break
					try:
						need = int(src.get('if_fewer_than', 0) or 0)
					except:
						need = 0
					if need > 0 and total >= need:
						break
				bases = src.get('mirrors', '')
				if not isinstance(bases, list) or not bases:
					bases = [self.url]
				st = 0
				for base in bases:
					st += self._run(what, base, src)
					if st > 0:
						break
				total += st
			if total == 0 and isinstance(self.site.get('fallback'), dict):
				total += self._run(what, self.url, self.site['fallback'])
		except Exception as e:
			pass
	def _site_hosts(self, spec, base):
		ahosts = []
		urls = [self.url, spec.get('site', ''), base]
		if isinstance(spec.get('mirrors'), list):
			urls.extend(spec['mirrors'])
		pg = spec.get('pages') if isinstance(spec.get('pages'), dict) else {}
		for u in (spec.get('search', ''), pg.get('first_page', ''), (spec.get('followup') or {}).get('url', '') if isinstance(spec.get('followup'), dict) else ''):
			if isinstance(u, str) and u.startswith('http'):
				urls.append(u)
		for hu in urls:
			try:
				hn = (_up(hu).hostname or '').strip().lower().rstrip('.')
				if not hn or '{' in hn or '}' in hn:
					continue
				if hn not in ahosts:
					ahosts.append(hn)
				if hn.startswith('www.') and '.' in hn[4:] and hn[4:] not in ahosts:
					ahosts.append(hn[4:])
			except Exception:
				pass
		hp = spec.get('host_pattern') or self.site.get('host_pattern')
		if isinstance(hp, str) and hp.strip():
			pats = [hp.strip()]
		elif isinstance(hp, list):
			pats = [str(x).strip() for x in hp if isinstance(x, str) and x.strip()]
		else:
			pats = []
		for pat in pats:
			try:
				ahosts.append(re.compile(pat, re.I))
			except Exception:
				pass
		return ahosts
	def _run(self, what, base, spec):
		site = spec
		ctx = {'mirror': base, 'site': spec.get('site', self.url)}
		pbase = spec.get('site', self.url)
		ahosts = self._site_hosts(site, base)
		try:
			q = quote(what)
			pg = site.get('pages', {})
			mode = pg.get('mode', 'none')
			try:
				page = int(pg.get('start', 1))
			except:
				page = 1
			start = page
			try:
				pstep = int(pg.get('step', 1) or 1)
			except:
				pstep = 1
			try:
				maxp = int(pg.get('max_pages', 50) or 50)
			except:
				maxp = 50
			try:
				stop_empty = int(pg.get('stop_after_empty', 1) or 1)
			except:
				stop_empty = 1
			try:
				min_found = int(pg.get('min_found', 1) or 1)
			except:
				min_found = 1
			try:
				tout = int(site.get('timeout', 15) or 15)
			except:
				tout = 15
			try:
				delay = float(site.get('delay', 0) or 0)
			except:
				delay = 0
			fspec = site.get('fields', {})
			dspec = fspec.get('date', {})
			lspec = site.get('list', {})
			kind = lspec.get('kind', 'table')
			need = lspec.get('must_contain', '')
			cellpat = lspec.get('cell', '')
			hdrs = site.get('headers', '')
			if not isinstance(hdrs, dict):
				hdrs = {}
			try:
				for ck, cv in (site.get('cookies', '') or {}).items():
					hdrs['Cookie'] = ((hdrs.get('Cookie', '') + '; ') if hdrs.get('Cookie', '') else '') + str(ck) + '=' + str(cv)
			except:
				pass
			if not hdrs:
				hdrs = None
			try:
				enc = site.get('encoding', '') or 'utf-8'
			except:
				enc = 'utf-8'
			post = None
			try:
				pj = site.get('post_json', '')
				pf = site.get('post', '')
				if isinstance(pj, dict) and pj:
					pj2 = {}
					for k, v in pj.items():
						try:
							pj2[k] = _uaio_url(str(v), q, page, ctx) if isinstance(v, str) else v
						except:
							pj2[k] = v
						if isinstance(v, str) and v.strip() in ('{page}', '{p}') and str(pj2[k]).isdigit():
							pj2[k] = int(pj2[k])
					post = json.dumps(pj2).encode('utf-8')
					hdrs = dict(hdrs) if isinstance(hdrs, dict) else {}
					hdrs.setdefault('Content-Type', 'application/json')
				elif isinstance(pf, dict) and pf:
					try:
						pf2 = {}
						for k, v in pf.items():
							try:
								pf2[k] = _uaio_url(str(v), q, page, ctx) if isinstance(v, str) else v
							except:
								pf2[k] = v
						post = '&'.join(quote(str(k), safe='') + '=' + quote(str(v), safe='') for k, v in pf2.items()).encode('utf-8')
					except:
						post = None
					if post is not None:
						hdrs = dict(hdrs) if isinstance(hdrs, dict) else {}
						hdrs.setdefault('Content-Type', 'application/x-www-form-urlencoded')
			except:
				post = None
			opener = None
			sess = site.get('session', '')
			insec = bool(site.get('tls_insecure') or getattr(self, '_tls_insecure', False))
			if sess or site.get('prepare'):
				try:
					opener = _new_opener(insec, allow_hosts=ahosts or None)
				except:
					opener = None
			if isinstance(site.get('prepare'), list):
				ph = ''
				for step in site['prepare']:
					if not isinstance(step, dict):
						continue
					if step.get('fetch'):
						try:
							ou = _uaio_url(step['fetch'], q, page, ctx)
							if ou.startswith('/'):
								ou = base + ou
							elif not ou.startswith('http'):
								ou = base + ou
							if not _safe_url(ou, allow_hosts=ahosts or None):
								ph = ''
								continue
							ph = _sget(opener, ou, allow_hosts=ahosts or None) or ''
						except:
							ph = ''
					tk = step.get('token')
					if isinstance(tk, dict):
						try:
							tm = re.search(tk.get('pattern', ''), ph or '')
						except:
							tm = None
						if tm:
							try:
								ctx[tk.get('save_as', 'token')] = tm.group('v')
							except:
								try:
									ctx[tk.get('save_as', 'token')] = tm.group(1)
								except:
									pass
			collecting = isinstance(site.get('detail'), dict) or isinstance(site.get('followup'), dict)
			submode = isinstance(site.get('followup'), dict)
			items = []
			idu = {}
			visited = set()
			next_url = ''
			prev_url = None
			n = 0
			idle = 0
			try:
				rseen = self._rseen
			except:
				rseen = set()
				self._rseen = rseen
			if site.get('seen_scope') == 'run':
				seen = rseen
			else:
				seen = set()
			while True:
				if _n_over() or self._over():
					break
				if collecting and len(items) >= _NLIMIT:
					break
				if next_url:
					u = next_url
					next_url = ''
				elif mode == 'counter' and page == start and pg.get('first_page'):
					u = _uaio_url(pg['first_page'], q, page, ctx)
				else:
					u = _uaio_url(site['search'], q, page, ctx)
				if u.startswith('/'):
					u = base + u
				elif not u.startswith('http'):
					u = base + u
				uk = u if post is None else (u, page, post)
				if uk in visited:
					break
				visited.add(uk)
				ref = None
				if sess == 'previous':
					ref = prev_url
				elif sess == 'site':
					ref = base
				try:
					if opener is not None and post is None:
						html = _sget(opener, u, referer=ref, allow_hosts=ahosts or None)
					else:
						html = retrieve_url(u, headers=hdrs, timeout=tout, post=post, enc=enc, tls_insecure=insec, allow_hosts=ahosts or None)
				except:
					break
				prev_url = u
				if not html:
					break
				if site.get('follow_frame') and len(html) < 8192 and '<frameset' in html.lower():
					fm = re.search(r'<frame\b[^>]*\bsrc=["\']([^"\']+)["\']', html, re.I)
					if fm:
						fu = unescape(fm.group(1)).strip()
						if fu.startswith('//'):
							fu = (_up(u).scheme or 'http') + ':' + fu
						elif fu.startswith('/'):
							fu = base.rstrip('/') + fu
						elif not fu.startswith('http'):
							fu = base + fu
						fahosts = list(ahosts)
						if isinstance(site.get('frame_hosts'), list) and site['frame_hosts']:
							for fh in site['frame_hosts']:
								fhs = str(fh or '').strip().lower().rstrip('.')
								if fhs and fhs not in fahosts:
									fahosts.append(fhs)
						else:
							fhs = (_up(fu).hostname or '').strip().lower().rstrip('.')
							if fhs and fhs not in fahosts:
								fahosts.append(fhs)
						if _safe_url(fu, allow_hosts=fahosts or None):
							try:
								html = retrieve_url(fu, headers=hdrs, timeout=tout, enc=enc, tls_insecure=insec, allow_hosts=fahosts or None)
								prev_url = fu
							except:
								html = ''
							if not html:
								break
				found = 0
				precount = len(items)
				if kind == 'cells':
					try:
						tm = re.search(lspec.get('table', ''), html, re.DOTALL)
					except:
						tm = None
					body = tm.group(1) if tm else ''
					try:
						rows = re.findall(lspec.get('row', '<tr[^>]*>(.*?)</tr>'), body, re.DOTALL)
					except:
						rows = []
					try:
						minc = int(lspec.get('min_cells', 0) or 0)
					except:
						minc = 0
					cpat = lspec.get('cell', '<td[^>]*>(.*?)</td>')
					for row in rows:
						if _n_over() or self._over():
							break
						cells = _uaio_cells(row, cpat)
						if len(cells) < minc:
							continue
						link = _uaio_field(None, fspec.get('link', ''), pbase, row, '', ctx)
						card0 = _uaio_field(None, fspec.get('details', ''), pbase, row, '', ctx)
						if not (link or card0):
							continue
						nm = _uaio_cell_val(cells, fspec.get('name', ''))
						if not nm and fspec.get('query_as_name'):
							nm = what
						pd = _uaio_pdates(lambda a: _uaio_cell_val(cells, a), dspec) if isinstance(dspec, dict) else 0
						card = card0
						if collecting:
							url = card or link
							skip = False
							for k in fspec.get('skip_if_empty', ''):
								if k == 'name' and not nm:
									skip = True
								elif k == 'url' and not url:
									skip = True
							if url and not skip and url not in idu:
								idu[url] = 1
								items.append({'url': url, 'name': nm,
									'size': _uaio_cell_val(cells, fspec.get('size', '')),
									'seeds': _uaio_cell_val(cells, fspec.get('seeds', '')),
									'leech': _uaio_cell_val(cells, fspec.get('leech', '')),
									'card': card, 'pd': pd})
								found += 1
						else:
							skip = False
							for k in fspec.get('skip_if_empty', ''):
								if k == 'name' and not nm:
									skip = True
								elif k == 'url' and not (link or card):
									skip = True
							if skip:
								continue
							self._emit(link, nm,
								_uaio_cell_val(cells, fspec.get('size', '')),
								_uaio_cell_val(cells, fspec.get('seeds', '')),
								_uaio_cell_val(cells, fspec.get('leech', '')),
								card, pd)
							found += 1
							n += 1
				elif kind == 'json':
					try:
						doc = json.loads(html)
					except:
						break
					for key, item in _uaio_jrows(doc, lspec):
						if _n_over() or self._over():
							break
						if not isinstance(item, dict):
							continue
						jctx = {'key': key, 'mirror': base, 'site': pbase}
						pas = lspec.get('parent_fields', '')
						if isinstance(pas, dict):
							for pk, pv in pas.items():
								try:
									jctx[pk] = _uaio_jval(item, pv, jctx, item, pbase)
								except:
									jctx[pk] = ''
						sub = lspec.get('nested', '')
						subs = _uaio_jpath(item, sub) if sub else [item]
						if not isinstance(subs, list):
							subs = []
						skeq = lspec.get('skip', '')
						for s in subs:
							if _n_over() or self._over():
								break
							if not isinstance(s, dict):
								continue
							if isinstance(skeq, dict) and skeq.get('eq', '') != '' and str(_uaio_jpath(s, skeq.get('path', ''))) == str(skeq.get('eq', '')):
								continue
							skipped = False
							for stpl in _uaio_aslist(lspec.get('skip_if_seen', '')):
								try:
									tpl = stpl.get('template', '') if isinstance(stpl, dict) else stpl
									sk = _uaio_tpl(tpl, jctx, s, item)
								except:
									sk = ''
								if sk and sk in rseen:
									skipped = True
									break
							if skipped:
								continue
							g = _uaio_jemit(fspec, dspec, item, s, jctx, pbase, not submode)
							if not g:
								continue
							for stpl in _uaio_aslist(lspec.get('remember_as', '')):
								try:
									tpl = stpl.get('template', '') if isinstance(stpl, dict) else stpl
									sk = _uaio_tpl(tpl, jctx, s, item)
								except:
									sk = ''
								if sk:
									rseen.add(sk)
									break
							if collecting:
								url = g['link'] or g['card']
								ikey = url or ('ref:' + str(key))
								if (url or submode) and ikey not in idu:
									idu[ikey] = 1
									it = {'url': url, 'name': g['name'], 'size': g['size'], 'seeds': g['seeds'], 'leech': g['leech'], 'card': g['card'], 'pd': g['pd']}
									if submode:
										it['_raw'] = s
									items.append(it)
									found += 1
							else:
								self._emit(g['link'], g['name'], g['size'], g['seeds'], g['leech'],
									g['card'], g['pd'])
								found += 1
								n += 1
				else:
					if kind == 'split':
						if lspec.get('table'):
							try:
								tm = re.search(lspec['table'], html, re.DOTALL)
							except:
								tm = None
							html = tm.group(1) if tm else ''
						try:
							parts = re.findall(lspec.get('split', ''), html, re.DOTALL)
						except:
							parts = []
						prows = [p if isinstance(p, str) else (p[0] if p else '') for p in parts]
					else:
						prows = [html]
					seenpat = lspec.get('seen_pattern', '')
					for part in prows:
						if not part:
							continue
						if need and need not in part:
							continue
						if seenpat:
							try:
								sm = re.search(seenpat, part)
							except:
								sm = None
							try:
								sk = sm.group(1) if sm else ''
							except:
								sk = ''
							if not sk or sk in seen:
								continue
							seen.add(sk)
						_lrows = lspec.get('rows', r'(?!)')
						_lnorows = 'rows' not in lspec
						if not isinstance(_lrows, list):
							_lrows = [_lrows]
						_lres = []
						for _r in _lrows:
							try:
								_lres.append(re.compile(_r, re.S))
							except:
								pass
						_lre = _lres[0] if _lres else re.compile(r'(?!)')
						if kind == 'split' and _lnorows:
							ms = [None]
						elif kind == 'split' or isinstance(lspec.get('rows', ''), list):
							ms = []
							for rx in _lres:
								try:
									ms = list(rx.finditer(part))
								except:
									ms = []
								if ms:
									break
						else:
							try:
								ms = list(_lre.finditer(part))
							except:
								ms = []
						for m in ms:
							if _n_over() or self._over():
								break
							link = _uaio_field(m, fspec.get('link', ''), pbase, part, cellpat, ctx)
							card0 = _uaio_field(m, fspec.get('details', ''), pbase, part, cellpat, ctx)
							if not (link or card0):
								continue
							nm = _uaio_field(m, fspec.get('name', ''), pbase, part, cellpat, ctx)
							if not nm and fspec.get('query_as_name'):
								nm = what
							if not nm and _uaio_allow_dn(fspec.get('name', '')) and link:
								nm = _uaio_dnn(link, False)
							pd = _uaio_pdates(lambda a: _uaio_field(m, a, pbase, part, cellpat, ctx), dspec) if isinstance(dspec, dict) else 0
							card = card0
							if collecting:
								url = link or card
								skip = False
								for k in fspec.get('skip_if_empty', ''):
									if k == 'name' and not nm:
										skip = True
									elif k == 'url' and not url:
										skip = True
								if url and not skip and url not in idu:
									idu[url] = 1
									items.append({'url': url, 'name': nm,
										'size': _uaio_field(m, fspec.get('size', ''), pbase, part, cellpat, ctx),
										'seeds': _uaio_field(m, fspec.get('seeds', ''), pbase, part, cellpat, ctx),
										'leech': _uaio_field(m, fspec.get('leech', ''), pbase, part, cellpat, ctx),
										'card': card, 'pd': pd})
									found += 1
							else:
								skip = False
								for k in fspec.get('skip_if_empty', ''):
									if k == 'name' and not nm:
										skip = True
									elif k == 'url' and not (link or card):
										skip = True
								if skip:
									continue
								self._emit(link, nm,
									_uaio_field(m, fspec.get('size', ''), pbase, part, cellpat, ctx),
									_uaio_field(m, fspec.get('seeds', ''), pbase, part, cellpat, ctx),
									_uaio_field(m, fspec.get('leech', ''), pbase, part, cellpat, ctx),
									card, pd)
								found += 1
								n += 1
				if found < min_found:
					idle += 1
				else:
					idle = 0
				if idle >= stop_empty:
					break
				if collecting and pg.get('stop_on_seen') and len(items) == precount:
					break
				if mode == 'none':
					break
				if mode == 'next':
					nx = pg.get('next', '')
					if not isinstance(nx, dict):
						nx = {'pattern': nx}
					try:
						nmx = re.search(nx.get('pattern', ''), html, re.DOTALL)
					except:
						nmx = None
					nu = ''
					if nmx:
						for gi in ('v', 1, 2, 3):
							try:
								nu = nmx.group(gi) or ''
							except:
								continue
							if nu:
								break
					if not nu:
						break
					nu = unescape(nu)
					if nu.startswith('/'):
						nu = base + nu
					if not _safe_url(nu, allow_hosts=ahosts or None):
						break
					next_url = nu
					if len(visited) >= maxp:
						break
				elif mode == 'counter':
					page += pstep
					if (page - start) // pstep >= maxp:
						break
				else:
					break
				if delay > 0:
					if not _uaio_sleep(delay):
						break
			if collecting:
				if isinstance(site.get('detail'), dict):
					n = self._details(items, site.get('detail', {}), pbase, ctx, ahosts)
				if isinstance(site.get('followup'), dict):
					n += self._subfetch(items, site.get('followup', {}), pbase, ctx, ahosts)
			return n
		except Exception as e:
			pass
			return 0

	def _subfetch(self, items, sub, pbase, ctx0, ahosts=None):
		try:
			dto = int(sub.get('timeout', 15) or 15)
		except:
			dto = 15
		seenf = sub.get('unique_on', '')
		sfs = sub.get('fields', {})
		sdd = sub.get('date', '')
		n = 0
		for it in items:
			if _n_over() or self._over():
				break
			c = dict(ctx0)
			raw = it.get('_raw', '')
			for src in (it, raw if isinstance(raw, dict) else {}):
				for k, v in src.items():
					if isinstance(v, (str, int)) and k not in c and not k.startswith('_'):
						c[k] = v
			tpl = sub.get('url', '')
			url = _uaio_rtpl(tpl, None, '', {}, c, raw if isinstance(raw, dict) else '')
			if url.startswith('/'):
				url = pbase + url
			if not _safe_url(url, allow_hosts=ahosts or None):
				continue
			try:
				body = retrieve_url(url, timeout=dto, tls_insecure=getattr(self, '_tls_insecure', False), allow_hosts=ahosts or None)
			except:
				continue
			if not body:
				continue
			try:
				doc = json.loads(body)
			except:
				continue
			das = sub.get('document_fields', '')
			if isinstance(das, dict):
				for dk, dv in das.items():
					try:
						c[dk] = _uaio_jval(doc, dv, c, doc, pbase)
					except:
						c[dk] = ''
			for key, s in _uaio_jrows(doc, sub):
				if _n_over() or self._over():
					break
				if not isinstance(s, dict):
					continue
				if seenf:
					try:
						hv = _uaio_jpath(s, seenf)
					except:
						hv = ''
					if hv and hv in self._rseen:
						continue
					if hv:
						self._rseen.add(hv)
				c['key'] = key
				g = _uaio_jemit(sfs, sdd, s, s, c, pbase)
				if not g:
					continue
				self._emit(g['link'], g['name'], g['size'], g['seeds'], g['leech'],
					g['card'], g['pd'])
				n += 1
		return n
	def _dmulti(self, it, stats, html, mr, pbase, ctx):
		try:
			mwin = int(mr.get('window', 2500) or 2500)
		except:
			mwin = 2500
		mfs = mr.get('fields', {})
		mdd = mr.get('date', '')
		try:
			mm = list(re.finditer(mr.get('rows', ''), html, re.DOTALL))
		except:
			mm = []
		for m in mm:
			if _n_over() or self._over():
				break
			seg = html[m.start():m.start() + mwin]
			c3 = dict(ctx)
			try:
				c3.update(m.groupdict())
			except:
				pass
			link = _uaio_field(m, mfs.get('link', ''), pbase, seg, '', c3)
			if not link:
				continue
			nm = _uaio_field(m, mfs.get('name', ''), pbase, seg, '', c3)
			if not nm:
				nm = it.get('name', '')
			sz = _uaio_field(m, mfs.get('size', ''), pbase, seg, '', c3) or '-1'
			se = _uaio_field(m, mfs.get('seeds', ''), pbase, seg, '', c3) or '?'
			le = _uaio_field(m, mfs.get('leech', ''), pbase, seg, '', c3) or '?'
			pd = _uaio_pdates(lambda a: _uaio_field(m, a, pbase, seg, '', c3), mdd) if isinstance(mdd, dict) else 0
			self._emit(link, nm, sz, se, le, it.get('url', ''), pd)
			stats['ok'] += 1
	def _details(self, items, ds, pbase, ctx, ahosts=None):
		if not items:
			return 0
		try:
			bs = int(ds.get('batch', 15) or 15)
		except:
			bs = 15
		try:
			dto = int(ds.get('timeout', 15) or 15)
		except:
			dto = 15
		try:
			dp = float(ds.get('batch_pause', 0) or 0)
		except:
			dp = 0
		self._ds = ds
		self._pb = pbase
		self._dctx = dict(ctx or {})
		self._dahosts = ahosts
		if ds.get('sequential'):
			stats = {'ok': 0, 'empty': 0, 'no_magnet': 0, 'error': 0}
			for it in items:
				if _n_over() or self._over():
					break
				self._ditem(it, stats)
		else:
			stats = _rd(items, self._ditem_cb, bs, dto, dp)
		with _clock:
			st = _cst.get(self.nick, {})
			return st.get('deduped', 0)
	def _ditem_cb(self, it, stats):
		self._ditem(it, stats)
	def _ditem(self, it, stats):
		ds = getattr(self, '_ds', {})
		pbase = getattr(self, '_pb', self.url)
		ctx = dict(getattr(self, '_dctx', {}))
		try:
			ctx['name'] = it.get('name', '')
			try:
				dto = int(ds.get('timeout', 15) or 15)
			except:
				dto = 15
			du = it.get('url', '')
			if not _safe_url(du, allow_hosts=getattr(self, '_dahosts', None) or None):
				stats['error'] += 1
				return
			html = retrieve_url(du, timeout=dto, tls_insecure=bool(ds.get('tls_insecure') or getattr(self, '_tls_insecure', False)), allow_hosts=getattr(self, '_dahosts', None) or None)
			if not html:
				stats['empty'] += 1
				return
			mr = ds.get('multi_rows', '')
			if isinstance(mr, dict):
				self._dmulti(it, stats, html, mr, pbase, ctx)
				return
			mg = ds.get('magnet', '')
			mags = []
			if isinstance(mg, dict):
				v = _uaio_field(None, mg, pbase, html, '', ctx)
				if v:
					mags = [v]
			else:
				if isinstance(mg, str):
					mg = [mg]
				for pat in mg:
					if not isinstance(pat, str) or not pat:
						continue
					try:
						for f in re.finditer(pat, html, re.DOTALL):
							try:
								g = f.group('v')
							except:
								try:
									g = f.group(1)
								except:
									g = f.group(0)
							if g and g not in mags:
								mags.append(g)
					except:
						pass
			if not mags:
				stats['no_magnet'] += 1
				return
			if not ds.get('multi'):
				mags = mags[:1]
			for mag in mags:
				if _n_over() or self._over():
					break
				magnet = unescape(mag)
				nm = _uaio_field(None, ds.get('name', ''), pbase, html, '', ctx)
				if not nm and _uaio_allow_dnn(ds.get('name', '')):
					nm = _uaio_dnn(magnet, True)
				if not nm and _uaio_allow_dn(ds.get('name', '')):
					nm = _uaio_dnn(magnet, False)
				if not nm:
					nm = it.get('name', '')
				sz = _uaio_field(None, ds.get('size', ''), pbase, html, '', ctx) or it.get('size', '') or '-1'
				se = _uaio_field(None, ds.get('seeds', ''), pbase, html, '', ctx) or it.get('seeds', '') or '?'
				le = _uaio_field(None, ds.get('leech', ''), pbase, html, '', ctx) or it.get('leech', '') or '?'
				dd = ds.get('date', '')
				pd = _uaio_pdates(lambda a: _uaio_field(None, a, pbase, html, '', ctx), dd) if isinstance(dd, dict) else 0
				if not pd:
					try:
						pd = int(it.get('pd', 0) or 0)
					except:
						pd = 0
				self._emit(magnet, nm, sz, se, le, it.get('url', ''), pd)
				stats['ok'] += 1
		except:
			stats['error'] += 1


def _uaio_pdate(s, dspec):
	try:
		s = str(s or '').strip()
	except:
		return 0
	if not s:
		return 0
	if not isinstance(dspec, dict):
		return 0
	for w, off in dspec.get('words', {}).items():
		if w and w in s:
			try:
				return int(time.time()) + int(off) * 86400
			except:
				pass
	ago = dspec.get('ago', '')
	if isinstance(ago, dict) and ago and s:
		for pat, mult in ago.items():
			try:
				am = re.search(pat, s)
			except:
				am = None
			if am:
				try:
					return int(time.time()) - int(am.group(1)) * int(mult)
				except:
					return 0
	if dspec.get('iso') and s:
		try:
			sv = s[:-1] + '+00:00' if s.endswith('Z') else s
			return int(_dt.fromisoformat(sv).timestamp())
		except:
			pass
	if dspec.get('rfc2822') and s:
		try:
			return int(parsedate_to_datetime(s).timestamp())
		except:
			return 0
	months = dspec.get('months', '')
	if isinstance(months, dict) and months and s:
		for nm_, num in months.items():
			try:
				hit = nm_.lower() in s.lower()
			except:
				hit = False
			if hit:
				try:
					s2 = re.sub(nm_, str(num), s, flags=re.IGNORECASE)
				except:
					s2 = s
				for fmt in dspec.get('formats', []):
					try:
						return int(_dt.strptime(s2, fmt).timestamp())
					except:
						pass
				break
	for fmt in dspec.get('formats', []):
		try:
			return int(_dt.strptime(s, fmt).timestamp())
		except:
			pass
	if dspec.get('ms'):
		try:
			return int(float(s) / 1000)
		except:
			return 0
	if dspec.get('div'):
		try:
			return int(float(s) / float(dspec['div']))
		except:
			return 0
	if dspec.get('unix'):
		try:
			return int(float(s))
		except:
			return 0
	if s.isdigit():
		try:
			return int(s)
		except:
			pass
	return 0

def _uaio_tx(v, spec, ctx):
	ctx = ctx or {}
	if not isinstance(v, str):
		try:
			v = str(v)
		except:
			return ''
	for pair in spec.get('replace', []):
		try:
			v = v.replace(pair[0], pair[1])
		except:
			pass
	if spec.get('base64') and v:
		try:
			v = base64.b64decode(v.strip()).decode('utf-8', errors='ignore')
		except:
			v = ''
	if spec.get('strip'):
		v = re.sub(r'<[^>]+>', '', v).strip()
	if spec.get('unescape'):
		v = unescape(v)
	if spec.get('no_comma'):
		v = v.replace(',', '')
	if spec.get('first_word'):
		bits = v.split()
		v = bits[0] if bits else ''
	if spec.get('first_line'):
		v = v.split('\n')[0].strip() if v else ''
	if spec.get('basename'):
		try:
			v = v.rsplit('/', 1)[-1]
		except:
			pass
	uw = spec.get('unwrap')
	if isinstance(uw, dict):
		pre = uw.get('prefix', '')
		par = uw.get('param', '')
		if pre and par and v.startswith(pre):
			bits = v.split(par + '=', 1)
			v = unquote(bits[1]) if len(bits) > 1 else v
	if 'default' in spec and v == '':
		v = spec['default']
	if spec.get('to_int_or') is not None:
		try:
			v = str(int(v))
		except:
			v = spec['to_int_or']
	px = spec.get('prefix', '')
	if px and v:
		if px == 'site':
			v = str(ctx.get('site', '')) + v
		elif px == 'mirror':
			v = str(ctx.get('mirror', '')) + v
	return v

def _uaio_rtpl(t, m, part, extract, ctx, scope=''):
	vals = dict(ctx or {})
	if m:
		try:
			vals.update(m.groupdict())
		except:
			pass
	if isinstance(extract, dict):
		for k, pat in extract.items():
			try:
				gm = re.search(pat, part, re.DOTALL)
			except:
				gm = None
			if gm:
				try:
					vals[k] = gm.group('v')
				except:
					try:
						vals[k] = gm.group(1)
					except:
						vals[k] = ''
			else:
				vals[k] = ''
	if isinstance(scope, dict):
		for k in re.findall(r'\{(\w+)\}', t):
			if k not in vals:
				v = _uaio_jpath(scope, k)
				if v not in ('', None):
					vals[k] = v
	def rep(mo):
		return str(vals.get(mo.group(1), ''))
	try:
		return re.sub(r'\{(\w+)\}', rep, t)
	except:
		return t

def _uaio_allow_dn(spec):
	if isinstance(spec, dict):
		return spec.get('magnet_name', '') in ('raw', 'clean')
	if isinstance(spec, list):
		return any(isinstance(s, dict) and s.get('magnet_name', '') in ('raw', 'clean') for s in spec)
	return False

def _uaio_field(m, spec, site_url, part='', cpat='', ctx=None):
	ctx = ctx or {}
	if isinstance(spec, list):
		for s in spec:
			v = _uaio_field(m, s, site_url, part, cpat, ctx)
			if v:
				return v
		return ''
	if isinstance(spec, str):
		try:
			return m.group(spec) or ''
		except:
			return ''
	if not isinstance(spec, dict):
		return ''
	if 'const' in spec:
		return str(spec['const'])
	if spec.get('cell', None) is not None:
		try:
			cells = _uaio_cells(part, cpat if cpat else '<td[^>]*>(.*?)</td>')
			idx = int(spec['cell'])
			v = cells[idx] if 0 <= idx < len(cells) else ''
		except:
			v = ''
		return _uaio_tx(v, spec, ctx)
	if 'template' in spec:
		return _uaio_tx(_uaio_rtpl(spec['template'], m, part, spec.get('extract', {}), ctx), spec, ctx)
	if 'from_base32' in spec:
		gv = spec['from_base32']
		try:
			bv = m.group(gv) if isinstance(gv, str) else ''
		except:
			bv = ''
		try:
			hx = base64.b32decode((bv or '').strip().upper()).hex()
		except:
			return ''
		if not hx:
			return ''
		return 'magnet:?xt=urn:btih:' + hx
	b = spec.get('magnet')
	if isinstance(b, dict):
		idr = b.get('hash', '')
		iv = ''
		if isinstance(idr, dict):
			iv = _uaio_field(m, idr, site_url, part, cpat, ctx)
		elif m is not None:
			try:
				iv = m.group(idr) or ''
			except:
				iv = ''
		if not iv:
			return ''
		dn = b.get('display_name', '')
		if isinstance(dn, dict):
			dn = _uaio_field(m, dn, site_url, part, cpat, ctx)
		elif dn:
			got = False
			if m is not None:
				try:
					dn = m.group(dn)
					got = True
				except:
					pass
			if not got:
				dn = _uaio_rtpl(dn, m, part, b.get('extract') or spec.get('extract', {}), ctx)
		v = 'magnet:?xt=urn:btih:' + str(iv)
		if dn:
			v += '&dn=' + quote(str(dn))
		for tr in b.get('trackers', []):
			v += '&tr=' + quote(str(tr), safe='')
		return v
	v = ''
	if 'pattern' in spec:
		try:
			rm = re.search(spec['pattern'], part, re.DOTALL)
		except:
			rm = None
		if not rm:
			return ''
		try:
			v = rm.group('v')
		except:
			try:
				v = rm.group(1)
			except:
				v = ''
	else:
		try:
			v = m.group(spec.get('group', '')) or ''
		except:
			v = ''
	return _uaio_tx(v, spec, ctx)

def _uaio_jpath(obj, path):
	if not path:
		return ''
	try:
		cur = obj
		for bit in str(path).split('.'):
			if isinstance(cur, dict):
				cur = cur.get(bit)
			elif isinstance(cur, list) and bit.isdigit() and int(bit) < len(cur):
				cur = cur[int(bit)]
			else:
				return ''
		return '' if cur is None else cur
	except:
		return ''

def _uaio_tpl(t, ctx, scope, item):
	if not isinstance(t, str):
		return ''
	def rep(m):
		k = m.group(1)
		if k in ctx and ctx[k] not in ('', None):
			return str(ctx[k])
		v = _uaio_jpath(scope, k)
		if v not in ('', None):
			return str(v)
		v = _uaio_jpath(item, k)
		return '' if v is None else str(v)
	try:
		return re.sub(r'\{(\w+)\}', rep, t)
	except:
		return t

def _uaio_jval(scope, spec, ctx, item, site_url):
	if isinstance(spec, list):
		for s in spec:
			try:
				v = _uaio_jval(scope, s, ctx, item, site_url)
			except:
				v = ''
			if v not in ('', None):
				return v
		return ''
	src = item if isinstance(spec, dict) and spec.get('from_parent') else scope
	if isinstance(spec, str):
		v = _uaio_jpath(src, spec)
		return '' if v is None else v
	if not isinstance(spec, dict):
		return ''
	if 'const' in spec:
		v = spec['const']
	elif 'path' in spec:
		v = _uaio_jpath(src, spec['path'])
		if v is None or v == '':
			for a in spec.get('alternatives', []):
				v = _uaio_jpath(src, a)
				if v is not None and v != '':
					break
	else:
		v = ''
	if isinstance(v, list):
		v = v[0] if v else ''
	if 'template' in spec and (v is None or v == ''):
		v = _uaio_tpl(spec['template'], ctx, scope, item)
	b = spec.get('magnet')
	if isinstance(b, dict) and (v is None or v == ''):
		h = _uaio_jpath(src, b.get('hash', ''))
		if isinstance(h, list):
			h = h[0] if h else ''
		if h:
			dn = _uaio_tpl(b.get('display_name', ''), ctx, scope, item)
			v = 'magnet:?xt=urn:btih:' + str(h)
			if dn:
				v += '&dn=' + quote(str(dn))
			for tr in b.get('trackers', []):
				v += '&tr=' + quote(str(tr), safe='')
	mpx = spec.get('magnet_param', '')
	if mpx and ctx.get('link'):
		try:
			v = _pqs(_up(ctx['link']).query).get(mpx if isinstance(mpx, str) else 'xl', [v])[0]
		except:
			pass
	if spec.get('ms') and v not in ('', None):
		try:
			v = int(float(v) / 1000)
		except:
			pass
	if spec.get('div') and v not in ('', None):
		try:
			v = int(float(v) / float(spec['div']))
		except:
			pass
	if spec.get('formats') and v:
		fmts = spec['formats'] if isinstance(spec['formats'], list) else [spec['formats']]
		vv = 0
		for fmt in fmts:
			try:
				vv = int(_dt.strptime(str(v).strip(), fmt).timestamp())
				break
			except:
				pass
		v = vv
	if spec.get('to_int') and v not in ('', None):
		try:
			v = int(v)
		except:
			pass
	if spec.get('unix') and v not in ('', None):
		try:
			v = int(float(v))
		except:
			pass
	if spec.get('iso') and v:
		try:
			sv = str(v)
			if sv.endswith('Z'):
				sv = sv[:-1] + '+00:00'
			v = int(_dt.fromisoformat(sv).timestamp())
		except:
			pass
	if spec.get('rfc2822') and v:
		try:
			v = int(parsedate_to_datetime(str(v)).timestamp())
		except:
			pass
	if spec.get('to_int_or') is not None and v not in ('', None):
		try:
			v = str(int(v))
		except:
			v = spec['to_int_or']
	if (v is None or v == '') and 'default' in spec:
		v = spec['default']
	if (v is None or v == '') and 'default_template' in spec:
		try:
			v = _uaio_tpl(spec['default_template'], ctx, scope, item)
		except:
			pass
	if spec.get('prefix') == 'site' and v:
		v = str(ctx.get('site', '')) + str(v)
	elif spec.get('prefix') == 'mirror' and v:
		v = str(ctx.get('mirror', '')) + str(v)
	return v

def _uaio_aslist(v):
	if isinstance(v, list):
		return v
	if isinstance(v, str) and v:
		return [v]
	return []

def _uaio_jrows(doc, lspec):
	rp = lspec.get('rows', '')
	cur = _uaio_jpath(doc, rp) if rp else doc
	if isinstance(cur, dict) and lspec.get('dict_values'):
		rows = list(cur.items())
	elif isinstance(cur, list):
		rows = [(str(i), v) for i, v in enumerate(cur)]
	else:
		return []
	try:
		head = int(lspec.get('max_rows', 0) or 0)
	except:
		head = 0
	if head > 0:
		rows = rows[:head]
	return rows

def _uaio_jemit(fspec, dspec, item, s, ctx, site_url, need_link=True):
	c = dict(ctx)
	nm = _uaio_jval(s, fspec.get('name', ''), c, item, site_url)
	c['name'] = nm
	link = _uaio_jval(s, fspec.get('link', ''), c, item, site_url)
	if not link and need_link:
		return None
	c['link'] = link
	return {'link': link, 'name': nm,
		'size': _uaio_jval(s, fspec.get('size', ''), c, item, site_url),
		'seeds': _uaio_jval(s, fspec.get('seeds', ''), c, item, site_url),
		'leech': _uaio_jval(s, fspec.get('leech', ''), c, item, site_url),
		'card': _uaio_jval(s, fspec.get('details', ''), c, item, site_url),
		'pd': _uaio_jval(s, dspec, c, item, site_url) if isinstance(dspec, dict) else 0}

def _uaio_pdates(getter, dspec):
	if isinstance(dspec, list) and dspec:
		for a in dspec:
			if not isinstance(a, dict):
				continue
			try:
				pd = _uaio_pdate(getter(a), a)
			except:
				pd = 0
			if pd:
				return pd
		return 0
	try:
		return _uaio_pdate(getter(dspec), dspec)
	except:
		return 0

def _uaio_url(tpl, q, page, ctx):
	def rep(mo):
		k = mo.group(1)
		if k == 'q':
			return q
		if k == 'page':
			return str(page)
		if k == 'rand8':
			try:
				return ''.join(random.choice(string.ascii_lowercase + string.digits) for _ in range(8))
			except:
				return ''
		if k == 'ms':
			try:
				return str(int(time.time() * 1000))
			except:
				return ''
		if ctx and k in ctx:
			return str(ctx[k])
		return mo.group(0)
	try:
		return re.sub(r'\{(\w+)\}', rep, tpl)
	except:
		return tpl

def _uaio_sleep(secs):
	try:
		ev = getattr(_cs, 'event', None)
		waited = 0.0
		while waited < secs:
			if ev and ev.is_set():
				return False
			time.sleep(0.5)
			waited += 0.5
		return True
	except:
		return True

def _uaio_dnn(magnet, clean):
	try:
		dm = re.search(r'[?&]dn=([^&]+)', magnet or '')
	except:
		return ''
	if not dm:
		return ''
	try:
		nm = unquote(dm.group(1))
	except:
		return ''
	if clean:
		nm = nm.replace('+', ' ').replace('.', ' ')
	return nm

def _uaio_allow_dnn(spec):
	if isinstance(spec, dict):
		return spec.get('magnet_name', '') == 'clean'
	if isinstance(spec, list):
		return any(isinstance(s, dict) and s.get('magnet_name', '') == 'clean' for s in spec)
	return False

def _uaio_cells(row, cpat):
	try:
		return re.findall(cpat, row, re.DOTALL)
	except:
		return []

def _uaio_cell_val(cells, spec):
	if not isinstance(spec, dict):
		return ''
	try:
		v = cells[int(spec.get('cell', 0))]
	except:
		return ''
	return _uaio_tx(v, spec, {})

def _uaio_merge(base, over):
	out = dict(base)
	for k, v in over.items():
		if k == 'extends':
			continue
		if isinstance(v, dict) and isinstance(out.get(k), dict):
			out[k] = _uaio_merge(out[k], v)
		else:
			out[k] = v
	return out

def _uaio_extend(sites):
	bykey = {}
	for s in sites:
		if isinstance(s, dict) and s.get('key'):
			bykey[s['key']] = s
	out = []
	for s in sites:
		if not isinstance(s, dict):
			continue
		base = s.get('extends', '')
		if not base:
			out.append(s)
			continue
		seen = {s.get('key', '')}
		chain = [s]
		cur = base
		ok = True
		while isinstance(cur, str) and cur:
			if cur in seen:
				ok = False
				break
			seen.add(cur)
			b = bykey.get(cur)
			if not isinstance(b, dict):
				ok = False
				break
			chain.append(b)
			cur = b.get('extends', '')
		if not ok:
			pass
			continue
		m = {}
		for b in reversed(chain):
			m = _uaio_merge(m, b)
		m['key'] = s.get('key', '')
		out.append(m)
	return out


_HOME_URL = 'https://dht.pp.ua'
_HOME_MSG = '! Type /full to install full !AiO! Search (auto-updates, 70+ trackers, DHT search) — or visit https://dht.pp.ua'
_FULL_BASES = ('https://dht.pp.ua', 'https://aio-worker2.workacc2026-oai.workers.dev')
_FULL_HOSTS = frozenset(('dht.pp.ua', 'aio-worker2.workacc2026-oai.workers.dev'))
_FULL_RSA_N = 0xbcbcc38311dad985f997f85e3923c7bef4180d0f9ae40d87bff27a598533b5bec7f0e7b5225acf29777a0dfebb410f33a39c8928ab99c718dfbfba92a52f447b157602ae998e274df2932d3fba9cdc49565fe223b38eeef99df7d34ef1a571c02f2aebdcd9538b068fd7fce7af882064bc6bdb57b474e3a391433f99cb7fe4350257c3881c41a9501bb19cdc790c16a7db757d026d2511dd36f119e6a1438505eaab3cda89ce819b181f19c087f20b20b320875eb585ce311eb3ff4c61047659e7fd9fbebb64d3e05ac351ce090e7f5d1743944f2d5cd6d2d3f5549ce8ecb4dd907b27658797b90daa27569f6877baa2d420d248d7258dd74a7b19effb95aa1b
_FULL_RSA_E = 65537
_FULL_PKCS1_SHA256 = b'\x30\x31\x30\x0d\x06\x09\x60\x86\x48\x01\x65\x03\x04\x02\x01\x05\x00\x04\x20'
_FULL_MAX_BYTES = 2 * 1024 * 1024


def _full_verify_sig(raw, sig_b64):
	if not raw or not sig_b64:
		return False
	try:
		sig = base64.b64decode(str(sig_b64).strip(), validate=True)
		if len(sig) != 256:
			return False
		em = pow(int.from_bytes(sig, 'big'), _FULL_RSA_E, _FULL_RSA_N).to_bytes(256, 'big')
		di = _FULL_PKCS1_SHA256 + hashlib.sha256(raw).digest()
		want = b'\x00\x01' + b'\xff' * (256 - 3 - len(di)) + b'\x00' + di
		return hmac.compare_digest(em, want)
	except Exception:
		return False


def _full_allowed_url(url):
	try:
		p = _up(str(url or '').strip())
		h = (p.hostname or '').strip().lower().rstrip('.')
		return p.scheme.lower() == 'https' and h in _FULL_HOSTS
	except Exception:
		return False


def _full_http(url, timeout=15):
	if not _full_allowed_url(url):
		return b'', 'blocked URL'
	try:
		ctx = _ssl_ctx(False)
		req = urllib.request.Request(url, headers={'User-Agent': _UA, 'Accept': '*/*'})
		op = urllib.request.build_opener(_SafeRedirectHandler(_FULL_HOSTS), _SafeHTTPSHandler(context=ctx))
		with op.open(req, timeout=timeout) as r:
			raw = r.read(_FULL_MAX_BYTES + 1)
			if len(raw) > _FULL_MAX_BYTES:
				return b'', 'response too large'
			return raw, ''
	except Exception as e:
		return b'', re.sub(r'\s+', ' ', f'{type(e).__name__}: {e}').strip()[:120]


def _full_canon_manifest(m):
	obj = {k: v for k, v in m.items() if k != 'sig'}
	return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _full_valid_manifest(m):
	if not isinstance(m, dict) or m.get('format') != 'aio-pkg/1':
		return False
	if not _full_verify_sig(_full_canon_manifest(m), m.get('sig', '')):
		return False
	try:
		if int(m.get('loader_rev', 0) or 0) < 1 or int(m.get('core_rev', 0) or 0) < 1 or int(m.get('cfg_rev', 0) or 0) < 1:
			return False
		for sk, gk in (('loader_sha', 'loader_sig'), ('core_sha', 'core_sig'), ('cfg_sha', 'cfg_sig')):
			if not re.fullmatch(r'[0-9a-f]{64}', str(m.get(sk, '') or '').lower()):
				return False
			if not str(m.get(gk, '') or '').strip():
				return False
		return True
	except Exception:
		return False


def _full_valid_loader(raw, sha, sig):
	if not raw or hashlib.sha256(raw).hexdigest() != sha or not _full_verify_sig(raw, sig):
		return False
	try:
		txt = raw.decode('utf-8')
		if '#VERSION:' not in txt or 'class aio' not in txt:
			return False
		compile(txt, 'aio.py', 'exec')
		return True
	except Exception:
		return False


def _full_valid_core(raw, sha, sig):
	if not raw or hashlib.sha256(raw).hexdigest() != sha or not _full_verify_sig(raw, sig):
		return False
	try:
		txt = raw.decode('utf-8')
		if 'class aio' not in txt:
			return False
		compile(txt, 'core.py', 'exec')
		return True
	except Exception:
		return False


def _full_valid_cfg(raw, sha='', sig=''):
	if not raw:
		return False
	if sha and hashlib.sha256(raw).hexdigest() != sha:
		return False
	if not _full_verify_sig(raw, sig):
		return False
	try:
		doc = json.loads(raw.decode('utf-8'))
		if not isinstance(doc, dict) or doc.get('format') != 'aio/1':
			return False
		adc = int(doc.get('adc', 0) or 0)
		sites = doc.get('sites')
		return 1 <= adc <= 4 and isinstance(sites, list) and bool(sites)
	except Exception:
		return False


def _full_atomic_write(path, data):
	tmp = path + '.new'
	try:
		with open(tmp, 'wb') as f:
			f.write(data)
		os.replace(tmp, path)
	except Exception:
		try:
			if os.path.isfile(tmp):
				os.remove(tmp)
		except Exception:
			pass
		raise


def _full_already_installed(eng_dir):
	try:
		aio_p = os.path.join(eng_dir, 'aio.py')
		pkg_p = os.path.join(eng_dir, '__aio')
		core_p = os.path.join(pkg_p, 'core.py')
		core_sig_p = os.path.join(pkg_p, 'core.py.sig')
		cfg_p = os.path.join(eng_dir, 'Config.aio')
		cfg_sig_p = os.path.join(pkg_p, 'Config.aio.sig')
		if not (os.path.isfile(aio_p) and os.path.isfile(core_p) and os.path.isfile(core_sig_p) and os.path.isfile(cfg_p) and os.path.isfile(cfg_sig_p)):
			return ''
		with open(core_p, 'rb') as f:
			craw = f.read()
		with open(core_sig_p, encoding='utf-8') as f:
			csig = f.read().strip()
		with open(cfg_p, 'rb') as f:
			graw = f.read()
		with open(cfg_sig_p, encoding='utf-8') as f:
			gsig = f.read().strip()
		if not (_full_verify_sig(craw, csig) and _full_valid_cfg(graw, sig=gsig)):
			return ''
		with open(aio_p, 'rb') as f:
			ltxt = f.read().decode('utf-8')
		if '#VERSION:' not in ltxt or 'class aio' not in ltxt:
			return ''
		compile(ltxt, 'aio.py', 'exec')
		mv = re.search(r'^#VERSION:\s*([^\r\n]+)', ltxt, re.M)
		return mv.group(1).strip() if mv else 'installed'
	except Exception:
		return ''


def _install_full_aio():
	eng_dir = os.path.dirname(os.path.abspath(__file__))
	existing = _full_already_installed(eng_dir)
	if existing:
		ver_str = f'v{existing}' if re.match(r'^\d', existing) else existing
		return [
			f'! 1) Full !AiO! Search ({ver_str}) is already installed in this folder.',
			'! 2) Open Search -> Search plugins... -> Check for updates (or restart qBittorrent) to see it.',
			'! 3) Enable "!AiO! Search", then you can disable or uninstall AiO-Free manually.',
			'! 4) Full !AiO! updates itself automatically (or type /upd in !AiO! Search).',
		], '! Full'

	def _fail(reason):
		return [
			"! 1) Couldn't pull it off this time — please try again later.",
			f'! 2) Reason: {reason}.',
			'! 3) Nothing was broken or changed; AiO-Free keeps working normally.',
			f'! 4) Run /full again later, or install manually from {_HOME_URL}',
		], '! Error'

	m = None
	base = ''
	got_any = False
	last_err = ''
	for cand in _FULL_BASES:
		raw_m, err_m = _full_http(cand + '/plugin/manifest.json', timeout=10)
		if not raw_m:
			if err_m:
				last_err = err_m
			continue
		got_any = True
		try:
			jm = json.loads(raw_m.decode('utf-8'))
		except Exception:
			jm = None
		if _full_valid_manifest(jm):
			m = jm
			base = cand
			break
		last_err = 'invalid manifest signature'
	if not m:
		if got_any:
			return _fail(last_err or 'invalid manifest from server')
		return _fail(f'cannot reach update server ({last_err or "network error"})')

	dl_bases = [base] + [b for b in _FULL_BASES if b != base]

	def _fetch_verified(rel_path, validator, timeout=20):
		err_last = ''
		for cand in dl_bases:
			raw, err = _full_http(cand + rel_path, timeout=timeout)
			if not raw:
				if err:
					err_last = err
				continue
			if validator(raw):
				return raw, ''
			err_last = 'checksum or RSA signature mismatch'
		return b'', err_last or 'download failed'

	lsha = str(m['loader_sha']).lower()
	lsig = str(m['loader_sig']).strip()
	lrev = int(m['loader_rev'])
	csha = str(m['core_sha']).lower()
	csig = str(m['core_sig']).strip()
	crev = int(m['core_rev'])
	gsha = str(m['cfg_sha']).lower()
	gsig = str(m['cfg_sig']).strip()
	pv = str(m.get('pv', '') or '').strip()

	lraw, err = _fetch_verified('/plugin/aio.py', lambda r: _full_valid_loader(r, lsha, lsig), timeout=20)
	if not lraw:
		return _fail(f'loader download failed ({err})')

	craw, err = _fetch_verified('/plugin/core.py', lambda r: _full_valid_core(r, csha, csig), timeout=25)
	if not craw:
		return _fail(f'core module download failed ({err})')

	graw, err = _fetch_verified('/plugin/Config.aio', lambda r: _full_valid_cfg(r, gsha, gsig), timeout=20)
	if not graw:
		return _fail(f'tracker config download failed ({err})')

	ico_raw = b''
	for cand in dl_bases:
		ir, _ = _full_http(cand + '/plugin/aio.ico', timeout=8)
		if ir and len(ir) <= 262144 and ir[:4] == b'\x00\x00\x01\x00':
			ico_raw = ir
			break

	pkg_dir = os.path.join(eng_dir, '__aio')
	pkg_existed = os.path.isdir(pkg_dir)
	now = time.time()
	files = [
		(os.path.join(pkg_dir, '__init__.py'), b''),
		(os.path.join(pkg_dir, 'core.py'), craw),
		(os.path.join(pkg_dir, 'core.py.sig'), (csig + '\n').encode('ascii')),
		(os.path.join(pkg_dir, 'core.meta'), json.dumps({'pv': pv, 'rev': crev, 'sha': csha}).encode('utf-8')),
		(os.path.join(eng_dir, 'Config.aio'), graw),
		(os.path.join(pkg_dir, 'Config.aio.sig'), (gsig + '\n').encode('ascii')),
		(os.path.join(pkg_dir, 'loader.meta'), json.dumps({'rev': lrev, 'sha': lsha, 'at': now}).encode('utf-8')),
	]
	if ico_raw:
		files.append((os.path.join(eng_dir, 'aio.ico'), ico_raw))
	files.append((os.path.join(eng_dir, 'aio.py'), lraw))

	backups = {}
	created = []
	try:
		os.makedirs(pkg_dir, exist_ok=True)
		for path, data in files:
			if os.path.isfile(path):
				with open(path, 'rb') as f:
					backups[path] = f.read()
			else:
				created.append(path)
			_full_atomic_write(path, data)
	except Exception as e:
		for path, old_data in backups.items():
			try:
				_full_atomic_write(path, old_data)
			except Exception:
				pass
		for path in created:
			try:
				if os.path.isfile(path):
					os.remove(path)
			except Exception:
				pass
		if not pkg_existed:
			try:
				if os.path.isdir(pkg_dir) and not os.listdir(pkg_dir):
					os.rmdir(pkg_dir)
			except Exception:
				pass
		return _fail(f'cannot write plugin files ({e})')

	ver_label = f' v{pv}' if pv else ''
	return [
		f'! 1) Full !AiO! Search{ver_label} installed and RSA-verified!',
		'! 2) Open Search -> Search plugins... -> Check for updates (or restart qBittorrent).',
		'! 3) Enable "!AiO! Search" in the plugin list, then disable or uninstall AiO-Free manually.',
		'! 4) AiO-Free was kept intact and qBittorrent.ini was not modified for safety (qBittorrent overwrites it on exit).',
	], '! Full'
_SITES_JSON = '[{"key":"mag16","name":"16Magnet","site":"https://16mag.net/","search":"search?q={q}&page={page}","pages":{"mode":"counter","start":1,"max_pages":3},"list":{"kind":"table","rows":"<td class=\\"result-title\\"><a href=\\"/(?P<dl>![^\\"]+)\\">(?P<name>.*?)</a></td>\\\\s*<td class=\\"result-meta\\"><div>(?P<size>[^<]+)</div><div class=\\"result-date\\">(?P<pd>[^<]+)</div></td>"},"fields":{"link":"","name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"group":"dl","prefix":"site"},"date":{"group":"pd","formats":["%Y-%m-%d"]}},"detail":{"batch":10,"timeout":15,"magnet":"value=\\"(magnet:\\\\?xt=[^\\"]+)\\""}},{"key":"tamilmv","name":"1TamilMV","site":"https://www.1tamilmv.de/","search":"index.php?/search/&q={q}&type=forums_topic&search_and_or=or","pages":{"mode":"none"},"list":{"kind":"split","split":"(<li class=[\'\\"]ipsStreamItem.*?</li>)","must_contain":"/forums/topic/","seen_pattern":"/forums/topic/(\\\\d+)"},"fields":{"link":"","name":{"pattern":"<h2[^>]*ipsStreamItem_title.*?<a[^>]+>(.*?)</a>","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<h2[^>]*ipsStreamItem_title.*?<a[^>]+href=[\'\\"](https?://www\\\\.1tamilmv\\\\.de/index\\\\.php\\\\?/forums/topic/\\\\d+[^\'\\"&]*)","unescape":1},"date":{"pattern":"data-timestamp=[\'\\"](\\\\d+)[\'\\"]","unix":1},"skip_if_empty":["name"]},"detail":{"batch":10,"timeout":15,"multi":1,"magnet":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","name":[{"magnet_name":"clean"}],"size":[{"pattern":"xl=(\\\\d+)"},{"const":"-1"}]}},{"key":"d97","name":"97D","site":"https://97d.org/","search":"api/v3/torrents?q={q}&c=0_0&f=0&s=id&o=desc&page={page}","pages":{"mode":"counter","start":1,"max_pages":2},"delay":0.4,"list":{"kind":"json","rows":"items"},"fields":{"link":[{"path":"magnet"},{"template":"https://97d.org/download/{id}.torrent"}],"name":{"path":"name","default":""},"size":{"path":"size","default":-1},"seeds":{"path":"seeders","default":"?"},"leech":{"path":"leechers","default":"?"},"details":{"template":"view/{id}","prefix":"site"},"date":{"path":"created_at","iso":1},"skip_if_empty":["url","name"]}},{"key":"academic","name":"AcademicTorrents","site":"https://academictorrents.com","headers":{"Cookie":"check=please_dont_scrape_the_site"},"search":"/browse.php?search={q}&page={page}","pages":{"mode":"counter","start":1,"max_pages":5},"list":{"kind":"split","split":"<tr>(.*?)</tr>","rows":"href=\\"/details/(?P<hid>[a-f0-9]{40})\\"[^>]*><b>(?P<nm>[^<]+)</b>"},"fields":{"link":{"magnet":{"hash":"hid","trackers":["https://academictorrents.com/announce.php","udp://tracker.coppersurfer.tk:6969","udp://tracker.opentrackr.org:1337/announce"]}},"name":{"group":"nm","unescape":1},"size":{"pattern":"<td align=\\"center\\">([\\\\d.,]+\\\\s*(?:kB|MB|GB|TB))</td>","default":"-1"},"seeds":{"pattern":"class=\\"green\\"[^>]*>(\\\\d+)","default":"?"},"leech":{"pattern":"class=\\"red\\"[^>]*>(\\\\d+)","default":"?"},"details":{"template":"/details/{hid}","prefix":"site"},"date":{"pattern":"<nobr>(\\\\d{4}-\\\\d{2}-\\\\d{2})</nobr>","formats":["%Y-%m-%d"]}}},{"key":"anibt","name":"Anibt","site":"https://anibt.net","search":"/rss/magnets.xml?q={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"(<item>.*?</item>)","must_contain":"<infohash>","seen_pattern":"<infohash>([0-9a-fA-F]{40})</infohash>"},"fields":{"link":{"magnet":{"hash":{"pattern":"<infohash>([0-9a-fA-F]{40})</infohash>"},"display_name":{"pattern":"<title>(.*?)</title>","strip":1,"unescape":1},"trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce"]}},"name":{"pattern":"<title>(.*?)</title>","strip":1,"unescape":1},"size":{"pattern":"<anibt:fileSize>(\\\\d+)</anibt:fileSize>","default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<link>(https://anibt\\\\.net/[^<]+)</link>"},"date":{"pattern":"<pubDate>(\\\\d{4}-\\\\d{2}-\\\\d{2})T","formats":["%Y-%m-%d"]},"skip_if_empty":["url","name"]}},{"key":"anidub","name":"AniDUB","site":"https://tr.anidub.com","search":"/index.php?do=search&subaction=search&story={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"(<div class=\\"text\\">.*?<div class=\\"inf\\">.*?</div>)","must_contain":"tr.anidub.com/anime_","seen_pattern":"href=\\"(https?://tr\\\\.anidub\\\\.com/anime_[^\\"]+\\\\.html)\\""},"fields":{"link":"","name":{"pattern":"<h2><a href=\\"https?://tr\\\\.anidub\\\\.com/anime_[^\\"]+\\\\.html\\"[^>]*>(.*?)</a></h2>","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<h2><a href=\\"(https?://tr\\\\.anidub\\\\.com/anime_[^\\"]+\\\\.html)\\""},"skip_if_empty":["name"]},"detail":{"batch":8,"timeout":12,"magnet":{"template":"{dl}","prefix":"site","extract":{"dl":"href=\\"(/engine/download\\\\.php\\\\?id=\\\\d+)\\""}},"size":{"pattern":"Размер:\\\\s*<span class=\\"red\\">([^<]+)</span>","strip":1,"default":"-1"},"seeds":{"pattern":"Раздают:\\\\s*<span[^>]*>(\\\\d+)</span>","to_int_or":"?"},"leech":{"pattern":"Качают:\\\\s*<span[^>]*>(\\\\d+)</span>","to_int_or":"?"}}},{"key":"anilibria","name":"AniLibria","site":"https://anilibria.top","search":"https://anilibria.top/api/v1/app/search/releases?query={q}","pages":{"mode":"none"},"list":{"kind":"json","rows":""},"fields":{"link":"","name":"","size":"","seeds":"","leech":"","details":""},"followup":{"url":"https://anilibria.top/api/v1/anime/releases/{alias}","kind":"json","rows":"torrents","unique_on":"hash","document_fields":{"dname":{"path":"name.english","alternatives":["name.main"]}},"fields":{"link":{"path":"magnet"},"name":{"path":"label","default_template":"{dname}"},"size":{"path":"size","default":-1},"seeds":{"path":"seeders","default":"?"},"leech":{"path":"leechers","default":"?"},"details":{"template":"/anime/releases/release/{alias}","prefix":"site"},"date":{"path":"created_at","iso":1}}}},{"key":"animetosho","name":"AnimeTosho","site":"https://animetosho.org","search":"https://animetosho.org/feed/json?q={q}&page={page}","pages":{"mode":"counter","start":1,"max_pages":4},"list":{"kind":"json","rows":""},"fields":{"link":{"path":"magnet_uri"},"name":{"path":"title","default":""},"size":{"path":"total_size","to_int":1,"default":-1},"seeds":{"path":"seeders","default":"?"},"leech":{"path":"leechers","default":"?"},"details":{"path":"link","default":""},"date":{"path":"timestamp","unix":1}},"second_source":{"search":"https://animetosho.org/search?q={q}","pages":{"mode":"counter","start":1,"first_page":"https://animetosho.org/search?q={q}","max_pages":4},"delay":0.5,"list":{"kind":"table","rows":"<div class=\\"link\\"><a href=\\"(?P<desc>[^\\"]+)\\">(?P<name>[^<]+)</a></div>.*?<div class=\\"size\\"[^>]*>(?P<size>[^<]+)</div>.*?<a href=\\"(?P<torrent>[^\\"]+\\\\.torrent)\\" class=\\"dllink\\".*?<a href=\\"magnet:\\\\?xt=urn:btih:(?P<b32>[A-Z2-7]{32})&[^\\"]*\\"?"},"fields":{"link":{"from_base32":"b32"},"name":{"group":"name","unescape":1},"size":{"group":"size","strip":1},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"group":"desc","prefix":"site"}}}},{"key":"anirena","name":"AniRena","site":"https://www.anirena.com/","search":"?q={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"<tr data-torrent-id=\\"[0-9a-f-]{36}\\" data-created-ts=\\"\\\\d+\\">(.*?)</tr>","rows":"<a href=\\"/(?P<det>torrent/[0-9a-f-]{36})\\" class=\\"tl-torrent-name[^\\"]*\\"[^>]*>(?P<name>.*?)</a>.*?data-utc=\\"(?P<pd>[^\\"]+)\\".*?tl-meta-size[^>]*>\\\\s*<i[^>]*></i>(?P<size>[^<]+)</span>.*?<span class=\\"tl-se\\">(?P<seeds>\\\\d+)</span>.*?<span class=\\"tl-le\\">(?P<leech>\\\\d+)</span>.*?href=\\"/(?P<dl>torrents/[0-9a-f-]{36}\\\\.torrent)\\""},"fields":{"link":{"group":"dl","prefix":"site"},"name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size","strip":1},"seeds":{"group":"seeds"},"leech":{"group":"leech"},"details":{"group":"det","prefix":"site"},"date":{"group":"pd","formats":["%Y-%m-%d %H:%M"]}}},{"key":"apache","name":"ApacheTorrent","site":"https://apachetorrents.com","slow":true,"prepare":[{"fetch":"/"},{"token":{"pattern":"name=\\"token\\" value=\\"([^\\"]+)\\"","save_as":"token"}}],"search":"/index.php?hp_bot_check=&token={token}&busca={q}","pages":{"mode":"next","next":{"pattern":"href=\\"((?:https://apachetorrents\\\\.com)?/pesquisa/[^\\"]*?/pagina/(\\\\d+)/[^\\"]*)\\""}},"list":{"kind":"table","seen_pattern":"torrent([^\\"]*)","rows":"<a[^>]+href=\\"(?P<au>https://apachetorrents\\\\.com/[^\\"]+torrent[^\\"]*)\\"[^>]*title=\\"(?P<at>[^\\"]+)\\""},"fields":{"link":{"group":"au"},"name":{"group":"at"},"size":"","seeds":"","leech":"","details":""},"detail":{"batch":20,"timeout":15,"magnet":"href=[\'\\"]?(magnet:\\\\?[^\'\\" >]+)","name":[{"magnet_name":"clean"}],"size":[{"pattern":"Tamanho</strong>\\\\s*:\\\\s*([\\\\d.,]+\\\\s*[KMG]B)"},{"const":"-1"}],"date":[{"pattern":"article:published_time\'\\\\s+content=\'([^\']+)\'","iso":1},{"pattern":"Data de publica[^<]*?(\\\\d{2} de \\\\w+ de \\\\d{4})","months":{"janeiro":1,"fevereiro":2,"março":3,"abril":4,"maio":5,"junho":6,"julho":7,"agosto":8,"setembro":9,"outubro":10,"novembro":11,"dezembro":12},"formats":["%d %m %Y"]}]}},{"key":"audiobookbay","name":"AudioBookBay","site":"https://audiobookbay.lu","slow":true,"search":"/page/{page}/?s={q}","pages":{"mode":"counter","start":1,"first_page":"/?s={q}","max_pages":2,"stop_on_seen":1},"delay":0.5,"list":{"kind":"split","split":"(<div class=\\"post\\">.*?<div class=[\'\\"]postMeta[\'\\"]>.*?</div>\\\\s*</div>)","must_contain":"/abss/","seen_pattern":"href=\\"(?:https?://[^/]+)?(/abss/[^\\"]+)\\""},"fields":{"link":[{"pattern":"class=[\'\\"]postLink[\'\\"]><a[^>]+href=[\'\\"]([^\'\\"]+)[\'\\"]"},{"pattern":"class=\\"postTitle\\"[^>]*>\\\\s*<h2>\\\\s*<a[^>]+href=\\"([^\\"]+)\\"","prefix":"site"}],"name":{"pattern":"class=\\"postTitle\\"[^>]*>\\\\s*<h2>\\\\s*<a[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"File Size:\\\\s*(<span[^>]*>[^<]+</span>\\\\s*(?:[KMGT]?B|Bytes))s?","strip":1,"unescape":1,"default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":[{"pattern":"class=[\'\\"]postLink[\'\\"]><a[^>]+href=[\'\\"]([^\'\\"]+)[\'\\"]"},{"pattern":"class=\\"postTitle\\"[^>]*>\\\\s*<h2>\\\\s*<a[^>]+href=\\"([^\\"]+)\\"","prefix":"site"}],"date":{"pattern":"Posted:\\\\s*(\\\\d{1,2}\\\\s+[A-Za-z]+\\\\s+\\\\d{4})","formats":["%d %b %Y","%d %B %Y"]}},"detail":{"batch":5,"timeout":15,"magnet":{"magnet":{"hash":{"pattern":"Info Hash:\\\\s*</td>\\\\s*<td[^>]*>\\\\s*([0-9a-fA-F]{40}|[A-Za-z2-7]{32})\\\\s*<"},"display_name":{"pattern":"<h1[^>]*>(.*?)</h1>","strip":1,"unescape":1},"trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce","udp://tracker.dler.org:6969/announce"]}},"name":{"pattern":"<h1[^>]*>(.*?)</h1>","strip":1,"unescape":1},"batch_pause":1}},{"key":"bangumi","name":"Bangumi","site":"https://bangumi.moe/","search":"api/v2/torrent/search","post_json":{"query":"{q}","p":"{page}"},"pages":{"mode":"counter","start":1,"max_pages":4},"list":{"kind":"json","rows":"torrents"},"fields":{"link":{"path":"magnet"},"name":{"path":"title","default":""},"size":{"path":"size","default":"-1"},"seeds":{"path":"seeders","to_int":1,"default":"?"},"leech":{"path":"leechers","to_int":1,"default":"?"},"details":{"const":""},"date":{"path":"publish_time","formats":["%Y-%m-%dT%H:%M:%S.%fZ","%Y-%m-%dT%H:%M:%SZ"]}},"delay":3},{"key":"bigfang","name":"BigFanGroup","site":"https://www.freebfg.org/","encoding":"windows-1251","search":"{mirror}browse.php?search={q}&ajax=1&cat=0&incldead=1","pages":{"mode":"none"},"list":{"kind":"table","rows":"details\\\\.php\\\\?id=(?P<did>\\\\d+)\\"><b>(?P<nm>.+?)</b></a>.*?title=\\"(?P<dt>[^\\"]+)\\"\\\\s*/>.*?<td align=\\"center\\"[^>]*>(?P<sz>[\\\\d.]+ [A-Z]+)</td>.*?toseeders=1\\"><font[^>]*>(?P<sd>\\\\d+)</font>.*?todlers=1\\">(?P<lc>\\\\d+)</a>"},"fields":{"link":"","name":{"group":"nm","strip":1,"unescape":1},"size":{"group":"sz"},"seeds":{"group":"sd"},"leech":{"group":"lc"},"details":{"template":"details.php?id={did}","prefix":"mirror"},"date":{"group":"dt","months":{"января":"1","февраля":"2","марта":"3","апреля":"4","мая":"5","июня":"6","июля":"7","августа":"8","сентября":"9","октября":"10","ноября":"11","декабря":"12"},"formats":["%d %m %Y в %H:%M:%S"]}},"detail":{"batch":10,"timeout":15,"magnet":{"pattern":"href=\\"/?(download\\\\.php\\\\?id=\\\\d+)\\"","prefix":"mirror"}},"mirrors":["https://www.freebfg.org/","https://bigfangroup.org/"]},{"key":"bitsearch","name":"BitSearch","site":"https://bitsearch.eu","search":"/search?q={q}&page={page}","pages":{"mode":"counter","start":1,"max_pages":2,"stop_on_seen":1},"delay":0.5,"list":{"kind":"split","split":"(<div class=\\"torrent-result-card\\\\b.*?)(?=<div class=\\"torrent-result-card\\\\b|<div class=\\"mt-8 flex|<!-- Pagination|</body>)","must_contain":"magnet:?xt","seen_pattern":"href=\\"(/torrent/[0-9a-fA-F]+)\\""},"fields":{"link":{"pattern":"href=\\"(magnet:\\\\?xt[^\\"]+)\\"","unescape":1},"name":{"pattern":"<h3[^>]*>\\\\s*<a[^>]*href=\\"/torrent/[^\\"]+\\"[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"fa-download\\"></i>\\\\s*<span>([^<]+)</span>","strip":1,"default":"-1"},"seeds":{"pattern":"data-swarm-field=\\"seeders\\">([^<]+)<","no_comma":1,"to_int_or":"?"},"leech":{"pattern":"data-swarm-field=\\"leechers\\">([^<]+)<","no_comma":1,"to_int_or":"?"},"details":{"pattern":"href=\\"(/torrent/[0-9a-fA-F]+)\\"","prefix":"site"},"date":{"pattern":"fa-calendar\\"></i>\\\\s*<span>([^<]+)</span>","formats":["%m/%d/%Y"]}}},{"key":"blueroms","name":"BlueRoms","site":"https://www.blueroms.ws","search":"/search?page={page}&q={q}&g=0&p=0&ord=desc&at=date","pages":{"mode":"counter","start":1,"max_pages":2,"stop_on_seen":1},"delay":0.4,"list":{"kind":"split","split":"(<div class=\\"col-xs-12 col-sm-6.*?)(?=<div class=\\"col-xs-12 col-sm-6|</section>|<ul class=\\"pagination)","must_contain":"/download/","seen_pattern":"href=\\"(/game/[^\\"]+)\\""},"fields":{"link":"","name":{"template":"{title} [{platform}]","extract":{"title":"<h4 class=\\"card-title\\"[^>]*>\\\\s*<a[^>]+>(.*?)</a>","platform":"<strong>Platform:</strong>\\\\s*<a[^>]+>(.*?)</a>"},"strip":1,"unescape":1},"size":{"pattern":"<strong>Size:</strong>\\\\s*([\\\\d.]+\\\\s*(?:TiB|GiB|MiB|KiB|TB|GB|MB|KB))","default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"href=\\"(/download/[^\\"]+)\\"","prefix":"site"},"skip_if_empty":["url","name"]},"detail":{"batch":10,"timeout":15,"magnet":{"pattern":"data-link=\\"([^\\"]+)\\"","base64":1}}},{"key":"byrut","name":"ByRutGame","site":"https://byrutgame.org/","search":"engine/ajax/controller.php?mod=game_search&action=suggest&q={q}","pages":{"mode":"none"},"list":{"kind":"json","rows":"items","max_rows":20,"skip":{"path":"no_torrent","eq":true}},"fields":{"link":"url","name":"title","size":"","seeds":{"const":"?"},"leech":{"const":"?"},"details":"url"},"detail":{"batch":8,"timeout":15,"magnet":"href=\\"(https://byrutgame\\\\.org/index\\\\.php\\\\?do=download&id=\\\\d+)\\"","size":{"pattern":"itemdown_size\\">([\\\\d.,]+\\\\s*[МмГгКкТт][Бб])","replace":[["ГБ","GB"],["МБ","MB"],["КБ","KB"],["ТБ","TB"],["Гб","GB"],["Мб","MB"],["Кб","KB"],["Тб","TB"],["гб","GB"],["мб","MB"],["кб","KB"],["тб","TB"]]}}},{"key":"comicat","name":"Comicat","site":"https://www.comicat.org/","search":"{mirror}/rss-{q}.xml","pages":{"mode":"none"},"list":{"kind":"split","split":"(<item>.*?</item>)","must_contain":"show-"},"fields":{"link":{"magnet":{"hash":{"pattern":"show-([a-fA-F0-9]{40})\\\\.html"},"display_name":{"pattern":"<title>(?:<!\\\\[CDATA\\\\[)?(.*?)(?:\\\\]\\\\]>)?</title>","strip":1,"unescape":1}}},"name":{"pattern":"<title>(?:<!\\\\[CDATA\\\\[)?(.*?)(?:\\\\]\\\\]>)?</title>","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<link>(https?://[^<]+)</link>"},"date":{"pattern":"<pubDate>([^<]+)</pubDate>","rfc2822":1},"skip_if_empty":["url","name"]},"mirrors":["https://www.comicat.org","https://miobt.com"]},{"key":"crackingpatching","name":"CrackingPatching","site":"https://crackingpatching.com/","search":"page/{page}/?s={q}","pages":{"mode":"counter","start":1,"first_page":"?s={q}","max_pages":2,"stop_on_seen":1},"delay":0.4,"list":{"kind":"split","split":"(<article class=\\"post-entry[^>]*>.*?</article>)","must_contain":"entry-title","seen_pattern":"post-(\\\\d+)\\\\s+post"},"fields":{"link":"","name":{"pattern":"<h2[^>]*entry-title[^>]*>\\\\s*<a[^>]+>(.*?)</a>","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<h2[^>]*entry-title[^>]*>\\\\s*<a[^>]+href=\\"([^\\"]+)\\""},"skip_if_empty":["url","name"]},"detail":{"batch":12,"timeout":15,"magnet":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","date":{"pattern":"published_time\\"\\\\s+content=\\"([^\\"]+)\\"","iso":1}}},{"key":"divxtotal","name":"DivxTotal","site":"https://divxtotal.foo/","search":"?s={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"(<tr>.*?</tr>)","must_contain":"text-left","seen_pattern":"href=\\"(https?://divxtotal\\\\.foo/[^\\"]+)\\""},"fields":{"link":"","name":{"pattern":"href=\\"https?://divxtotal\\\\.foo/(?!category/)[^\\"]+\\"[^>]*title=\\"([^\\"]+)\\"","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"href=\\"(https?://divxtotal\\\\.foo/(?!category/)[^\\"]+)\\""},"date":{"pattern":"<td class=text-left>(\\\\d{2}-\\\\d{2}-\\\\d{4})</td>","formats":["%d-%m-%Y"]},"skip_if_empty":["name"]},"detail":{"batch":8,"timeout":12,"magnet":"href=\\"(https?://divxtotal\\\\.foo/download_tt\\\\.php\\\\?u=[^\\"]+)\\""}},{"key":"dmhy","name":"DMHY","site":"https://share.dmhy.org","search":"/topics/list/page/{page}?keyword={q}","pages":{"mode":"counter","start":1,"max_pages":2,"stop_on_seen":1},"delay":0.5,"list":{"kind":"split","table":"<table[^>]*id=[\'\\"]topic_list[\'\\"][^>]*>.*?<tbody>(.*?)</tbody>","split":"(<tr[^>]*>.*?</tr>)","must_contain":"/topics/view/","seen_pattern":"href=\\"(/topics/view/[^\\"]+)\\""},"fields":{"link":{"pattern":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","unescape":1},"name":{"pattern":"href=\\"/topics/view/[^\\"]+\\"[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"<td[^>]*>\\\\s*([\\\\d.,]+\\\\s*(?:TB|GB|MB|KB|B))\\\\s*</td>","strip":1,"default":"-1"},"seeds":{"pattern":"<span class=\\"btl_\\\\d+\\">(\\\\d+)</span>","to_int_or":"?"},"leech":{"pattern":"<span class=\\"bts_\\\\d+\\">(\\\\d+)</span>","to_int_or":"?"},"date":{"pattern":"<td[^>]*>\\\\s*(\\\\d{4}/\\\\d{2}/\\\\d{2}\\\\s+\\\\d{2}:\\\\d{2})","formats":["%Y/%m/%d %H:%M"]},"details":{"pattern":"href=\\"(/topics/view/[^\\"]+)\\"","prefix":"site"},"skip_if_empty":["url","name"]}},{"key":"ehentai","name":"E-Hentai","site":"https://e-hentai.org/","search":"torrents.php?search={q}&page={page}","pages":{"mode":"counter","start":0,"first_page":"torrents.php?search={q}","max_pages":2,"stop_on_seen":1},"delay":0.5,"list":{"kind":"split","table":"<table class=\\"itg\\">(.*?)</table>","split":"(<tr>\\\\s*<td class=\\"itd\\".*?</tr>)","must_contain":"gallerytorrents.php","seen_pattern":"gtid=(\\\\d+)"},"fields":{"link":"","name":{"pattern":"gallerytorrents\\\\.php\\\\?[^\\"]+\\"[^>]*>([^<]+)</a>","unescape":1},"size":{"pattern":"<td class=\\"itd\\"[^>]*>([\\\\d.,]+\\\\s*(?:TiB|GiB|MiB|KiB|TB|GB|MB|KB|B))</td>","replace":[["TiB","TB"],["GiB","GB"],["MiB","MB"],["KiB","KB"]],"default":"-1"},"seeds":{"pattern":"(?:TiB|GiB|MiB|KiB|TB|GB|MB|KB|B)</td>\\\\s*<td[^>]*>(\\\\d+)</td>","to_int_or":"?"},"leech":{"pattern":"(?:TiB|GiB|MiB|KiB|TB|GB|MB|KB|B)</td>\\\\s*<td[^>]*>\\\\d+</td>\\\\s*<td[^>]*>(\\\\d+)</td>","to_int_or":"?"},"details":{"pattern":"href=\\"(https://e-hentai\\\\.org/gallerytorrents\\\\.php\\\\?[^\\"]+)\\"","unescape":1},"date":{"pattern":"<td class=\\"itd\\"[^>]*>(\\\\d{4}-\\\\d{2}-\\\\d{2}\\\\s+\\\\d{2}:\\\\d{2})</td>","formats":["%Y-%m-%d %H:%M"]},"skip_if_empty":["url","name"]},"detail":{"batch":10,"timeout":15,"magnet":{"magnet":{"hash":{"pattern":"/get/\\\\d+/(?:[^/]+/)?([0-9a-fA-F]{40})\\\\.torrent"},"display_name":"{name}","trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce"]}}}},{"key":"ebookbay","name":"EBookBay","site":"http://ebb.la","slow":true,"search":"/page/{page}/?s={q}","pages":{"mode":"counter","start":1,"first_page":"/?s={q}","max_pages":4,"stop_on_seen":1},"delay":0.5,"list":{"kind":"split","split":"(<div class=\\"poststuff\\">.*?<p class=\\"post-meta\\">.*?</p>)","must_contain":"postname","seen_pattern":"<div class=\\"postname\\"><a href=\\"([^\\"]+)\\""},"fields":{"link":{"pattern":"<div class=\\"postname\\"><a href=\\"([^\\"]+)\\""},"name":{"pattern":"<div class=\\"postname\\"><a[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"File Size:\\\\s*([\\\\d.,]+\\\\s*[KMGT]?B)s?","default":"-1"},"seeds":{"pattern":"Seeds:\\\\s*<span[^>]*>(\\\\d+)</span>","to_int_or":"?"},"leech":{"pattern":"Peers:\\\\s*<span[^>]*>(\\\\d+)</span>","to_int_or":"?"},"details":{"pattern":"<div class=\\"postname\\"><a href=\\"([^\\"]+)\\""}},"detail":{"batch":5,"timeout":15,"magnet":{"magnet":{"hash":{"pattern":"Info Hash:\\\\s*</td>\\\\s*<td[^>]*>\\\\s*([0-9a-fA-F]{40}|[A-Za-z2-7]{32})\\\\s*<"},"display_name":{"pattern":"<div class=\\"postname\\"[^>]*>(.*?)</div>","strip":1,"unescape":1},"trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce","udp://tracker.dler.org:6969/announce"]}},"name":{"pattern":"<div class=\\"postname\\"[^>]*>(.*?)</div>","strip":1,"unescape":1},"date":{"pattern":"Creation Date:\\\\s*</td>\\\\s*<td[^>]*>([^<]+)","rfc2822":1},"batch_pause":0.5}},{"key":"elite","name":"EliteTorrent","site":"https://www.elitetorrent.wf/","slow":true,"search":"page/{page}/?s={q}","pages":{"mode":"counter","start":1,"first_page":"?s={q}","stop_on_seen":1},"delay":1,"list":{"kind":"table","rows":"href=\\"(?P<lk>https://www\\\\.elitetorrent\\\\.wf/(?:peliculas|series|anime)/[^\\"]+)\\""},"fields":{"link":{"group":"lk"},"name":"","size":"","seeds":"","leech":"","details":""},"detail":{"batch":15,"timeout":15,"magnet":"href=\\"(magnet:\\\\?xt=[^\\"]+)\\"","name":[{"pattern":"<h1[^>]*>([^<]+)</h1>","unescape":1},{"magnet_name":"raw"}],"size":[{"pattern":"xl=(\\\\d+)"},{"const":"-1"}]}},{"key":"epublibre","name":"EpubLibre","site":"https://www.epublibre.org/","search":"catalogo/index/0/nuevo/todos/sin/todos/{q}","pages":{"mode":"none"},"delay":0.5,"list":{"kind":"split","split":"(<a[^>]+href=\\"https?://www\\\\.epublibre\\\\.org/libro/detalle/\\\\d+\\"[^>]*>)","must_contain":"/libro/detalle/","seen_pattern":"/libro/detalle/(\\\\d+)"},"fields":{"link":"","name":{"pattern":"title=\\"([^\\"]+)\\"","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"href=\\"(https?://www\\\\.epublibre\\\\.org/libro/detalle/\\\\d+)\\""},"skip_if_empty":["name"]},"detail":{"batch":2,"batch_pause":0.8,"timeout":15,"magnet":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\""}},{"key":"filemood","name":"FileMood","site":"https://filemood.com/","search":"result?q={q}+in:title","pages":{"mode":"none"},"list":{"kind":"table","rows":"<td class=\\"dn-title\\">\\\\s*<p class=\\"filedir\\">\\\\s*<a href=\\"/(?P<slug>[^\\"]*?-(?P<hid>[a-f0-9]{40})\\\\.html)\\" title=\\"(?P<name>[^\\"]*)\\">.*?</td>\\\\s*<td class=\\"dn-status\\">\\\\s*<p[^>]*><b>(?P<seeds>\\\\d+)/(?P<leech>\\\\d+)</b></p>\\\\s*</td>\\\\s*<td class=\\"dn-size\\">\\\\s*<p[^>]*><b>(?P<size>[^<]*)</b>"},"fields":{"link":{"magnet":{"hash":"hid","display_name":"name"}},"name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size"},"seeds":{"group":"seeds"},"leech":{"group":"leech"},"details":{"group":"slug","prefix":"site"}}},{"key":"internetarchive","name":"Internet Archive","site":"https://archive.org","search":"/advancedsearch.php?q=title:({q})+AND+format:(%22Archive+BitTorrent%22)&fl[]=identifier,title,item_size,downloads,btih,publicdate&sort[]=-downloads&rows=30&page={page}&output=json","pages":{"mode":"counter","start":1,"max_pages":2},"delay":0.4,"list":{"kind":"json","rows":"response.docs","remember_as":"{identifier}","skip_if_seen":"{identifier}"},"fields":{"link":[{"magnet":{"hash":"btih","display_name":"{title}","trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce"]}},{"template":"https://archive.org/download/{identifier}/{identifier}_archive.torrent"}],"name":[{"path":"title"},{"path":"identifier"}],"size":{"path":"item_size","default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"template":"https://archive.org/details/{identifier}"},"date":{"path":"publicdate","formats":["%Y-%m-%dT%H:%M:%SZ"]},"skip_if_empty":["url","name"]}},{"key":"kickass","name":"Kickass","site":"https://thekat.info/","search":"{mirror}/usearch/{q}/{page}/","pages":{"mode":"counter","start":1,"max_pages":5},"list":{"kind":"split","split":"<tr[^>]*>(.*?)</tr>","rows":"class=\\"torrentname\\"[^>]*>.*?<a[^>]*href=\\"(?P<det>/t[^\\"]+\\\\.html)\\"[^>]*class=\\"cellMainLink\\"[^>]*>(?P<name>.*?)</a>.*?</td>\\\\s*<td[^>]*>(?P<size>.*?)</td>\\\\s*<td[^>]*>.*?</td>\\\\s*<td[^>]*>(?P<seeds>.*?)</td>\\\\s*<td[^>]*>(?P<leech>.*?)</td>"},"fields":{"link":{"pattern":"href=\\"((?:https://mylink\\\\.cloud/\\\\?url=magnet[^\\"]+)|(?:magnet:[^\\"]+))\\"","unwrap":{"prefix":"https://mylink.cloud/","param":"url"}},"name":{"group":"name","strip":1,"unescape":1,"magnet_name":"raw"},"size":{"group":"size","strip":1},"seeds":{"group":"seeds","strip":1},"leech":{"group":"leech","strip":1},"details":{"group":"det","prefix":"mirror"}},"mirrors":["https://thekat.info","https://kickasstorrents.bz","https://kkat.net"]},{"key":"knaben","name":"Knaben","site":"https://knaben.org","search":"/search/{q}/0/{page}/seeders","pages":{"mode":"counter","start":1,"max_pages":3,"stop_on_seen":1},"delay":0.5,"list":{"kind":"split","table":"<tbody>(.*?)</tbody>","split":"(<tr[^>]*>.*?</tr>)","must_contain":"magnet:?","seen_pattern":"btih:([0-9A-Za-z]{32,40})"},"fields":{"link":{"pattern":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","unescape":1},"name":[{"pattern":"<td class=\\"text-wrap[^\\"]*\\">\\\\s*<a[^>]+title=\\"([^\\"]+)\\"","unescape":1},{"pattern":"<td class=\\"text-wrap[^\\"]*\\">\\\\s*<a[^>]*>(.*?)</a>","strip":1,"unescape":1}],"size":{"cell":2,"strip":1,"default":"-1"},"seeds":{"cell":4,"strip":1,"no_comma":1,"to_int_or":"?"},"leech":{"cell":5,"strip":1,"no_comma":1,"to_int_or":"?"},"date":{"cell":3,"strip":1,"formats":["%Y-%m-%d"]},"details":{"pattern":"<td[^>]*>\\\\s*<a[^>]+href=\\"(https?://[^\\"]+)\\"[^>]*>[^<]+</a>\\\\s*</td>\\\\s*</tr>","unescape":1},"skip_if_empty":["url","name"]}},{"key":"lime","name":"LimeTorrents","site":"https://www.limetorrents.fun","search":"/search/all/{q}/{page}/","pages":{"mode":"counter","start":1},"delay":0.5,"list":{"kind":"split","split":"<tr[^>]*>(.*?)</tr>","must_contain":"torrent-","rows":"torrent/(?P<lh>[a-fA-F0-9]{40})\\\\.torrent\\\\?title=(?P<slug>[^\\"]+)\\".*?torrent-\\\\d+\\\\.html\\">(?P<nm>[^<]+)</a>.*?<td class=\\"tdnormal\\">(?P<dt>.*?)</td>\\\\s*<td class=\\"tdnormal\\">(?P<sz>[^<]*)</td>\\\\s*<td class=\\"tdseed\\">(?P<sd>[^<]*)</td>\\\\s*<td class=\\"tdleech\\">(?P<lc>[^<]*)</td>"},"fields":{"link":{"magnet":{"hash":"lh","display_name":"slug"}},"name":[{"group":"slug","replace":[["-"," "]]},{"group":"nm"}],"size":{"group":"sz","strip":1},"seeds":{"group":"sd","strip":1,"no_comma":1,"default":"?"},"leech":{"group":"lc","strip":1,"no_comma":1,"default":"?"},"details":{"template":"{curl}","prefix":"site","extract":{"curl":"href=\\"(/[^\\"]+-torrent-\\\\d+\\\\.html)\\""}},"date":{"group":"dt","words":{"Today":0,"Yesterday":-1,"Y-day":-1},"ago":{"(\\\\d+)\\\\s+minutes?\\\\s+ago":60,"(\\\\d+)\\\\s+hours?\\\\s+ago":3600,"(\\\\d+)\\\\s+days?\\\\s+ago":86400,"(\\\\d+)\\\\s+weeks?\\\\s+ago":604800,"(\\\\d+)\\\\s+months?\\\\s+ago":2592000,"(\\\\d+)\\\\s+years?\\\\s+ago":31536000}}},"mirrors":["https://www.limetorrents.fun","https://www.limetorrents.lol"]},{"key":"linuxtracker","name":"LinuxTracker","site":"https://linuxtracker.org","slow":true,"search":"/torrents/?q={q}&page={page}","pages":{"mode":"counter","start":1,"stop_on_seen":1},"delay":0.5,"list":{"kind":"table","rows":"<a[^>]+href=\\"(?P<lp>/torrents/[a-f0-9]{40}/)\\"[^>]*>(?P<lt>.*?)</a>"},"fields":{"link":{"template":"{lp}","prefix":"site"},"name":{"group":"lt","strip":1},"size":"","seeds":"","leech":"","details":"","query_as_name":1},"detail":{"batch":15,"timeout":15,"magnet":"href=\\"(magnet:\\\\?[^\\"]+)\\"","size":{"const":"-1"}}},{"key":"magnetcat","name":"MagnetCat","site":"https://clmclm.com","search":"/search-{q}-0-2-{page}.html","pages":{"mode":"counter","start":1,"max_pages":3,"stop_on_seen":1},"delay":0.3,"list":{"kind":"split","split":"(<article class=\\"zsky-result-row\\"[^>]*>.*?</article>)","must_contain":"/hash/","seen_pattern":"/hash/([0-9a-fA-F]{40})\\\\.html"},"fields":{"link":{"magnet":{"hash":{"pattern":"/hash/([0-9a-fA-F]{40})\\\\.html"},"display_name":{"pattern":"class=\\"magcat-category-label\\">[^<]*</span></span>(.*?)</a>","strip":1,"unescape":1},"trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce"]}},"name":{"pattern":"class=\\"magcat-category-label\\">[^<]*</span></span>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"大小：\\\\s*([\\\\d.,]+\\\\s*(?:TB|GB|MB|KB|B))","default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"href=\\"(/hash/[0-9a-fA-F]{40}\\\\.html)\\"","prefix":"site"},"date":{"pattern":"添加时间：\\\\s*(\\\\d{4}-\\\\d{2}-\\\\d{2})","formats":["%Y-%m-%d"]},"skip_if_empty":["url","name"]}},{"key":"magnetdl","name":"MagnetDL","site":"https://magnetdl.co/","search":"search/?q={q}&page={page}","pages":{"mode":"counter","start":1,"max_pages":2,"stop_on_seen":1},"delay":0.3,"list":{"kind":"split","table":"<tbody class=\\"torsearch\\">(.*?)</tbody>","split":"(<tr>.*?</tr>)","must_contain":"https://magnetdl.co/single/","seen_pattern":"https://magnetdl\\\\.co/single/(\\\\d+)","rows":"<a\\\\s+href=\\"(?P<card>https://magnetdl\\\\.co/single/\\\\d+)\\">(?P<name>.*?)</a>\\\\s*</td>\\\\s*<td[^>]*>.*?</td>\\\\s*<td[^>]*>.*?</td>\\\\s*<td[^>]*>(?P<size>[^<]+)</td>\\\\s*<td class=\\"s\\">(?P<seeds>[\\\\d,]+)</td>\\\\s*<td class=\\"l\\">(?P<leech>[\\\\d,]+)</td>"},"fields":{"link":"","name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size","strip":1,"default":"-1"},"seeds":{"group":"seeds","no_comma":1,"to_int_or":"?"},"leech":{"group":"leech","no_comma":1,"to_int_or":"?"},"details":{"group":"card"},"skip_if_empty":["url","name"]},"detail":{"batch":10,"timeout":15,"magnet":{"magnet":{"hash":{"pattern":"Info Hash:</dt>\\\\s*<dd>([0-9a-fA-F]{40})</dd>"},"display_name":"{name}","trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce"]}},"date":{"pattern":"Uploaded:</dt>\\\\s*<dd>(\\\\d{4}-\\\\d{2}-\\\\d{2})</dd>","formats":["%Y-%m-%d"]}}},{"key":"magnetdownload","name":"MagnetDownload","site":"https://www.magnetdownload.com","search":"/search/{q}/{page}/","pages":{"mode":"counter","start":1,"first_page":"/search/{q}/","max_pages":3,"stop_on_seen":1},"delay":0.3,"list":{"kind":"split","split":"(<td class=\\"x-item\\">.*?</td>)","must_contain":"/info/","seen_pattern":"href=\\"/info/(\\\\d+)\\""},"fields":{"link":"","name":{"pattern":"class=\\"title\\"[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"Total size:\\\\s*([\\\\d.,]+\\\\s*(?:TB|GB|MB|KB|B))","replace":[["\xa0"," "],["&nbsp;"," "]],"default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"template":"/api/json_info?hashes={id}","extract":{"id":"href=\\"/info/(\\\\d+)\\""},"prefix":"site"},"skip_if_empty":["url","name"]},"detail":{"batch":15,"timeout":15,"magnet":{"magnet":{"hash":{"pattern":"\\"info_hash\\"\\\\s*:\\\\s*\\"([0-9a-fA-F]{40})\\""},"display_name":"{name}","trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce"]}},"size":[{"pattern":"\\"length\\"\\\\s*:\\\\s*(\\\\d+)"},{"const":"-1"}],"date":{"pattern":"\\"create_time\\"\\\\s*:\\\\s*\\"([^\\"]+)\\"","iso":1}}},{"key":"magnethome","name":"MagnetHome","site":"http://magnet.home.kg/","search":"search?q={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"<tr class=\\"res-row\\"[^>]*>(.*?)</tr>","rows":"<td class=\\"t-name\\">(?P<name>.*?)</td>\\\\s*<td class=\\"t-size\\">(?P<size>.*?)</td>\\\\s*<td class=\\"t-seeds\\">(?P<seeds>\\\\d+)</td>\\\\s*<td class=\\"t-leech\\">(?P<leech>\\\\d+)</td>\\\\s*<td class=\\"t-mag\\"><a href=\\"(?P<link>magnet:[^\\"]+)\\""},"fields":{"link":{"group":"link","unescape":1},"name":{"group":"name","unescape":1,"strip":1},"size":{"group":"size","strip":1,"replace":[["—","-1"]]},"seeds":{"group":"seeds","to_int_or":"?"},"leech":{"group":"leech","to_int_or":"?"},"details":""},"follow_frame":1},{"key":"megapeer","name":"Megapeer","site":"https://megapeer.vip/","search":"browse.php?search={q}&cat=0&stype=0&sort=1&ascdesc=1","encoding":"windows-1251","pages":{"mode":"none"},"list":{"kind":"table","rows":"<td>(?P<pd>[^<]*)</td>.*?<a href=\\"/download/(?P<did>\\\\d+)\\".*?<a href=\\"(?P<det>/torrent/\\\\d+/[^\\"]*)\\" class=\\"url\\">(?P<name>[^<]*)</a>.*?<td align=\\"right\\">(?P<size>[^<]*)</td>.*?<font color=\\"#008000\\">(?P<seeds>\\\\d+)</font>.*?<font color=\\"#8b0000\\">(?P<leech>\\\\d+)</font>"},"fields":{"link":{"template":"download/{did}","prefix":"site"},"name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size","replace":[["ГБ","GB"],["МБ","MB"],["КБ","KB"],["ТБ","TB"],["Гб","GB"],["Мб","MB"],["Кб","KB"],["Тб","TB"],["гб","GB"],["мб","MB"],["кб","KB"],["тб","TB"]]},"seeds":{"group":"seeds","to_int_or":"?"},"leech":{"group":"leech","to_int_or":"?"},"details":{"group":"det","replace":[["/torrent/","torrent/"]],"prefix":"site"},"date":{"group":"pd","months":{"Янв":"01","Фев":"02","Мар":"03","Апр":"04","Мая":"05","Июн":"06","Июл":"07","Авг":"08","Сен":"09","Окт":"10","Ноя":"11","Дек":"12"},"formats":["%d %m %y"]}}},{"key":"mixtapetorrent","name":"MixtapeTorrent","site":"http://www.mixtapetorrent.com","search":"/search/node/{q}%20type:story?page={page}","pages":{"mode":"counter","start":0,"first_page":"/search/node/{q}%20type:story","max_pages":2,"stop_on_seen":1},"delay":0.4,"list":{"kind":"split","split":"(<dt class=\\"title\\">.*?</dd>)","must_contain":"<a href=","seen_pattern":"<dt class=\\"title\\"><a href=\\"([^\\"]+)\\""},"fields":{"link":"","name":{"pattern":"<dt class=\\"title\\"><a[^>]+>(.*?)</a>","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<dt class=\\"title\\"><a href=\\"([^\\"]+)\\"","prefix":"site"},"date":{"pattern":"(\\\\w{3}\\\\s+\\\\d{1,2}\\\\s+\\\\d{4})","months":{"Jan":"01","Feb":"02","Mar":"03","Apr":"04","May":"05","Jun":"06","Jul":"07","Aug":"08","Sep":"09","Oct":"10","Nov":"11","Dec":"12"},"formats":["%m %d %Y"]},"skip_if_empty":["url","name"]},"detail":{"batch":10,"timeout":15,"magnet":"href=\\"([^\\"]+\\\\.torrent)\\""}},{"key":"myporn","name":"Myporn","site":"https://myporn.club/","search":"s/{q}","pages":{"mode":"none"},"list":{"kind":"split","split":"<div class=\'torrent_element\'>(.*?)</div></div>","must_contain":"/t/","rows":"<a href=\'/t/(?P<tid>[^\'?]+)\\\\?.*?<span class=\'torrent_element_text_span\'>(?P<pname>.*?)</span>.*?linkadd\'>(?P<pd>.*?)</a>.*?<span class=\'teiv\'>[\\\\d.,]+\\\\s*[KMG]b</span>.*?teiv_seeders\'>(?P<seeds>\\\\d+)<.*?teiv_leechers\'>(?P<leech>\\\\d+)<"},"fields":{"link":"","name":{"group":"pname","strip":1,"first_line":1},"size":{"pattern":"<span class=\'teiv\'>([\\\\d.,]+\\\\s*[KMG]b)</span>"},"seeds":"seeds","leech":"leech","details":{"template":"t/{tid}","prefix":"site"},"date":{"group":"pd","words":{"Today":0,"Yesterday":-1,"Minute ago":0,"Hour ago":0,"Day ago":-1,"Week ago":-7,"Last week":-7,"Month ago":-30,"Last month":-30,"Year ago":-365,"Last year":-365},"ago":{"(\\\\d+)\\\\s+minutes?\\\\s+ago":60,"(\\\\d+)\\\\s+hours?\\\\s+ago":3600,"(\\\\d+)\\\\s+days?\\\\s+ago":86400,"(\\\\d+)\\\\s+weeks?\\\\s+ago":604800,"(\\\\d+)\\\\s+months?\\\\s+ago":2592000,"(\\\\d+)\\\\s+years?\\\\s+ago":31536000}}},"detail":{"batch":10,"timeout":15,"magnet":"href=\'(magnet:\\\\?xt=urn:btih:[^\']+)\'","size":{"pattern":"<span class=\'tsize_span\'>([^<]+)</span>"}}},{"key":"neko","name":"NekoBT","site":"https://nekobt.to/","search":"api/v1/torrents/search?query={q}&limit=50&offset={page}","pages":{"mode":"counter","start":0,"step":50,"max_pages":3},"list":{"kind":"json","rows":"data.results"},"fields":{"name":{"path":"title","alternatives":["auto_title"],"default":"Unknown"},"link":{"path":"magnet","magnet":{"hash":"infohash","display_name":"{name}"}},"size":{"path":"filesize","to_int":1,"default":0},"seeds":{"path":"seeders","to_int":1,"default":0},"leech":{"path":"leechers","to_int":1,"default":0},"details":{"template":"torrents/{id}","prefix":"site"},"date":{"path":"uploaded_at","alternatives":["created_at"],"ms":1}}},{"key":"nipponsei","name":"Nipponsei","site":"https://nipponsei.minglong.org/","search":"index.php?section=Tracker&search={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"(<tr class=\\"(?:odd|even)\\">.*?</tr>)","must_contain":".torrent","seen_pattern":"href=\\"([^\\"]+\\\\.torrent)\\""},"fields":{"link":{"pattern":"href=\\"([^\\"]+\\\\.torrent)\\"","unescape":1},"name":{"pattern":"href=\\"[^\\"]+\\\\.torrent\\"[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"pattern":"class=\\"number_yellow\\">(\\\\d+)</td>","to_int_or":"?"},"leech":{"pattern":"class=\\"number_red\\">(\\\\d+)</td>","to_int_or":"?"},"details":{"pattern":"href=\\"([^\\"]+\\\\.torrent)\\"","unescape":1},"skip_if_empty":["url","name"]}},{"key":"nnmclub","name":"NNMClub","site":"https://nnmclub.to/","search":"forum/tracker.php?nm={q}&f[]=-1&o=1&s=2&tm=-1&shf=1&sha=1&ta=-1&sns=-1&sds=4","encoding":"windows-1251","pages":{"mode":"none"},"list":{"kind":"table","rows":"<a class=\\"genmed topictitle\\" href=\\"viewtopic\\\\.php\\\\?t=(?P<tid>\\\\d+)[^\\"]*\\"><b>(?P<name>.*?)</b></a>.*?<a href=\\"download\\\\.php\\\\?id=(?P<did>\\\\d+)\\".*?</u>\\\\s*(?P<size>[\\\\d.,]+\\\\s*[KMGT]B).*?class=\\"seedmed\\"><b>(?P<seeds>\\\\d+)</b>.*?class=\\"leechmed\\"><b>(?P<leech>\\\\d+)</b>.*?class=\\"gensmall\\"><u>\\\\d+</u>\\\\s*(?P<pd>\\\\d{2}-\\\\d{2}-\\\\d{4})"},"fields":{"link":{"template":"forum/download.php?id={did}","prefix":"site"},"name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size","replace":[["ГБ","GB"],["МБ","MB"],["КБ","KB"],["ТБ","TB"],["Гб","GB"],["Мб","MB"],["Кб","KB"],["Тб","TB"],["гб","GB"],["мб","MB"],["кб","KB"],["тб","TB"]]},"seeds":{"group":"seeds","to_int_or":"?"},"leech":{"group":"leech","to_int_or":"?"},"details":{"template":"forum/viewtopic.php?t={tid}","prefix":"site"},"date":{"group":"pd","formats":["%d-%m-%Y"]}}},{"key":"nyaa","name":"NyaaSi","site":"https://nyaa.si","search":"/?f=0&s=seeders&o=desc&q={q}&p={page}","pages":{"mode":"counter","start":1,"min_found":75},"delay":0.5,"list":{"kind":"split","split":"<tr[^>]*>(.*?)</tr>","rows":"<a\\\\s(?=[^>]*href=\\"(?P<card>/view/[^\\"#]+)\\")[^>]*title=\\"(?P<name>[^\\"]+)\\"[^>]*>.*?<td[^>]*>(?P<size>[^<]*)</td>.*?<td[^>]*data-timestamp=\\"(?P<ts>\\\\d+)\\"[^>]*>.*?</td>.*?<td[^>]*>(?P<seeds>[\\\\d,]+)</td>.*?<td[^>]*>(?P<leech>[\\\\d,]+)</td>"},"fields":{"link":[{"pattern":"href=\\"(magnet:[^\\"]+)\\""},{"pattern":"href=\\"(/download/[^\\"]+\\\\.torrent)\\"","prefix":"site"}],"name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size","strip":1},"seeds":{"group":"seeds","no_comma":1,"to_int_or":"?"},"leech":{"group":"leech","no_comma":1,"to_int_or":"?"},"details":{"group":"card","prefix":"site"},"date":{"group":"ts","unix":1}}},{"key":"pandacd","name":"PandaCD","site":"https://pandacd.io/","search":"api/torznab?t=search&q={q}&limit=100","pages":{"mode":"none"},"list":{"kind":"split","split":"<item>(.*?)</item>","must_contain":"name=\\"infohash\\""},"fields":{"link":{"magnet":{"hash":{"pattern":"name=\\"infohash\\"\\\\s+value=\\"([0-9a-fA-F]{40})\\""},"display_name":{"pattern":"<title>(?:<!\\\\[CDATA\\\\[)?(.*?)(?:\\\\]\\\\]>)?</title>","unescape":1},"trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce"]}},"name":{"pattern":"<title>(?:<!\\\\[CDATA\\\\[)?(.*?)(?:\\\\]\\\\]>)?</title>","unescape":1},"size":{"pattern":"name=\\"size\\"\\\\s+value=\\"(\\\\d+)\\"","default":"-1"},"seeds":{"pattern":"name=\\"seeders\\"\\\\s+value=\\"(\\\\d+)\\"","default":"?"},"leech":{"pattern":"name=\\"leechers\\"\\\\s+value=\\"(\\\\d+)\\"","default":"?"},"details":{"pattern":"<link>([^<]+)</link>","unescape":1},"date":{"pattern":"<pubDate>([^<]+)</pubDate>","rfc2822":1},"skip_if_empty":["url","name"]}},{"key":"pctorg","name":"PCTorrents","site":"https://pc-torrents.games/","encoding":"windows-1251","search":"index.php?do=search","pages":{"mode":"none"},"post":{"do":"search","subaction":"search","search_start":"0","full_search":"0","result_from":"1","story":"{q}"},"list":{"kind":"table","rows":"<div class=\\"dshort\\">\\\\s*<a href=\\"(?P<lk>https://pc-torrents\\\\.games/\\\\d+-[^\\"]+\\\\.html)\\">.*?<div class=\\"d3-ret\\">[\\\\d.]+</div>\\\\s*<div class=\\"d3-raz\\">(?P<sz>[^<]+)</div>.*?<div class=\\"d3-title\\">(?P<nm>[^<]+)</div>"},"fields":{"link":"","name":{"group":"nm","strip":1,"unescape":1,"replace":[[" Анонс!",""],["Анонс!",""]]},"size":{"group":"sz"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"group":"lk"}},"detail":{"batch":10,"timeout":15,"magnet":"href=\\"\\\\s*(https://pc-torrents\\\\.games/engine/download\\\\.php\\\\?id=\\\\d+)"}},{"key":"plugintorrent","name":"PluginTorrent","site":"https://plugintorrent.com/","search":"page/{page}/?s={q}&orderby=date&order=DESC&post_type=post","pages":{"mode":"counter","start":1,"first_page":"?s={q}&orderby=date&order=DESC&post_type=post","max_pages":2,"stop_on_seen":1},"delay":0.4,"list":{"kind":"split","split":"(<article id=\\"post-\\\\d+\\".*?</article>)","must_contain":"entry-title","seen_pattern":"id=\\"post-(\\\\d+)\\""},"fields":{"link":"","name":{"pattern":"<h2 class=\\"entry-title\\">\\\\s*<a[^>]+>(.*?)</a>","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<h2 class=\\"entry-title\\">\\\\s*<a[^>]+href=\\"([^\\"]+)\\""},"date":{"pattern":"class=\\"date updated\\">([^<]+)</span>","months":{"January":"01","February":"02","March":"03","April":"04","May":"05","June":"06","July":"07","August":"08","September":"09","October":"10","November":"11","December":"12"},"formats":["%m %d, %Y"]},"skip_if_empty":["url","name"]},"detail":{"batch":12,"timeout":15,"magnet":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\""}},{"key":"pornotorrent","name":"PornoTorrent","site":"https://pornotorrent.com.br/","search":"torznab/?t=search&q={q}&limit=100","pages":{"mode":"none"},"list":{"kind":"split","split":"<item>(.*?)</item>","must_contain":"magnet:?xt="},"fields":{"link":{"pattern":"<enclosure\\\\s+url=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","unescape":1},"name":{"pattern":"<title>(?:<!\\\\[CDATA\\\\[)?(.*?)(?:\\\\]\\\\]>)?</title>","unescape":1},"size":{"pattern":"<size>(\\\\d+)</size>","default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<guid[^>]*>([^<]+)</guid>","unescape":1},"date":{"pattern":"<pubDate>([^<]+)</pubDate>","rfc2822":1},"skip_if_empty":["url","name"]}},{"key":"pornrips","name":"PornRips","site":"https://pornrips.to/","search":"feed/?s={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"(<item>.*?</item>)","must_contain":".torrent"},"fields":{"link":{"pattern":"href=\\"(https?://pornrips\\\\.to/torrents/[^\\"]+\\\\.torrent)\\"","unescape":1},"name":{"pattern":"<title>(?:<!\\\\[CDATA\\\\[)?(.*?)(?:\\\\]\\\\]>)?</title>","strip":1,"unescape":1},"size":{"pattern":"File Size:</strong>\\\\s*([\\\\d.,]+\\\\s*(?:TB|GB|MB|KB|B))","strip":1,"default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<link>(https?://pornrips\\\\.to/[^<]+)</link>"},"date":{"pattern":"<pubDate>([^<]+)</pubDate>","formats":["%a, %d %b %Y %H:%M:%S %z"]},"skip_if_empty":["url","name"]}},{"key":"rede","name":"RedeTorrent","site":"https://redestorrents.com","slow":true,"prepare":[{"fetch":"/"},{"token":{"pattern":"name=\\"token\\" value=\\"([^\\"]+)\\"","save_as":"token"}}],"search":"/index.php?hp_bot_check=&token={token}&busca={q}","pages":{"mode":"next","next":{"pattern":"href=\\"((?:https://redestorrents\\\\.com)?/pesquisa/[^\\"]*?/pagina/(\\\\d+)/[^\\"]*)\\""}},"list":{"kind":"table","seen_pattern":"torrent([^\\"]*)","rows":"<a[^>]+href=\\"(?P<ru>https://redestorrents\\\\.com/[^\\"]+torrent[^\\"]*)\\"[^>]*title=\\"(?P<rt>[^\\"]+)\\""},"fields":{"link":{"group":"ru"},"name":{"group":"rt","unescape":1},"size":"","seeds":"","leech":"","details":""},"detail":{"batch":20,"timeout":15,"multi":1,"magnet":"href=[\'\\"]?(magnet:\\\\?[^\'\\" >]+)","name":[{"magnet_name":"clean"}],"size":{"const":"-1"},"date":{"pattern":"article:published_time\'\\\\s+content=\'([^\']+)\'","iso":1}}},{"key":"rintor","name":"Rintor","site":"https://rintor.net/","search":"index.php?do=search&subaction=search&story={q}&search_start={page}&result_from=1","pages":{"mode":"counter","start":1,"max_pages":3},"list":{"kind":"table","rows":"<div class=\\"entry__title\\"><h3[^>]*><a href=\\"(?P<card>https?://[^\\"]+)\\">(?P<name>[^<]+)</a>.*?itemprop=\\"datePublished\\">(?P<pd>[^<]+)<"},"fields":{"link":"","name":{"group":"name","unescape":1},"size":"","seeds":"","leech":"","details":{"group":"card"},"date":{"group":"pd","formats":["%d-%m-%Y, %H:%M"]}},"detail":{"batch":10,"batch_pause":1,"timeout":15,"magnet":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","size":{"pattern":"Размер Файла[^<]*</b>\\\\s*<font[^>]*><b>([^<]+)</b>"}}},{"key":"rutor","name":"Rutor","site":"https://rutor.info/","search":"search/{page}/0/000/0/{q}","pages":{"mode":"counter","start":0},"list":{"kind":"table","rows":"(?:gai|tum)\\"><td>(?P<pub_date>.+?)</td.+?href=\\"(?P<mag_link>magnet:.+?)\\".+?href=\\"/(?P<desc_link>torrent/\\\\d+.+?)\\">(?P<name>.+?)</a.+?right\\">(?P<size>[.\\\\d]+?&nbsp;\\\\w+?)</td.+?<span.+?(?P<seeds>\\\\d+?)</span>.+?<span.+?(?P<leech>\\\\d+?)</span>"},"fields":{"link":"mag_link","name":{"group":"name","unescape":1},"size":{"group":"size","replace":[["&nbsp;"," "]]},"seeds":"seeds","leech":"leech","details":{"group":"desc_link","prefix":"site"},"date":{"group":"pub_date","formats":["%d.%m.%Y","%d-%b-%y","%d-%m-%Y"]}}},{"key":"shana","name":"ShanaProject","site":"https://shanaproject.com/","search":"search/?title={q}&subber=&sort=1&dir=1","pages":{"mode":"none"},"list":{"kind":"split","split":"<div id=\\"rel\\\\d+\\" class=\\"release_block\\">(.*?)<div id=\\"rel\\\\d+x\\"","rows":"<a href=\\"/series/\\\\d+/\\">(?P<title>[^<]*)</a>.*?<div class=\\"release_subber\\"><div class=\\"release_text_contents\\">(?:<a href=\\"/subbertag/\\\\d+/\\">)?(?P<subber>[^<]*)<.*?<div class=\\"release_size\\">(?P<size>[^<]*)</div>.*?href=\\"/download/(?P<did>\\\\d+)/\\""},"fields":{"link":{"template":"download/{did}/","prefix":"site"},"name":{"template":"{title} [{subber}]","unescape":1,"replace":[[" []",""]]},"size":{"group":"size"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":""}},{"key":"sktorrent","name":"SkTorrent","site":"https://sktorrent.eu","search":"/torrent/torrents_v2.php?search={q}&category=0&page={page}","pages":{"mode":"counter","start":1,"max_pages":10},"delay":0.5,"list":{"kind":"table","rows":["id=(?P<id>[a-f0-9]+)\\".*?<br>(?P<name>.*?)</A>\\\\s*<br>Velkost (?P<size>[^|]+)\\\\|.*?Odosielaju : (?P<seeders>\\\\d+)<br>\\\\s*Stahuju : (?P<leechers>\\\\d+)","id=(?P<id>[a-f0-9]+)\\".*?<br>(?P<name>.*?)</A>.*?Velkost (?P<size>[^|]+)\\\\|"]},"fields":{"link":{"magnet":{"hash":"id","display_name":"name","trackers":["udp://tracker.opentrackr.org:1337"]}},"name":{"group":"name","strip":1},"size":{"group":"size","strip":1},"seeds":[{"group":"seeders"},{"const":"?"}],"leech":[{"group":"leechers"},{"const":"?"}],"details":{"template":"/torrent/details.php?id={id}","prefix":"site"}}},{"key":"snowfl","name":"Snowfl","site":"https://snowfl.com/","prepare":[{"fetch":"index.html"},{"token":{"pattern":".+?\\"(b.min.js\\\\?.+)\\"","save_as":"script"}},{"fetch":"{script}"},{"token":{"pattern":"\\"([a-zA-Z0-9]+)\\";\\\\$\\\\(\\\\(function\\\\(\\\\)\\\\{var e,t,n,r,o,a,i=","save_as":"token"}}],"search":"{token}/{q}/{rand8}/0/SEED/NONE/1?_={ms}","pages":{"mode":"none"},"list":{"kind":"json","rows":""},"fields":{"link":{"path":"magnet"},"name":{"path":"name","default":""},"size":{"path":"size","default":"-1"},"seeds":{"path":"seeder","default":"?"},"leech":{"path":"leecher","default":"?"},"details":{"path":"url","default":""}}},{"key":"sosulki","name":"Sosulki","site":"https://sosulka.bosk.cc/","search":"?do=search&subaction=search&story={q}&titleonly=3&resorder=desc&search_start={page}","pages":{"mode":"counter","start":1,"max_pages":3},"list":{"kind":"split","split":"<tr class=\\"fr_viewn_in\\"[^>]*>(.*?)</tr>","rows":"<td class=\\"titlelast[^\\"]*\\"><a title=\\"(?P<name>[^\\"]*)\\" href=\\"(?P<det>https?://[^\\"]+)\\">.*?</a>\\\\s*<br>\\\\s*<i[^>]*>(?P<pd>\\\\d{2}-\\\\d{2}-\\\\d{4} \\\\d{2}:\\\\d{2}:\\\\d{2})</i></td>\\\\s*<td class=\'frsl_s[^\']*\'><b>(?P<seeds>\\\\d+)</b></td>\\\\s*<td class=\'frsl_p[^\']*\'><b>(?P<leech>\\\\d+)</b></td>\\\\s*<td class=\'frs[^\']*\'>(?P<size>[^<]+)</td>"},"fields":{"link":"","name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size","replace":[["Gb","GB"],["Mb","MB"],["Kb","KB"],["Tb","TB"]]},"seeds":{"group":"seeds","no_comma":1,"to_int_or":"?"},"leech":{"group":"leech","no_comma":1,"to_int_or":"?"},"details":{"group":"det"},"date":{"group":"pd","formats":["%d-%m-%Y %H:%M:%S"]}},"detail":{"batch":10,"timeout":15,"magnet":{"pattern":"href=\\"/(engine/download\\\\.php\\\\?id=\\\\d+)\\"","prefix":"site"}}},{"key":"subs","name":"SubsPlease","site":"https://subsplease.org/","search":"api/?f=search&tz=$&s={q}&p={page}","pages":{"mode":"counter","start":0,"max_pages":50},"list":{"kind":"json","rows":"","dict_values":true,"nested":"downloads"},"fields":{"name":{"template":"[SubsPlease] {key} ({res}p)"},"link":{"path":"magnet"},"size":{"magnet_param":"xl","default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"const":""},"date":{"from_parent":1,"path":"release_date","formats":"%a, %d %b %Y %H:%M:%S %z"}}},{"key":"sukebei","name":"Sukebei","site":"https://sukebei.nyaa.si","extends":"nyaa"},{"key":"therarbg","name":"TheRARBG","site":"https://therarbg.to/","search":"get-posts/order:-a:keywords:{q}:paginate_by:100:format:json/?page={page}","pages":{"mode":"counter","start":1,"first_page":"get-posts/order:-a:keywords:{q}:paginate_by:100:format:json/","max_pages":3},"delay":0.5,"list":{"kind":"json","rows":"results"},"fields":{"link":{"magnet":{"hash":"h","display_name":"{n}","trackers":["udp://tracker.opentrackr.org:1337/announce","udp://open.stealth.si:80/announce","udp://tracker.torrent.eu.org:451/announce"]}},"name":{"path":"n","unescape":1},"size":{"path":"s","to_int":1},"seeds":{"path":"se","to_int_or":"?"},"leech":{"path":"le","to_int_or":"?"},"details":{"template":"post-detail/{pk}/x/","prefix":"site"},"date":{"path":"a","unix":1},"skip_if_empty":["url","name"]}},{"key":"tokyotosho","name":"TokyoTosho","site":"https://www.tokyotosho.se/","mirrors":["https://www.tokyotosho.se","https://tokyo-tosho.net"],"search":"{mirror}/search.php?terms={q}&type=0&page={page}","pages":{"mode":"counter","start":1,"first_page":"{mirror}/search.php?terms={q}&type=0","max_pages":3,"stop_on_seen":1},"delay":0.5,"list":{"kind":"split","split":"(<tr class=\\"(?:shade )?category_0\\">.*?</tr>\\\\s*<tr class=\\"(?:shade )?category_0\\">.*?</tr>)","must_contain":"magnet:?xt=","seen_pattern":"details\\\\.php\\\\?id=(\\\\d+)"},"fields":{"link":{"pattern":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","unescape":1},"name":{"pattern":"type=\\"application/x-bittorrent\\"[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"Size:\\\\s*([\\\\d.,]+\\\\s*(?:TB|GB|MB|KB|TiB|GiB|MiB|KiB|B))","default":"-1"},"seeds":{"pattern":"S:\\\\s*<span[^>]*>([\\\\d,]+)</span>","no_comma":1,"to_int_or":"?"},"leech":{"pattern":"L:\\\\s*<span[^>]*>([\\\\d,]+)</span>","no_comma":1,"to_int_or":"?"},"details":{"template":"/details.php?id={id}","extract":{"id":"details\\\\.php\\\\?id=(\\\\d+)"},"prefix":"mirror"},"date":{"pattern":"Date:\\\\s*(\\\\d{4}-\\\\d{2}-\\\\d{2}\\\\s+\\\\d{2}:\\\\d{2})\\\\s*UTC","formats":["%Y-%m-%d %H:%M"]},"skip_if_empty":["url","name"]}},{"key":"torrent9","name":"Torrent9","site":"https://www7.torrent9.to","search":"/search_torrent/{q}","pages":{"mode":"none"},"list":{"kind":"split","table":"<tbody>(.*?)</tbody>","split":"(<tr>.*?</tr>)","must_contain":"/torrent/","seen_pattern":"href=\\"(/torrent/\\\\d+/[^\\"]+)\\""},"fields":{"link":"","name":{"pattern":"href=\\"/torrent/\\\\d+/[^\\"]+\\"[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"<td[^>]*>\\\\s*([\\\\d.,]+\\\\s*[KMGT]o)\\\\s*</td>","replace":[["To","TB"],["Go","GB"],["Mo","MB"],["Ko","KB"]],"default":"-1"},"seeds":{"pattern":"<span class=\\"seed_ok\\">\\\\s*([\\\\d,]+)","no_comma":1,"to_int_or":"?"},"leech":{"pattern":"seed_ok\\">.*?</td>\\\\s*<td[^>]*>\\\\s*([\\\\d,]+)","no_comma":1,"to_int_or":"?"},"details":{"pattern":"href=\\"(/torrent/\\\\d+/[^\\"]+)\\"","prefix":"site"},"date":{"pattern":"<td[^>]*>\\\\s*(\\\\d{2}/\\\\d{2}/\\\\d{4})\\\\s*</td>","formats":["%d/%m/%Y"]},"skip_if_empty":["url","name"]},"detail":{"batch":15,"timeout":15,"magnet":"href=[\\"\'](magnet:\\\\?xt=urn:btih:[^\\"\']+)[\\"\']"},"host_pattern":"^www\\\\d{0,3}\\\\.torrent9\\\\.to$"},{"key":"torrentby","name":"TorrentBy","site":"https://torrent.by","search":"/search/?search={q}&category=0","pages":{"mode":"none"},"list":{"kind":"split","split":"(<tr class=\\"ttable_col[^\\"]*\\">.*?</tr>)","must_contain":"magnet:?xt=","seen_pattern":"href=\\"(/\\\\d+/[^\\"]+)\\""},"fields":{"link":{"pattern":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","unescape":1},"name":{"pattern":"name=\\"search_select\\"[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":">([\\\\d.,]+\\\\s*(?:TB|GB|MB|KB|B))</td>","default":"-1"},"seeds":{"pattern":"<font color=\\"green\\">(?:&uarr;|↑)\\\\s*([\\\\d,]+)</font>","no_comma":1,"to_int_or":"?"},"leech":{"pattern":"<font color=\\"red\\">(?:&darr;|↓)\\\\s*([\\\\d,]+)</font>","no_comma":1,"to_int_or":"?"},"details":{"pattern":"name=\\"search_select\\"[^>]*href=\\"([^\\"]+)\\"","prefix":"site"},"date":{"pattern":"<td[^>]*>(\\\\d{4}-\\\\d{2}-\\\\d{2}|Сегодня|Вчера)</td>","words":{"Сегодня":0,"Вчера":-1},"formats":["%Y-%m-%d"]},"skip_if_empty":["url","name"]},"tls_insecure":1},{"key":"tdl","name":"TorrentDownloads","site":"https://www.torrentdownloads.pro/","encoding":"iso-8859-1","search":"rss.xml?type=search&search={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"(<item>.*?</item>)","must_contain":"<info_hash>"},"fields":{"link":{"magnet":{"hash":{"pattern":"<info_hash>([a-fA-F0-9]{40})</info_hash>"},"display_name":{"pattern":"<title>(?:<!\\\\[CDATA\\\\[)?(.*?)(?:\\\\]\\\\]>)?</title>","strip":1,"unescape":1}}},"name":{"pattern":"<title>(?:<!\\\\[CDATA\\\\[)?(.*?)(?:\\\\]\\\\]>)?</title>","strip":1,"unescape":1},"size":{"pattern":"<size>(\\\\d+)</size>","default":"-1"},"seeds":{"pattern":"<seeders>(\\\\d+)</seeders>","to_int_or":"?"},"leech":{"pattern":"<leechers>(\\\\d+)</leechers>","to_int_or":"?"},"details":{"pattern":"<link>/(torrent/[^<]+)</link>","prefix":"site"},"date":{"pattern":"<pubDate>([^<]+)</pubDate>","formats":["%a, %d %b %Y %H:%M:%S %z"]},"skip_if_empty":["url","name"]}},{"key":"tgx","name":"TorrentGalaxy","site":"https://torrentgalaxy.online","mirrors":["https://torrentgalaxy.online","https://torrentgalaxy.info","https://torrentgalaxy.one"],"search":"{mirror}/get-posts/keywords:{q}?page={page}","pages":{"mode":"counter","start":1,"first_page":"{mirror}/get-posts/keywords:{q}","max_pages":3},"delay":0.5,"list":{"kind":"split","split":"(<div class=\\"tgxtablerow[^\\"]*\\"[^>]*>.*?<small class=\\"added-date\\">[^<]+</small>)","must_contain":"magnet:?xt=","seen_pattern":"href=\\"(/post-detail/[^\\"]+)\\""},"fields":{"link":{"pattern":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","unescape":1},"name":{"pattern":"class=\\"txlight\\"\\\\s+title=\\"([^\\"]+)\\"","unescape":1,"replace":[["&amp;amp;","&amp;"],["&amp;","&"]]},"size":{"pattern":"badge-secondary txlight\\"[^>]*>\\\\s*([\\\\d.,]+\\\\s*(?:TB|GB|MB|KB))","replace":[["\xa0"," "],["&nbsp;"," "]],"default":"-1"},"seeds":{"pattern":"color=\\"green\\"><b>([\\\\d,]+)</b>","no_comma":1,"to_int_or":"?"},"leech":{"pattern":"color=\\"#ff0000\\"><b>([\\\\d,]+)</b>","no_comma":1,"to_int_or":"?"},"details":{"pattern":"href=\\"(/post-detail/[^\\"]+)\\"","prefix":"mirror"},"date":{"pattern":"class=\\"added-date\\">([^<]+)</small>","formats":["%d/%m/%y %H:%M"]},"skip_if_empty":["url","name"]},"cookies":{"tgok":"1"}},{"key":"kitty","name":"TorrentKitty","site":"https://torrentkitty.cam/","search":"search/{q}/{page}/","pages":{"mode":"counter","start":1,"max_pages":3},"delay":0.5,"list":{"kind":"table","rows":"<td class=\\"name\\">(?P<name>.*?)</td><td class=\\"size\\">(?P<size>[^<]*)</td><td class=\\"date\\">(?P<pd>[^<]*)</td><td class=\\"action\\"><a href=\\"/?(?P<card>information/[^\\"]+)\\"[^>]*>[^<]*</a><a href=\\"(?P<mlink>magnet:[^\\"]+)\\""},"fields":{"link":{"group":"mlink","unescape":1},"name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size","strip":1},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"group":"card","prefix":"site"},"date":{"group":"pd","formats":["%Y-%m-%d"]}}},{"key":"torrentmac","name":"TorrentMac","site":"https://www.torrentmac.net/","search":"page/{page}/?s={q}","pages":{"mode":"counter","start":1,"first_page":"?s={q}","max_pages":2,"stop_on_seen":1},"delay":0.4,"list":{"kind":"split","split":"(<article id=\\"post-\\\\d+\\".*?</article>)","must_contain":"post-title","seen_pattern":"id=\\"post-(\\\\d+)\\""},"fields":{"link":"","name":{"pattern":"<h2 class=\\"post-title\\"><a[^>]+>(.*?)</a>","strip":1,"unescape":1},"size":{"const":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"pattern":"<h2 class=\\"post-title\\"><a href=\\"([^\\"]+)\\""},"date":{"pattern":"<time datetime=\\"(\\\\d{4}-\\\\d{2}-\\\\d{2})\\"","formats":["%Y-%m-%d"]},"skip_if_empty":["url","name"]},"detail":{"batch":10,"timeout":15,"magnet":"href=\\"([^\\"]+\\\\.torrent)\\""}},{"key":"torrentscsv","name":"Torrents.csv","site":"https://torrents-csv.com/","search":"service/search?q={q}","pages":{"mode":"none"},"list":{"kind":"json","rows":"torrents"},"fields":{"link":{"magnet":{"hash":"infohash","display_name":"{name}"}},"name":{"path":"name","default":""},"size":{"path":"size_bytes","default":-1},"seeds":{"path":"seeders","default":"?"},"leech":{"path":"leechers","default":"?"},"details":"","date":{"path":"created_unix","unix":1},"skip_if_empty":["url","name"]}},{"key":"tsome","name":"TorrentSome","site":"https://torrentsome278.com/","search":"search/index?page={page}&keywords={q}&search_type=0&order=time","pages":{"mode":"counter","start":1,"max_pages":2},"delay":1,"list":{"kind":"table","rows":"<div class=\\"[^\\"]*topic-item\\">\\\\s*<div class=\\"flex-none w-14[^\\"]*\\">\\\\s*\\\\d+\\\\s*</div>\\\\s*<div class=\\"flex-auto px-2 truncate\\">\\\\s*<a class=\\"\\" title=\\"(?P<name>[^\\"]*)\\" href=\\"/v/(?P<vid>\\\\d+)\\">.*?</div>\\\\s*<div class=\\"flex-none w-16 text-center\\">(?P<size>(?!-<)[^<]*)</div>\\\\s*<div class=\\"flex-none w-16 text-center hidden md:block\\">(?P<pd>[^<]*)</div>"},"fields":{"link":"","name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"template":"v/{vid}","prefix":"site"}},"detail":{"batch":10,"timeout":15,"magnet":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\"","size":{"pattern":"Total Size:</span>\\\\s*([\\\\d.]+\\\\s*[KMGT]B)","default":"-1"},"date":{"pattern":"fa-clock mr-1 ml-2\\"></i>\\\\s*(\\\\d{2}\\\\.\\\\d{2}\\\\.\\\\d{2} \\\\d{2}:\\\\d{2})","formats":["%y.%m.%d %H:%M"]}},"host_pattern":"^torrentsome\\\\d{1,5}\\\\.com$"},{"key":"torrenttip","name":"TorrentTip","site":"https://torrenttip257.top/","search":"search?q={q}&page={page}","pages":{"mode":"counter","start":1,"max_pages":3},"delay":1,"list":{"kind":"table","rows":"<a class=\\"hover:text-red-500\\" href=\\"(?P<card>https?://[^/\\"]+/t/[A-Za-z0-9]+\\\\.html)\\" title=\\"(?P<name>[^\\"]*)\\">"},"fields":{"link":"","name":{"group":"name","strip":1,"unescape":1},"size":"","seeds":{"const":"?"},"leech":{"const":"?"},"details":{"template":"{card}"}},"detail":{"batch":10,"timeout":15,"magnet":{"magnet":{"hash":{"pattern":"hash:\\\\s*([a-f0-9]{40})"}}},"size":{"pattern":"fa-hdd\\"></i>\\\\s*size:\\\\s*([\\\\d.]+\\\\s*[KMGT])","default":"-1"}},"host_pattern":"^torrenttip\\\\d{1,5}\\\\.top$"},{"key":"tpb","name":"TPB","site":"https://thepiratebay.org/","search":"{mirror}/search/{q}/{page}/99/0","mirrors":["https://tpb.party","https://thepiratebay10.info","https://piratebay.live","https://thepiratebay.zone","https://thehiddenbay.com","https://piratebayproxy.live","https://piratebay.party"],"pages":{"mode":"counter","start":0,"stop_after_empty":2},"delay":0.5,"list":{"kind":"split","split":"<tr>(.*?)</tr>","must_contain":"/torrent/","table":"<table id=\\"searchResult\\"[^>]*>(.*?)</table>","cell":"<td align=\\"right\\">([^<]+)</td>","seen_pattern":"/torrent/(\\\\d+)/","rows":"href=\\"(?P<mlink>magnet:\\\\?xt=urn:btih:[^\\"]+)\\""},"fields":{"link":{"group":"mlink","unescape":1},"name":[{"pattern":"title=\\"Details for ([^\\"]+)\\"","unescape":1},{"magnet_name":"raw"}],"size":{"cell":0,"replace":[["&nbsp;"," "]],"default":"-1"},"seeds":{"cell":1,"no_comma":1,"to_int_or":"?"},"leech":{"cell":2,"no_comma":1,"to_int_or":"?"},"details":{"template":"{mirror}/torrent/{tid}/","extract":{"tid":"/torrent/(\\\\d+)/"}},"date":{"pattern":"<td>(\\\\d{2}-\\\\d{2}(?:&nbsp;|\\\\s)\\\\d{4}|Today|Y-day[^<]*)</td>","replace":[["&nbsp;"," "]],"formats":["%m-%d %Y"],"words":{"Today":0,"Y-day":-1}}},"fallback":{"site":"https://thepiratebay.org/","search":"https://apibay.org/q.php?q={q}&cat=0","pages":{"mode":"none"},"list":{"kind":"json","rows":"","skip":{"path":"name","eq":"No results returned"}},"fields":{"link":{"magnet":{"hash":"info_hash","display_name":"{name}"}},"name":{"path":"name","default":""},"size":{"path":"size","default":-1},"seeds":{"path":"seeders","default":"?"},"leech":{"path":"leechers","default":"?"},"details":{"template":"description.php?id={id}","prefix":"site"},"date":{"path":"added","unix":1}}}},{"key":"u3c3","name":"U3C3","site":"https://u3c3.com/","search":"/?search={q}&search2=eelja3lfe1a1&p={page}","pages":{"mode":"counter","start":1,"max_pages":3},"delay":0.5,"list":{"kind":"table","rows":"<a href=\\"/view\\\\?id=(?P<vid>[a-f0-9]{40})\\" title=\\"(?P<name>[^\\"]*)\\"[^>]*>.*?</a>.*?<a href=\\"(?P<mlink>magnet:\\\\?xt=urn:btih:[^\\"]+)\\"[^>]*>.*?</td>\\\\s*<td class=\\"text-center\\">(?P<size>[^<]*)</td>\\\\s*<td class=\\"text-center\\" >(?P<pd>[^<]*)</td>"},"fields":{"link":{"group":"mlink"},"name":{"group":"name","strip":1},"size":{"group":"size","strip":1},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"template":"view?id={vid}","prefix":"site"},"date":{"group":"pd","formats":["%Y-%m-%d %H:%M:%S"]}}},{"key":"vstorrent","name":"VSTorrent","extends":"plugintorrent","site":"https://vstorrent.org/"},{"key":"vsttor","name":"VSTorrentz","site":"https://vsttorrentz.net/","search":"?s={q}&paged={page}","pages":{"mode":"counter","start":1,"first_page":"?s={q}","max_pages":3},"delay":1,"list":{"kind":"table","rows":"<h3 class=\\"entry-title\\"><a href=\\"(?P<card>https://vsttorrentz\\\\.net/[^\\"]+)\\"[^>]*>(?P<name>.*?)</a>.*?<time class=\\"entry-date published\\" datetime=\\"(?P<pd>[^\\"]+)\\""},"fields":{"link":"","name":{"group":"name","strip":1,"unescape":1},"size":"","seeds":{"const":"?"},"leech":{"const":"?"},"details":{"group":"card"},"date":{"group":"pd","iso":1}},"detail":{"batch":10,"timeout":15,"magnet":{"pattern":"href=\\"(https://freemusicplugins\\\\.com/[^\\"]*[?&]file=magnet[^\\"&]+)(?:&[^\\"]*)?\\"","unescape":1,"unwrap":{"prefix":"https://freemusicplugins.com/","param":"file"}},"size":{"const":"-1"}}},{"key":"worldtor","name":"WorldTorrent","site":"https://www.darkfox8.cc/","search":"recherche/{q}","pages":{"mode":"none"},"list":{"kind":"table","rows":"<a class=\\"ShowOption1\\" href=\\"/detail/(?P<did>\\\\d+)\\">(?P<name>[^<]*)<span.*?liste-accueil-taille\\"[^>]*>(?P<size>[^<]*)</td>\\\\s*<td class=\\"sources[^\\"]*\\"[^>]*>(?P<seeds>\\\\d*)</td>\\\\s*<td class=\\"clients[^\\"]*\\"[^>]*>(?P<leech>\\\\d*)</td>.*?liste-accueil-date\\"[^>]*>(?P<pd>.*?)</td>"},"fields":{"link":"","name":{"group":"name","strip":1,"unescape":1},"size":{"group":"size","strip":1},"seeds":{"group":"seeds","to_int_or":"?"},"leech":{"group":"leech","to_int_or":"?"},"details":{"template":"detail/{did}","prefix":"site"},"date":{"group":"pd","strip":1,"ago":{"(\\\\d+)\\\\s+minutes?":60,"(\\\\d+)\\\\s+heures?":3600,"(\\\\d+)\\\\s+jours?":86400,"(\\\\d+)\\\\s+semaines?":604800,"(\\\\d+)\\\\s+mois":2592000,"(\\\\d+)\\\\s+ans?":31536000}}},"detail":{"batch":10,"timeout":15,"magnet":"href=\\"(magnet:\\\\?xt=urn:btih:[^\\"]+)\\""}},{"key":"xxxclub","name":"XXXClub","site":"https://xxxclub.to","mirrors":["https://xxxclub.to","https://xxxclub.cc"],"search":"/torrents/search/all/{q}","pages":{"mode":"none"},"list":{"kind":"split","table":"<ul class=\\"tsearch\\">(.*?)</ul>","split":"(<li>.*?</li>)","must_contain":"/torrents/details/"},"fields":{"link":{"magnet":{"hash":{"pattern":"href=\\"/torrents/details/[^\\"]+\\"[^>]*id=\\"#i([0-9a-fA-F]{40})\\""},"display_name":{"pattern":"href=\\"/torrents/details/[^\\"]+\\"[^>]*id=\\"#i[0-9a-fA-F]{40}\\"[^>]*>(.*?)</a>","strip":1,"unescape":1}}},"name":{"pattern":"href=\\"/torrents/details/[^\\"]+\\"[^>]*id=\\"#i[0-9a-fA-F]{40}\\"[^>]*>(.*?)</a>","strip":1,"unescape":1},"size":{"pattern":"class=\\"siz[^\\"]*\\">([^<]+)</span>","strip":1,"default":"-1"},"seeds":{"pattern":"class=\\"see[^\\"]*\\">(\\\\d+)</span>","to_int_or":"?"},"leech":{"pattern":"class=\\"lee[^\\"]*\\">(\\\\d+)</span>","to_int_or":"?"},"date":{"pattern":"class=\\"adde[^\\"]*\\">([^<]+)</span>","formats":["%d %b %Y %H:%M:%S"]},"details":{"pattern":"href=\\"(/torrents/details/[^\\"]+)\\"","prefix":"mirror"},"skip_if_empty":["url","name"]}},{"key":"yts","name":"YTS","site":"https://yts.bz/","headers":{"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},"search":"https://movies-api.accel.li/api/v2/list_movies.json?query_term={q}&limit=50&page={page}","pages":{"mode":"counter","start":1,"max_pages":10},"delay":0.5,"list":{"kind":"json","rows":"data.movies","nested":"torrents","parent_fields":{"ptitle":{"path":"title_long","alternatives":["title"]},"purl":"url","pyear":"year"},"remember_as":[{"template":"{purl}"},{"template":"{ptitle}|{pyear}"}]},"fields":{"link":[{"magnet":{"hash":"hash","display_name":"{ptitle}"}},{"path":"url"}],"name":{"template":"{ptitle} [{quality}] [{video_codec}] [YTS]"},"size":{"path":"size_bytes","default":-1},"seeds":{"path":"seeds","default":"?"},"leech":{"path":"peers","default":"?"},"details":{"template":"{purl}"},"date":{"from_parent":1,"path":"date_uploaded_unix"}},"second_source":{"search":"https://yts.gg/ajax/search?query={q}","headers":{"X-Requested-With":"XMLHttpRequest","Referer":"https://yts.gg/"},"pages":{"mode":"none"},"if_empty":1,"list":{"kind":"json","rows":"data","max_rows":10,"skip_if_seen":[{"template":"{u}"},{"template":"{title}|{year}"}]},"fields":{"link":"","name":{"template":"{title} ({year})"},"size":"","seeds":"","leech":"","details":{"template":"{u}"}},"detail":{"sequential":1,"timeout":15,"multi_rows":{"rows":"modal-quality-(?P<q>720p|1080p|2160p|480p|3D)","window":2500,"fields":{"link":{"magnet":{"hash":{"pattern":"magnet:\\\\?xt=urn:btih:([a-fA-F0-9]{40})"}}},"name":{"template":"{name} [{q}] [YTS]"},"size":[{"pattern":"File size</p>\\\\s*<p class=\\"quality-size\\">([^<]+)</p>","strip":1},{"const":"-1"}]}}}}},{"key":"zamunda","name":"Zamunda","site":"https://zamunda.life/","search":"api/torrents?q={q}&limit=50&offset={page}","pages":{"mode":"counter","start":0,"step":50,"max_pages":10},"list":{"kind":"json","rows":""},"fields":{"link":{"path":"link"},"name":{"path":"title","default":""},"size":{"path":"size","default":"-1"},"seeds":{"const":"?"},"leech":{"const":"?"},"details":{"const":""}}},{"key":"zona","name":"Zona","site":"https://zona.dpdns.org/","search":"?q={q}","pages":{"mode":"none"},"list":{"kind":"split","split":"<article class=\\"rcard\\">(.*?)</article>","rows":"<span class=\\"rbadge\\">(?P<size>.*?)</span>[\\\\s\\\\S]*?<h3 class=\\"rtitle\\"[^>]*>(?P<name>.*?)</h3>[\\\\s\\\\S]*?<span class=\\"seed-pill\\">▲\\\\s*(?P<seeds>\\\\d+)</span>[\\\\s\\\\S]*?<span class=\\"leech-pill\\">▼\\\\s*(?P<leech>\\\\d+)</span>[\\\\s\\\\S]*?<a class=\\"mag-btn\\" href=\\"(?P<link>magnet:[^\\"]+)\\""},"fields":{"link":{"group":"link","unescape":1},"name":{"group":"name","unescape":1,"strip":1},"size":{"group":"size","strip":1,"replace":[["—","-1"]]},"seeds":{"group":"seeds","to_int_or":"?"},"leech":{"group":"leech","to_int_or":"?"},"details":""},"follow_frame":1}]'

def _uaio_sites():
	sites = []
	try:
		raw_sites = json.loads(_SITES_JSON)
		for s in raw_sites:
			if not isinstance(s, dict):
				continue
			if s.get('enabled') is False:
				continue
			ls = s.get('list', {})
			kind = ls.get('kind', 'table') if isinstance(ls, dict) else 'table'
			if kind == 'cells':
				ok = isinstance(ls.get('table', ''), str) and isinstance(ls.get('row', ''), str)
			elif kind == 'json':
				ok = True
			else:
				rr = ls.get('rows', '')
				ok = isinstance(rr, str) or (isinstance(rr, list) and all(isinstance(x, str) for x in rr))
			if re.match(r'^[A-Za-z0-9_]+$', s.get('key', '') or '') and s.get('site') and (s.get('search') or s.get('extends')) and ok:
				sites.append(s)
	except Exception:
		pass
	return _uaio_extend(sites)

_CYR_MAP = str.maketrans('йцукенгшщзхъфывапролджэячсмитьбюЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮ', 'qwertyuiop[]asdfghjkl;\'zxcvbnm,.QWERTYUIOP{}ASDFGHJKL:"ZXCVBNM<>')

def _norm_cmd_cyr(q):
	def _sub(m):
		p0 = m.group(1)[0]
		tok = m.group(2)
		tr = tok.translate(_CYR_MAP)
		low = tr.lower()
		if low in ('h', 'i', 'd', 'c', 'm', 'p', 'full', 'porno', 'anime') or re.fullmatch(r'(?:[oe]-?\d+|[tn]=-?\d+|(?:p|porno|anime)=(?:on|off))', low):
			return ('/' if p0 == '.' else p0) + tr
		return m.group(0)
	return re.sub(r'(?:^|(?<=\s))([/\\]\s*|\.)([А-Яа-яЁё]+(?:=[0-9A-Za-zА-Яа-яЁё -]+|-?\d+)?)', _sub, q)

class aio_free(object):
	url = _HOME_URL
	name = 'AiO-Free'
	supported_categories = {'all': '0'}

	def __init__(self):
		_SITE_URLS.clear()
		self.usites = []
		for s in _uaio_sites():
			try:
				self.usites.append(UniversalEngine(s, len(self.usites)))
			except Exception:
				pass

	def search(self, what, cat='all'):
		global _rq
		what_decoded = _norm_cmd_cyr(re.sub(r'\s+', ' ', unquote(str(what or ''))).strip())

		if re.search(r'(?:^|\s)[/\\]\s*full(?=\s|$)', what_decoded, re.IGNORECASE):
			flines, feng = _install_full_aio()
			for idx, txt in enumerate(flines):
				_emit_sys(txt, engine_url=feng, desc_link=_HOME_URL, pub_date=9999999999 - idx)
			return

		cat_m = re.search(r'(?:^|\s)[/\\]\s*(porno|anime)(?:\s*=\s*(on|off))?(?=\s|$)', what_decoded, re.IGNORECASE)
		if cat_m:
			cname = cat_m.group(1).lower()
			carg = (cat_m.group(2) or '').lower()
			cnt = sum(1 for u in self.usites if _site_cat(u.site) == cname)
			if carg == 'off':
				_cat_set_off(cname, True)
				clines = [
					f'! 1) [{cname}] trackers (/{cname}): OFF ({cnt} hidden from normal search).',
					f'! 2) You can still select them explicitly with /oNN.',
					f'! 3) Type /{cname}=on in search box to re-enable.',
				]
			elif carg == 'on':
				_cat_set_off(cname, False)
				clines = [
					f'! 1) [{cname}] trackers (/{cname}): ON ({cnt} included in normal search).',
					f'! 2) Type /{cname}=off in search box to hide them.',
				]
			else:
				cur_c = 'OFF' if _cat_disabled(cname) else 'ON'
				clines = [
					f'! 1) [{cname}] trackers (/{cname}): {cur_c} ({cnt} trackers).',
					f'! 2) Use /{cname}=on or /{cname}=off in search box to switch.',
				]
			for idx, txt in enumerate(clines):
				_emit_sys(txt, engine_url=f'! {cname.capitalize()}', pub_date=9999999996 - idx)
			return

		perf_m = re.search(r'(?:^|\s)[/\\]\s*p(?:\s*=\s*(on|off))?(?=\s|$)', what_decoded, re.IGNORECASE)
		if perf_m:
			parg = (perf_m.group(1) or '').lower()
			if parg == 'off':
				_perf_set_off(True)
				plines = [
					'! 1) Smart name cleanup (/P): OFF.',
					'! 2) Original tracker titles and magnet dn= will be kept.',
					'! 3) Type /P=on in search box to re-enable.',
				]
			elif parg == 'on':
				_perf_set_off(False)
				plines = [
					'! 1) Smart name cleanup (/P): ON.',
					'! 2) Tracker spam tags and URLs will be stripped from titles and magnet dn=.',
					'! 3) Type /P=off in search box to disable.',
				]
			else:
				cur_p = 'OFF' if _perf_disabled() else 'ON'
				plines = [
					f'! 1) Smart name cleanup (/P): {cur_p}.',
					'! 2) Use /P=on or /P=off in search box to switch.',
				]
			for idx, txt in enumerate(plines):
				_emit_sys(txt, engine_url='! Perfect', pub_date=9999999996 - idx)
			return

		commands = set()
		fatal_errors = []
		warn_messages = []
		for m in re.finditer(r'(?:^|\s)[/\\]\s*([idhcm])(?=\s|$)', what_decoded, re.IGNORECASE):
			commands.add(m.group(1).lower())
		uni_nums = []
		for m in re.finditer(r'(?:^|\s)[/\\]\s*o(-?\d+)(?=\s|$)', what_decoded, re.IGNORECASE):
			commands.add('o')
			uni_nums.append(int(m.group(1)))
		uni_excl = []
		for m in re.finditer(r'(?:^|\s)[/\\]\s*e(-?\d+)(?=\s|$)', what_decoded, re.IGNORECASE):
			commands.add('e')
			uni_excl.append(int(m.group(1)))
		timeout_override = None
		for m in re.finditer(r'(?:^|\s)[/\\]\s*t=(-?\d+)(?=\s|$)', what_decoded, re.IGNORECASE):
			commands.add('t')
			timeout_override = int(m.group(1))
		n_limit = None
		for m in re.finditer(r'(?:^|\s)[/\\]\s*n=(-?\d+)(?=\s|$)', what_decoded, re.IGNORECASE):
			commands.add('n')
			n_limit = int(m.group(1))

		what_decoded = re.sub(r'(?:^|\s)[/\\]\s*[tn]=-?\d+(?=\s|$)', ' ', what_decoded, flags=re.IGNORECASE)
		what_decoded = re.sub(r'(?:^|\s)[/\\]\s*[oe]-?\d+(?=\s|$)', ' ', what_decoded, flags=re.IGNORECASE)
		what_decoded = re.sub(r'(?:^|\s)[/\\]\s*[idhcm](?=\s|$)', ' ', what_decoded, flags=re.IGNORECASE)
		for m in re.finditer(r'(?:^|\s)([/\\][^\s]+)', what_decoded):
			tok = m.group(1)
			fatal_errors.append(f"! Invalid command: {tok} (use /h for help)")

		if 'h' not in commands:
			if uni_nums:
				for num in uni_nums:
					if not (1 <= num <= len(self.usites)):
						fatal_errors.append(f"! Error: /o{num} - tracker #{num} out of range (1-{len(self.usites)})")
				if uni_excl:
					warn_messages.append("! Error: /e ignored — /o takes priority")
			elif uni_excl:
				for num in uni_excl:
					if not (1 <= num <= len(self.usites)):
						fatal_errors.append(f"! Error: /e{num} - tracker #{num} out of range (1-{len(self.usites)})")
			if timeout_override is not None:
				if timeout_override > 179:
					fatal_errors.append(f"! Error: /t={timeout_override} ignored — max value is 179")
				elif timeout_override < 1:
					fatal_errors.append(f"! Error: /t={timeout_override} ignored — min value is 1")
			n_max = 100
			if n_limit is not None:
				if n_limit > n_max:
					fatal_errors.append(f"! Error: /n={n_limit} ignored — max value is {n_max}")
				elif n_limit < 1:
					fatal_errors.append(f"! Error: /n={n_limit} ignored — min value is 1")

		if fatal_errors:
			for msg in fatal_errors:
				_emit_sys(msg, engine_url='! Error', pub_date=9999999999)
			return

		what_decoded = re.sub(r'\s+', ' ', what_decoded).strip()

		if 'h' in commands:
			_emit_sys(_HOME_MSG, engine_url=f'! {_HOME_URL}', desc_link=_HOME_URL, pub_date=9999999998)
			help_lines = []
			def _hl(txt, lnk=''):
				help_lines.append((f"! Line {len(help_lines) + 1:02d}) {txt}", lnk))
			_hl("/i - Engine statistics")
			_hl("/d - Disable deduplication")
			_hl("/c - Strip trackers (&tr=) from magnet links, keep display name")
			_hl("/m - Clean magnet links (drop dead/spam trackers, keep up to 8)")
			_hl(f"/p=on, /p=off - Smart name & dn= cleanup (currently {'OFF' if _perf_disabled() else 'ON'})")
			_hl(f"/porno=on, /porno=off - Include [porno] trackers in normal search (currently {'OFF' if _cat_disabled('porno') else 'ON'})")
			_hl(f"/anime=on, /anime=off - Include [anime] trackers in normal search (currently {'OFF' if _cat_disabled('anime') else 'ON'})")
			_hl("/t=NNN - Timeout override (max 179, qBittorrent limit)")
			_hl("/n=NN - Results per engine (default 20, max 100)")
			_hl("/oNN - Only tracker NN (multiple: /o1 /o2)")
			_hl("/eNN - Exclude tracker NN (multiple: /e1 /e2)")
			_hl("/full - Download, verify & install full !AiO! Search (keeps AiO-Free intact)")
			_hl("/h - This help")
			_hl(f"Trackers (1-{len(self.usites)}):")
			for uni_num, u in enumerate(self.usites):
				ctag = _site_cat(u.site)
				tag = f' [{ctag}]' if ctag else ''
				warn = ''
				if u.site.get('tls_insecure') or (isinstance(u.site.get('detail'), dict) and u.site['detail'].get('tls_insecure')):
					warn = ' [no-TLS]'
				_hl(f"/o{uni_num + 1:02d} {u.title}{tag}{warn}")
			_hl("Commands are case-insensitive (/o1=/O1, backslash and Cyrillic . prefix also work)")
			for line, link in help_lines:
				_emit_sys(line, engine_url='! Help', desc_link=link, pub_date=9999999999)
			return

		if not what_decoded:
			_emit_sys('! Error: empty search query (use /h for help)', engine_url='! Error', pub_date=9999999999)
			return

		ss = time.time()
		global _ddl
		_ddl = None

		global _dedup, _mag_mode, _perfect
		_dedup = 'd' not in commands
		_mag_mode = 'm' if 'm' in commands else ('c' if 'c' in commands else '')
		_perfect = not _perf_disabled()

		random.shuffle(_SITE_URLS)
		if _SITE_URLS and len(_SITE_URLS) == len(self.usites) and all(isinstance(it, tuple) and len(it) >= 2 and 0 <= it[1] < len(self.usites) and getattr(self.usites[it[1]], '_url_idx', None) == it[1] for it in _SITE_URLS):
			ordered_usites = [self.usites[idx] for _, idx in _SITE_URLS]
		else:
			ordered_usites = list(self.usites)
			random.shuffle(ordered_usites)

		if uni_nums:
			want_engs = {self.usites[num - 1] for num in uni_nums if 1 <= num <= len(self.usites)}
			active_engines = [eng for eng in ordered_usites if eng in want_engs]
			TO = 20
		elif uni_excl:
			excl_engs = {self.usites[num - 1] for num in uni_excl if 1 <= num <= len(self.usites)}
			active_engines = [eng for eng in ordered_usites if eng not in excl_engs]
			TO = 20
		else:
			active_engines = ordered_usites
			TO = 20

		if not uni_nums:
			_off_cats = {c for c in ('porno', 'anime') if _cat_disabled(c)}
			if _off_cats:
				active_engines = [eng for eng in active_engines if _site_cat(eng.site) not in _off_cats]

		if not active_engines:
			_emit_sys('! Error: no trackers selected', engine_url='! Error', pub_date=9999999999)
			return

		if timeout_override is not None:
			TO = timeout_override
		elif len(active_engines) == 1 and getattr(active_engines[0], 'slow', False):
			TO = 90

		global _NLIMIT
		_NLIMIT = 20
		if n_limit is not None:
			_NLIMIT = n_limit

		stop_event = threading.Event()
		_cs.event = stop_event
		with _slock:
			_seen.clear()
		with _elock:
			_est.clear()
		with _clock:
			_cst.clear()
		result_q = queue.Queue()
		_rq = result_q

		_thread_start_times = {}

		def _drain_and_count(result_q):
			count = 0
			while not result_q.empty():
				try:
					d = result_q.get_nowait()
					_novaprinter_original(d)
					count += 1
				except queue.Empty:
					break
			return count

		_drain_stop = threading.Event()

		def _drain_loop():
			while not _drain_stop.is_set():
				try:
					d = result_q.get(timeout=0.15)
				except queue.Empty:
					continue
				_novaprinter_original(d)
				_drain_and_count(result_q)

		drain_thread = threading.Thread(target=_drain_loop, daemon=True)
		drain_thread.start()

		_ddl = time.time() + TO
		watchdog = threading.Timer(TO, stop_event.set)
		watchdog.daemon = True
		watchdog.start()

		def run_engine(engine):
			engine_name = getattr(engine, 'nick', engine.__class__.__name__)
			thread_start = time.time()
			_thread_start_times[engine_name] = thread_start
			_te.name = engine_name
			_cs.event = stop_event
			try:
				engine.search(what_decoded, cat)
				elapsed = time.time() - thread_start
				with _clock:
					if engine_name not in _cst:
						_cst[engine_name] = {'raw': 0, 'deduped': 0}
					_cst[engine_name]['time'] = elapsed
			except Exception:
				elapsed = time.time() - thread_start
				with _clock:
					if engine_name not in _cst:
						_cst[engine_name] = {'raw': 0, 'deduped': 0}
					_cst[engine_name]['time'] = elapsed
					_cst[engine_name]['error'] = True
			finally:
				_te.name = None

		threads = []
		for engine in active_engines:
			t = threading.Thread(target=run_engine, args=(engine,), daemon=True, name=f"aio-{getattr(engine, 'nick', engine.__class__.__name__)}")
			t.start()
			threads.append(t)

		_emit_sys('! The AiO-Free plugin has commands: /h - Help', engine_url='! Using commands.', desc_link=_HOME_URL, pub_date=9999999999)
		_emit_sys(_HOME_MSG, engine_url=f'! {_HOME_URL}', desc_link=_HOME_URL, pub_date=9999999998)

		for err_msg in warn_messages:
			_emit_sys(err_msg, engine_url='! System message', pub_date=9999999999)

		deadline = time.time() + TO
		for t in threads:
			if _sig_stop.is_set():
				stop_event.set()
				break
			while t.is_alive() and not _sig_stop.is_set():
				step = min(0.2, deadline - time.time())
				if step <= 0:
					break
				t.join(timeout=step)

		_drain_stop.set()
		drain_thread.join(timeout=5)
		_drain_and_count(result_q)
		if _sig_stop.is_set():
			stop_event.set()
			watchdog.cancel()
			return

		watchdog.cancel()

		timed_out_engines = set()
		for t in threads:
			if t.is_alive():
				_tname = t.name[4:] if t.name.startswith('aio-') else t.name
				if _tname.startswith('U_'):
					_tname = _tname[2:]
				timed_out_engines.add(_tname)
		for eng_name in sorted(timed_out_engines):
			_emit_sys('! Timeout: %s did not finish in %ds' % (eng_name, TO), engine_url='! Timeout', pub_date=9999999999)

		if 'i' in commands:
			with _clock:
				timing_stats = {k: dict(v) for k, v in _cst.items()}
			now = time.time()
			engine_info = {}
			for e in active_engines:
				name = getattr(e, 'nick', e.__class__.__name__)
				st = timing_stats.get(name, {})
				raw = st.get('raw', 0)
				deduped = st.get('deduped', 0)
				t = st.get('time', 0)
				err = st.get('error', False)
				if t == 0 and name in _thread_start_times:
					t = now - _thread_start_times[name]
				engine_info[name] = {'total': raw, 'deduped': deduped, 'time': t, 'error': err}
			times = [s['time'] for s in engine_info.values() if s['time'] > 0]
			first_time = min(times) if times else 0
			last_time = max(times) if times else 0
			responding = sum(1 for s in engine_info.values() if s['total'] > 0)
			total_raw = sum(s['total'] for s in engine_info.values())
			total_deduped = sum(s['deduped'] for s in engine_info.values())
			total_duped = total_raw - total_deduped

			alive = [t.name for t in threads if t.is_alive()]
			timed_out = len(alive) > 0
			timeout_str = ' (timed out)' if timed_out else ''

			info_lines = []
			info_lines.append(f"Information: {len(active_engines)} engines / {responding} responded / "
							f"{total_deduped} results / {total_raw} total / {total_duped} removed by dedup / "
							f"first {first_time:.1f}s / last {last_time:.1f}s{timeout_str}")
			engine_names = {}
			for u_num, u in enumerate(getattr(self, 'usites', [])):
				engine_names[getattr(u, 'nick', u.__class__.__name__)] = f"o{u_num + 1:02d}"
			for name in sorted(engine_info.keys()):
				s = engine_info[name]
				t = s['time']
				err_str = ' [ERROR]' if s['error'] else ''
				to_str = ' (timed out)' if name in timed_out_engines else ''
				idx = engine_names.get(name, '?')
				disp_name = name[2:] if name.startswith('U_') else name
				start_t = _thread_start_times.get(name, 0) - ss
				end_t = start_t + t if t > 0 else start_t
				if s['total'] == 0:
					info_lines.append(f"Information: [{idx}] {disp_name}: 0 total / 0 after dedup / took {t:.1f}s{err_str}{to_str}")
				else:
					info_lines.append(f"Information: [{idx}] {disp_name}: {s['total']} total / {s['deduped']} after dedup / start {start_t:.1f}s / end {end_t:.1f}s{err_str}{to_str}")

			for line in info_lines:
				_emit_sys(f'! {line}', engine_url='! Information line.', desc_link='https://info.placeholder', pub_date=9999999999, seeds='?', leech='?')
