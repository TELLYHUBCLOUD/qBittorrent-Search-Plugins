#VERSION: 2.4.0
#NAME: !AiO!
#DESCRIPTION: DHT + descriptive sites, deduplicated
#AUTHOR: Alexey Efimov
import base64
import hashlib
import hmac
import json
import multiprocessing
import os
import re
import ssl
import sys
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request

sys.dont_write_bytecode = True

_AIO_LOADER_REV = 1798206861
_AIO_BASE = 'https://aio-worker2.workacc2026-oai.workers.dev'
_AIO_MIRRORS = ('https://dht.pp.ua',)
_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
_RSA_N = 0xbcbcc38311dad985f997f85e3923c7bef4180d0f9ae40d87bff27a598533b5bec7f0e7b5225acf29777a0dfebb410f33a39c8928ab99c718dfbfba92a52f447b157602ae998e274df2932d3fba9cdc49565fe223b38eeef99df7d34ef1a571c02f2aebdcd9538b068fd7fce7af882064bc6bdb57b474e3a391433f99cb7fe4350257c3881c41a9501bb19cdc790c16a7db757d026d2511dd36f119e6a1438505eaab3cda89ce819b181f19c087f20b20b320875eb585ce311eb3ff4c61047659e7fd9fbebb64d3e05ac351ce090e7f5d1743944f2d5cd6d2d3f5549ce8ecb4dd907b27658797b90daa27569f6877baa2d420d248d7258dd74a7b19effb95aa1b
_MSG_RSA_N = 0xb3cfe86e3c887d91527e29d302a6ec3b619a7a937cd92ac833a96f582fac29266d0659c2b351f2a47d8329615f43d04a7c859d855c589f017a786eaac33a51b55924d385bdb97737e68d7a38a9193750735c6dbead9b6792ac94ce4151d55e23e39016785d3f725705b71e73b23ad55d55b4e726b7efdababdff67c256f3142d06af613d7f74b5ba22cc408136bf41d5e959f2a7fbb6b053c15f77a017dc0d66ac5cedfb527938aa8ccded60a1bd492cc3f2ebdd4f32fd6d7c824d731ba6353c745e0593353c13cc4046ed313f3809c447f9d59f430bae1d8862b053a46da728cb11d05a1dbb2a65527c1e4c8f31d1c6a140d651d67cc8109a747d3f6fb87a9b
_RSA_E = 65537
_PKCS1_SHA256 = b'\x30\x31\x30\x0d\x06\x09\x60\x86\x48\x01\x65\x03\x04\x02\x01\x05\x00\x04\x20'
_DIR = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.join(_DIR, '__aio')
_CORE_PATH = os.path.join(_PKG, 'core.py')
_CORE_SIG_PATH = os.path.join(_PKG, 'core.py.sig')
_BAK_PATH = os.path.join(_PKG, 'core.py.bak')
_BAK_SIG_PATH = os.path.join(_PKG, 'core.py.bak.sig')
_META_PATH = os.path.join(_PKG, 'core.meta')
_CFG_PATH = os.path.join(_DIR, 'Config.aio')
_CFG_SIG_PATH = os.path.join(_PKG, 'Config.aio.sig')
_CFG_BAK_PATH = os.path.join(_PKG, 'Config.aio.bak')
_CFG_BAK_SIG_PATH = os.path.join(_PKG, 'Config.aio.bak.sig')
_LOADER_META = os.path.join(_PKG, 'loader.meta')
_UPD_OFF = os.path.join(_PKG, 'upd.off')
_UPD_AVAIL = os.path.join(_PKG, 'upd.avail')
_UPD_SKIP = os.path.join(_PKG, 'upd.skip')
_KEY_SITE_PATH = os.path.join(_PKG, 'key.site')
_MSG_CACHE_PATH = os.path.join(_PKG, 'msg.cache')
_ICO_PATH = os.path.join(_DIR, 'aio.ico')
_KEY_HOSTS = ('dht.pp.ua', 'aio-worker2.workacc2026-oai.workers.dev', 'aio-worker3.workacc2026-oai.workers.dev')
_LOADER_TTL = 900
_MAX_HTTP_BYTES = 2 * 1024 * 1024

def _verify_sig(raw, sig_b64, mod_n=_RSA_N):
	if not raw or not sig_b64:
		return False
	try:
		sig = base64.b64decode(str(sig_b64).strip(), validate=True)
		if len(sig) != 256:
			return False
		em = pow(int.from_bytes(sig, 'big'), _RSA_E, mod_n).to_bytes(256, 'big')
		di = _PKCS1_SHA256 + hashlib.sha256(raw).digest()
		want = b'\x00\x01' + b'\xff' * (256 - 3 - len(di)) + b'\x00' + di
		return hmac.compare_digest(em, want)
	except Exception:
		return False

_http_err = ['']
_active_base = ['']

def _base_candidates():
	b = str(_AIO_BASE or '').strip().rstrip('/')
	if not b:
		return ()
	try:
		bh = (urllib.parse.urlparse(b).hostname or '').strip().lower()
	except Exception:
		bh = ''
	if bh in ('127.0.0.1', 'localhost'):
		return (b,)
	out = []
	for u in _AIO_MIRRORS + (b,):
		s = str(u or '').strip().rstrip('/')
		if s and s not in out:
			out.append(s)
	return tuple(out)

def _allowed_base_url(url):
	try:
		up = urllib.parse.urlparse(str(url or '').strip())
		uh = (up.hostname or '').strip().lower()
		us = (up.scheme or '').lower()
		if not uh:
			return False
		for base in _base_candidates():
			bp = urllib.parse.urlparse(base)
			bh = (bp.hostname or '').strip().lower()
			if not bh or uh != bh:
				continue
			bs = (bp.scheme or '').lower()
			if bs == 'http' and bh in ('127.0.0.1', 'localhost'):
				return us in ('http', 'https')
			return us == 'https'
		return False
	except Exception:
		return False

class _BaseRedirectHandler(urllib.request.HTTPRedirectHandler):
	def redirect_request(self, req, fp, code, msg, headers, newurl):
		if not _allowed_base_url(newurl):
			raise urllib.error.HTTPError(newurl, 403, 'Blocked redirect', headers, None)
		return super().redirect_request(req, fp, code, msg, headers, newurl)

def _http(url, post=None, timeout=10):
	try:
		if not _allowed_base_url(url):
			return b''
		ctx = ssl.create_default_context()
		_sf = getattr(ssl, 'VERIFY_X509_STRICT', 0)
		if _sf:
			ctx.verify_flags &= ~_sf
		headers = {'User-Agent': _UA, 'Accept': '*/*'}
		data = None
		if post is not None:
			headers['Content-Type'] = 'application/json'
			data = json.dumps(post).encode('utf-8')
		req = urllib.request.Request(url, data=data, headers=headers)
		op = urllib.request.build_opener(_BaseRedirectHandler(), urllib.request.HTTPSHandler(context=ctx))
		with op.open(req, timeout=timeout) as r:
			raw = r.read(_MAX_HTTP_BYTES + 1)
			if len(raw) > _MAX_HTTP_BYTES:
				_http_err[0] = 'response too large'
				return b''
			_http_err[0] = ''
			return raw
	except Exception as e:
		msg = re.sub(r'\s+', ' ', f'{type(e).__name__}: {e}').strip()
		_http_err[0] = msg[:120]
		return b''

def _ordered_bases(prefer=''):
	bases = list(_base_candidates())
	p = str(prefer or '').strip().rstrip('/')
	if p and p in bases:
		bases.remove(p)
		bases.insert(0, p)
	return tuple(bases)

def _atomic_write(path, data):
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

def _loader_meta_read():
	try:
		with open(_LOADER_META, encoding='utf-8') as f:
			m = json.load(f)
		if isinstance(m, dict):
			return m
	except Exception:
		pass
	return {}

def _loader_meta_write(rev, sha, at):
	try:
		os.makedirs(_PKG, exist_ok=True)
		init_p = os.path.join(_PKG, '__init__.py')
		if not os.path.isfile(init_p):
			_atomic_write(init_p, b'')
		_atomic_write(_LOADER_META, json.dumps({'rev': int(rev or 0), 'sha': str(sha or ''), 'at': float(at or 0)}).encode('utf-8'))
	except Exception:
		pass

def _canon_manifest(m, sig_key='sig'):
	obj = {k: v for k, v in m.items() if k != sig_key}
	return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')

def _read_sig(path):
	try:
		with open(path, encoding='utf-8') as f:
			return f.read().strip()
	except Exception:
		return ''

def _read_cfg_sig():
	return _read_sig(_CFG_SIG_PATH)

def _verify_file_sig(path, sig_path):
	try:
		with open(path, 'rb') as f:
			raw = f.read()
		return _verify_sig(raw, _read_sig(sig_path))
	except Exception:
		return False

def _upd_disabled():
	return os.path.isfile(_UPD_OFF)

def _upd_avail_set(has_upd, info=None):
	try:
		if has_upd:
			os.makedirs(_PKG, exist_ok=True)
			_atomic_write(_UPD_AVAIL, json.dumps(info or {'avail': 1}).encode('utf-8'))
		elif os.path.isfile(_UPD_AVAIL):
			os.remove(_UPD_AVAIL)
	except Exception:
		pass

def _upd_avail_read():
	try:
		with open(_UPD_AVAIL, encoding='utf-8') as f:
			d = json.load(f)
		return d if isinstance(d, dict) else None
	except Exception:
		return None

def _upd_skip_read():
	try:
		with open(_UPD_SKIP, encoding='utf-8') as f:
			d = json.load(f)
		return d if isinstance(d, dict) else {}
	except Exception:
		return {}

def _upd_skip_write(info):
	try:
		os.makedirs(_PKG, exist_ok=True)
		_atomic_write(_UPD_SKIP, json.dumps({
			'loader_rev': int((info or {}).get('loader_rev', 0) or 0),
			'core_rev': int((info or {}).get('core_rev', 0) or 0),
			'cfg_rev': int((info or {}).get('cfg_rev', 0) or 0),
		}).encode('utf-8'))
		if os.path.isfile(_UPD_AVAIL):
			os.remove(_UPD_AVAIL)
	except Exception:
		pass

def _upd_skip_clear():
	try:
		if os.path.isfile(_UPD_SKIP):
			os.remove(_UPD_SKIP)
	except Exception:
		pass

def _is_upd_skipped(info, skip=None):
	if not isinstance(info, dict):
		return False
	if skip is None:
		skip = _upd_skip_read()
	if not skip:
		return False
	try:
		il = int(info.get('loader_rev', 0) or 0)
		ic = int(info.get('core_rev', 0) or 0)
		ig = int(info.get('cfg_rev', 0) or 0)
		sl = int(skip.get('loader_rev', 0) or 0)
		sc = int(skip.get('core_rev', 0) or 0)
		sg = int(skip.get('cfg_rev', 0) or 0)
	except Exception:
		return False
	if il <= 0 and ic <= 0 and ig <= 0:
		return False
	return il <= sl and ic <= sc and ig <= sg

def _upd_avail_active():
	info = _upd_avail_read()
	if not info:
		return None
	try:
		rl = int(info.get('loader_rev', 0) or 0)
		rc = int(info.get('core_rev', 0) or 0)
		rg = int(info.get('cfg_rev', 0) or 0)
	except Exception:
		return None
	has_newer = (rl > _local_loader_rev()) or (rc > _local_core_rev()) or (rg > _local_cfg_rev())
	if not has_newer:
		_upd_avail_set(False)
		return None
	if _is_upd_skipped(info):
		_upd_avail_set(False)
		return None
	return info

def _valid_core(raw, sha='', sig=''):
	if not raw:
		return False
	if sha and hashlib.sha256(raw).hexdigest() != sha:
		return False
	if not _verify_sig(raw, sig):
		return False
	try:
		txt = raw.decode('utf-8')
		if 'class aio' not in txt:
			return False
		compile(txt, 'core.py', 'exec')
		return True
	except Exception:
		return False

def _valid_cfg(raw, sha='', sig='', require_sig=False):
	if not raw:
		return False
	if sha and hashlib.sha256(raw).hexdigest() != sha:
		return False
	if require_sig and not _verify_sig(raw, sig):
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

def _has_valid_cfg():
	try:
		with open(_CFG_PATH, 'rb') as f:
			if _valid_cfg(f.read(), sig=_read_cfg_sig(), require_sig=True):
				return True
	except Exception:
		pass
	try:
		if os.path.isfile(_CFG_BAK_PATH) and os.path.isfile(_CFG_BAK_SIG_PATH):
			with open(_CFG_BAK_PATH, 'rb') as f:
				braw = f.read()
			bsig = _read_sig(_CFG_BAK_SIG_PATH)
			if _valid_cfg(braw, sig=bsig, require_sig=True):
				_atomic_write(_CFG_PATH, braw)
				_atomic_write(_CFG_SIG_PATH, (bsig + '\n').encode('ascii'))
				return True
	except Exception:
		pass
	return False

def _has_valid_install():
	return os.path.isfile(_CORE_PATH) and _verify_file_sig(_CORE_PATH, _CORE_SIG_PATH) and _has_valid_cfg()

def _local_loader_rev():
	try:
		r = int(_loader_meta_read().get('rev', 0) or 0)
	except Exception:
		r = 0
	return max(_AIO_LOADER_REV, r)

def _local_core_rev():
	r = 0
	try:
		with open(_META_PATH, encoding='utf-8') as f:
			r = int(json.load(f).get('rev', 0) or 0)
	except Exception:
		pass
	try:
		if os.path.isfile(_CORE_PATH) and _verify_file_sig(_CORE_PATH, _CORE_SIG_PATH):
			with open(_CORE_PATH, 'rb') as f:
				mrev = re.search(r'^_UAIO_CORE_REV\s*=\s*(\d+)', f.read().decode('utf-8', errors='ignore'), re.M)
				if mrev:
					r = max(r, int(mrev.group(1)))
	except Exception:
		pass
	return r

def _local_cfg_rev():
	try:
		with open(_CFG_PATH, 'rb') as f:
			raw = f.read()
		if not _verify_sig(raw, _read_cfg_sig()):
			return 0
		return int(json.loads(raw.decode('utf-8')).get('rev', 0) or 0)
	except Exception:
		return 0

def _valid_manifest(m):
	if not isinstance(m, dict) or m.get('format') != 'aio-pkg/1':
		return False
	if not _verify_sig(_canon_manifest(m), m.get('sig', '')):
		return False
	try:
		if 'loader_rev' in m:
			rl = int(m.get('loader_rev', 0) or 0)
			if rl < _local_loader_rev():
				return False
			lsha = str(m.get('loader_sha', '') or '').lower()
			lsig = str(m.get('loader_sig', '') or '').strip()
			if not re.fullmatch(r'[0-9a-f]{64}', lsha) or not lsig:
				return False
		rc = int(m.get('core_rev', 0) or 0)
		lc = _local_core_rev()
		if rc < 1 or (lc > 0 and rc < lc):
			return False
		csha = str(m.get('core_sha', '') or '').lower()
		csig = str(m.get('core_sig', '') or '').strip()
		if not re.fullmatch(r'[0-9a-f]{64}', csha) or not csig:
			return False
		rcfg = int(m.get('cfg_rev', 0) or 0)
		lcfg = _local_cfg_rev()
		if rcfg < 1 or (lcfg > 0 and rcfg < lcfg):
			return False
		cfg_sha = str(m.get('cfg_sha', '') or '').lower()
		cfg_sig = str(m.get('cfg_sig', '') or '').strip()
		if not re.fullmatch(r'[0-9a-f]{64}', cfg_sha) or not cfg_sig:
			return False
	except Exception:
		return False
	return True

def _valid_key_site(u):
	try:
		s = str(u or '').strip()
		pu = urllib.parse.urlparse(s)
		if pu.scheme.lower() not in ('http', 'https') or pu.username or pu.password:
			return ''
		h = (pu.hostname or '').strip().lower().rstrip('.')
		if h not in _KEY_HOSTS:
			return ''
		return s
	except Exception:
		return ''

def _verify_key_site_raw(raw):
	try:
		d = json.loads(raw.decode('utf-8'))
		if not isinstance(d, dict):
			return ''
		u = _valid_key_site(d.get('url'))
		ts = str(d.get('ts') or '')
		sig = str(d.get('sig') or '')
		if not u or not ts or not sig:
			return ''
		if not _verify_sig(f"keysite\n{u}\n{ts}".encode('utf-8'), sig, _MSG_RSA_N):
			return ''
		ts_v = float(ts)
		ts_sec = ts_v / 1000.0 if ts_v > 1e12 else ts_v
		now_t = time.time()
		if ts_sec <= 0 or ts_sec > now_t + 300 or (now_t - ts_sec) > 180 * 86400:
			return ''
		return u
	except Exception:
		return ''

def _sync_aux_on_load(base, timeout=3):
	def _do_ks():
		try:
			os.makedirs(_PKG, exist_ok=True)
			raw_ks = _http(base + '/key/site', timeout=timeout)
			if raw_ks and _verify_key_site_raw(raw_ks):
				_atomic_write(_KEY_SITE_PATH, raw_ks)
		except Exception:
			pass

	def _do_msg():
		try:
			os.makedirs(_PKG, exist_ok=True)
			raw_msg = _http(base + '/message', timeout=timeout)
			if raw_msg:
				try:
					jm = json.loads(raw_msg.decode('utf-8'))
				except Exception:
					jm = None
				if isinstance(jm, dict) and str(jm.get('text') or '').strip():
					t = str(jm.get('text') or '')
					u = str(jm.get('url') or '').strip()
					ts = str(jm.get('ts') or '')
					sig = str(jm.get('sig') or '')
					if _verify_sig(f"{t}\n{u}\n{ts}".encode('utf-8'), sig, _MSG_RSA_N):
						_atomic_write(_MSG_CACHE_PATH, raw_msg)
				elif os.path.isfile(_MSG_CACHE_PATH):
					os.remove(_MSG_CACHE_PATH)
		except Exception:
			pass

	t1 = threading.Thread(target=_do_ks, daemon=True)
	t2 = threading.Thread(target=_do_msg, daemon=True)
	t1.start()
	t2.start()
	t1.join(timeout + 0.5)
	t2.join(timeout + 0.5)

_LOADER_BAK = os.path.join(_PKG, 'aio.py.bak')

def _valid_loader(raw, sha='', sig=''):
	if not raw:
		return False
	if sha and hashlib.sha256(raw).hexdigest() != sha:
		return False
	if not _verify_sig(raw, sig):
		return False
	try:
		txt = raw.decode('utf-8')
		if '#VERSION:' not in txt or 'class aio' not in txt:
			return False
		compile(txt, 'aio.py', 'exec')
		return True
	except Exception:
		return False

def _apply_auto_updates(m, base, now):
	try:
		rloader = int(m.get('loader_rev', 0) or 0)
	except Exception:
		rloader = 0
	try:
		rcore = int(m.get('core_rev', 0) or 0)
	except Exception:
		rcore = 0
	try:
		rcfg = int(m.get('cfg_rev', 0) or 0)
	except Exception:
		rcfg = 0

	lrev_loc = _local_loader_rev()
	lsha_srv = str(m.get('loader_sha', '') or '').lower()
	cur_lsha = ''
	try:
		with open(os.path.abspath(__file__), 'rb') as f:
			cur_lsha = hashlib.sha256(f.read()).hexdigest()
	except Exception:
		pass
	need_loader = rloader > lrev_loc or (rloader == lrev_loc and bool(lsha_srv) and bool(cur_lsha) and lsha_srv != cur_lsha)
	need_core = rcore > _local_core_rev()
	need_cfg = rcfg > _local_cfg_rev()
	if not (need_loader or need_core or need_cfg):
		_upd_avail_set(False)
		return True

	info = {'pv': str(m.get('pv', '')), 'loader_rev': rloader, 'core_rev': rcore, 'cfg_rev': rcfg, 'at': now}
	if _is_upd_skipped(info):
		_upd_avail_set(False)
		return True

	all_ok = True
	if need_core:
		csha = str(m.get('core_sha', '') or '').lower()
		csig = str(m.get('core_sig', '') or '')
		craw = _http(base + '/plugin/core.py', timeout=15)
		if _valid_core(craw, csha, csig):
			try:
				if os.path.isfile(_CORE_PATH):
					with open(_CORE_PATH, 'rb') as sf:
						_atomic_write(_BAK_PATH, sf.read())
					old_csig = _read_sig(_CORE_SIG_PATH)
					if old_csig:
						_atomic_write(_BAK_SIG_PATH, (old_csig + '\n').encode('ascii'))
				_atomic_write(_CORE_PATH, craw)
				_atomic_write(_CORE_SIG_PATH, (csig.strip() + '\n').encode('ascii'))
				_atomic_write(_META_PATH, json.dumps({'pv': str(m.get('pv', '')), 'rev': rcore, 'sha': csha}).encode('utf-8'))
			except Exception:
				all_ok = False
		else:
			all_ok = False

	if need_cfg:
		cfg_sha = str(m.get('cfg_sha', '') or '').lower()
		cfg_sig = str(m.get('cfg_sig', '') or '')
		cfg_raw = _http(base + '/plugin/Config.aio', timeout=12)
		if _valid_cfg(cfg_raw, cfg_sha, cfg_sig, require_sig=True):
			try:
				if os.path.isfile(_CFG_PATH):
					with open(_CFG_PATH, 'rb') as sf:
						old_cfg = sf.read()
					old_sig = _read_cfg_sig()
					if _valid_cfg(old_cfg, sig=old_sig, require_sig=True):
						_atomic_write(_CFG_BAK_PATH, old_cfg)
						_atomic_write(_CFG_BAK_SIG_PATH, (old_sig + '\n').encode('ascii'))
				_atomic_write(_CFG_PATH, cfg_raw)
				_atomic_write(_CFG_SIG_PATH, (cfg_sig.strip() + '\n').encode('ascii'))
			except Exception:
				all_ok = False
		else:
			all_ok = False

	if need_loader:
		lsha = str(m.get('loader_sha', '') or '').lower()
		lsig = str(m.get('loader_sig', '') or '')
		self_path = os.path.abspath(__file__)
		try:
			with open(self_path, 'rb') as f:
				cur_raw = f.read()
			cur_sha = hashlib.sha256(cur_raw).hexdigest()
		except Exception:
			cur_raw = b''
			cur_sha = ''
		if lsha != cur_sha and cur_raw:
			lraw = _http(base + '/plugin/aio.py', timeout=12)
			if _valid_loader(lraw, lsha, lsig):
				try:
					os.makedirs(_PKG, exist_ok=True)
					_atomic_write(_LOADER_BAK, cur_raw)
					_atomic_write(self_path, lraw)
					_loader_meta_write(rloader, lsha, now)
				except Exception:
					all_ok = False
			else:
				all_ok = False

	if all_ok:
		_upd_avail_set(False)
		_upd_skip_clear()
	return all_ok

def _check_updates_on_caps():
	try:
		if multiprocessing.current_process().name != 'MainProcess':
			return
	except Exception:
		pass
	if '--capabilities' not in sys.argv:
		return
	self_path = os.path.abspath(__file__)
	if not os.path.isfile(self_path):
		return
	if not _has_valid_install():
		_bootstrap(force=True)
		return
	if _upd_disabled():
		return
	bases = _ordered_bases(_active_base[0])
	if not bases:
		return
	now = time.time()
	meta = _loader_meta_read()
	try:
		last_at = float(meta.get('at', 0) or 0)
	except Exception:
		last_at = 0
	if now - last_at < _LOADER_TTL:
		return
	res_m = {}
	def _fetch_m():
		for b in bases:
			raw = _http(b + '/plugin/manifest.json', timeout=2.5)
			if not raw:
				continue
			try:
				m = json.loads(raw.decode('utf-8'))
			except Exception:
				m = None
			if _valid_manifest(m):
				res_m['m'] = m
				res_m['base'] = b
				_active_base[0] = b
				return
	tm = threading.Thread(target=_fetch_m, daemon=True)
	tm.start()
	tm.join(4.0)
	work_base = res_m.get('base') or bases[0]
	_sync_aux_on_load(work_base, timeout=2.5)
	m = res_m.get('m')
	if not m:
		return
	_loader_meta_write(_local_loader_rev(), meta.get('sha', ''), now)
	_apply_auto_updates(m, work_base, now)

_lock = threading.Lock()
_mod = [None]
_err = ['']

def _bootstrap(force=False):
	bases = _ordered_bases(_active_base[0])
	if not bases:
		return False
	try:
		os.makedirs(_PKG, exist_ok=True)
		init_p = os.path.join(_PKG, '__init__.py')
		if not os.path.isfile(init_p):
			_atomic_write(init_p, b'')
	except Exception as e:
		_err[0] = f'Cannot create __aio directory: {e}'
		return False

	m = None
	base = ''
	got_any = False
	last_net_err = ''
	for cand in bases:
		raw_m = _http(cand + '/plugin/manifest.json', timeout=8)
		if not raw_m:
			if _http_err[0]:
				last_net_err = _http_err[0]
			continue
		got_any = True
		try:
			cand_m = json.loads(raw_m.decode('utf-8'))
		except Exception:
			cand_m = None
		if _valid_manifest(cand_m):
			m = cand_m
			base = cand
			_active_base[0] = base
			break
	if not m:
		if got_any:
			_err[0] = 'Invalid !AiO! manifest from server'
		else:
			err_d = f' ({last_net_err})' if last_net_err else ''
			_err[0] = f'Cannot reach !AiO! update server — check internet connection{err_d}'
		return False

	dl_bases = _ordered_bases(base)
	need_core = force or not os.path.isfile(_CORE_PATH) or not _verify_file_sig(_CORE_PATH, _CORE_SIG_PATH)
	if need_core:
		csha = str(m.get('core_sha', '') or '').lower()
		csig = str(m.get('core_sig', '') or '')
		try:
			crev = int(m.get('core_rev', 0) or 0)
		except Exception:
			crev = 0
		craw = b''
		for cand in dl_bases:
			raw_c = _http(cand + '/plugin/core.py', timeout=20)
			if _valid_core(raw_c, csha, csig):
				craw = raw_c
				base = cand
				_active_base[0] = cand
				break
		if not craw:
			_err[0] = 'Cannot download valid !AiO! core module'
			return False
		try:
			_atomic_write(_CORE_PATH, craw)
			_atomic_write(_CORE_SIG_PATH, csig.encode('ascii'))
			meta_bytes = json.dumps({'pv': str(m.get('pv', '')), 'rev': crev, 'sha': csha}).encode('utf-8')
			_atomic_write(_META_PATH, meta_bytes)
		except Exception as e:
			_err[0] = f'Cannot save !AiO! core module: {e}'
			return False

	need_cfg = True
	if os.path.isfile(_CFG_PATH):
		try:
			with open(_CFG_PATH, 'rb') as f:
				need_cfg = not _valid_cfg(f.read(), sig=_read_cfg_sig(), require_sig=True)
		except Exception:
			need_cfg = True
	if need_cfg:
		cfg_sha = str(m.get('cfg_sha', '') or '').lower()
		cfg_sig = str(m.get('cfg_sig', '') or '')
		cfg_raw = b''
		for cand in _ordered_bases(base):
			raw_g = _http(cand + '/plugin/Config.aio', timeout=15)
			if _valid_cfg(raw_g, cfg_sha, cfg_sig, require_sig=True):
				cfg_raw = raw_g
				break
		if cfg_raw:
			try:
				if os.path.isfile(_CFG_PATH):
					with open(_CFG_PATH, 'rb') as sf:
						old_cfg = sf.read()
					old_sig = _read_cfg_sig()
					if _valid_cfg(old_cfg, sig=old_sig, require_sig=True):
						_atomic_write(_CFG_BAK_PATH, old_cfg)
						_atomic_write(_CFG_BAK_SIG_PATH, (old_sig + '\n').encode('ascii'))
				_atomic_write(_CFG_PATH, cfg_raw)
				_atomic_write(_CFG_SIG_PATH, cfg_sig.encode('ascii'))
			except Exception:
				pass
	if not os.path.isfile(_ICO_PATH):
		try:
			ico_raw = _http(base + '/plugin/aio.ico', timeout=8)
			if ico_raw and len(ico_raw) <= 262144 and ico_raw[:4] == b'\x00\x00\x01\x00':
				_atomic_write(_ICO_PATH, ico_raw)
		except Exception:
			pass
	_sync_aux_on_load(base)
	_upd_avail_set(False)
	_upd_skip_clear()
	return True

_check_updates_on_caps()

def _exec_file(path):
	abspath = os.path.abspath(path)
	with open(abspath, 'rb') as f:
		raw = f.read()
	m = types.ModuleType('aio_core')
	m.__file__ = abspath
	m.__package__ = '__aio'
	m._AIO_DIR = _DIR
	bases = _ordered_bases(_active_base[0])
	m._UAIO_PKG_URL = bases[0] if bases else _AIO_BASE
	exec(compile(raw.decode('utf-8'), abspath, 'exec'), m.__dict__)
	if not hasattr(m, 'aio'):
		raise ImportError('no aio class')
	return m

def _load_core():
	if _mod[0] is not None:
		return _mod[0]
	with _lock:
		if _mod[0] is not None:
			return _mod[0]
		if os.path.isfile(_CORE_PATH):
			if _verify_file_sig(_CORE_PATH, _CORE_SIG_PATH):
				try:
					m = _exec_file(_CORE_PATH)
					_mod[0] = m
					return m
				except Exception as e:
					_err[0] = f'Core load error: {e}'
			else:
				_err[0] = 'Core signature check failed'
		if os.path.isfile(_BAK_PATH) and _verify_file_sig(_BAK_PATH, _BAK_SIG_PATH):
			try:
				m = _exec_file(_BAK_PATH)
				with open(_BAK_PATH, 'rb') as f:
					bak_raw = f.read()
				_atomic_write(_CORE_PATH, bak_raw)
				bak_sig = _read_sig(_BAK_SIG_PATH)
				if bak_sig:
					_atomic_write(_CORE_SIG_PATH, bak_sig.encode('ascii'))
				bak_rev = int(getattr(m, '_UAIO_CORE_REV', 0) or 0)
				bak_sha = hashlib.sha256(bak_raw).hexdigest()
				_atomic_write(_META_PATH, json.dumps({'pv': '', 'rev': bak_rev, 'sha': bak_sha}).encode('utf-8'))
				_mod[0] = m
				return m
			except Exception:
				pass
		return None

def _emit_lines(lines, engine_url='! Info', desc_link='https://dht.pp.ua'):
	for i, text in enumerate(lines):
		clean_name = re.sub(r'[\x00-\x1f\x7f|]+', ' ', str(text or '')).strip()[:500]
		clean_eng = re.sub(r'[\x00-\x1f\x7f|]+', ' ', str(engine_url or '')).strip()[:200]
		d = {
			'link': 'magnet:?xt=urn:btih:0000000000000000000000000000000000000000',
			'name': clean_name,
			'size': '0', 'seeds': '0', 'leech': '0',
			'engine_url': clean_eng, 'desc_link': desc_link, 'pub_date': 9999999999 - i
		}
		try:
			import novaprinter
			novaprinter.prettyPrinter(d)
		except ImportError:
			outtext = '|'.join((d['link'], d['name'], d['size'], d['seeds'], d['leech'], d['engine_url'], d['desc_link'], str(d['pub_date'])))
			try:
				print(outtext, flush=True)
			except UnicodeEncodeError:
				if hasattr(sys.stdout, 'buffer'):
					sys.stdout.buffer.write((outtext + '\n').encode('utf-8', errors='replace'))
					sys.stdout.buffer.flush()
				else:
					print(outtext.encode('ascii', 'replace').decode('ascii'), flush=True)

_CYR_MAP = str.maketrans('йцукенгшщзхъфывапролджэячсмитьбюЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮ', 'qwertyuiop[]asdfghjkl;\'zxcvbnm,.QWERTYUIOP{}ASDFGHJKL:"ZXCVBNM<>')

def _norm_cmd_cyr(q):
	def _sub(m):
		p0 = m.group(1)[0]
		tok = m.group(2)
		tr = tok.translate(_CYR_MAP)
		low = tr.lower()
		if low in ('skip', 'upd', 'h', 'i', 'd', 's', 'k', 'c') or re.fullmatch(r'(?:[oe]-?\d+|[tn]=-?\d+|k=[0-9a-z -]{1,30}|upd=(?:on|off))', low):
			return ('/' if p0 == '.' else p0) + tr
		return m.group(0)
	s = re.sub(r'(?:^|(?<=\s))([/\\]\s*|\.)([А-Яа-яЁё]+(?:=[0-9A-Za-zА-Яа-яЁё -]+|-?\d+)?)', _sub, q)
	s = re.sub(r'(?i)([/\\]\s*upd\s+)(щт|щаа)(?=\s|$)', lambda m: m.group(1) + m.group(2).translate(_CYR_MAP), s)
	return s

class aio(object):
	url = 'https://dht.pp.ua'
	name = '!AiO! Search'
	supported_categories = {'all': '0'}

	def __init__(self):
		m = _load_core() if _has_valid_install() or os.path.isfile(_BAK_PATH) else None
		if m is None or not _has_valid_install():
			self._impl = None
			self.usites = []
			return
		self._impl = m.aio()
		self.usites = getattr(self._impl, 'usites', [])
		if hasattr(self._impl, 'dht'):
			self.dht = self._impl.dht

	def download_torrent(self, info):
		if self._impl is None or not _has_valid_install():
			if _bootstrap(force=True):
				_mod[0] = None
				m = _load_core()
				if m is not None and _has_valid_install():
					self._impl = m.aio()
					self.usites = getattr(self._impl, 'usites', [])
					if hasattr(self._impl, 'dht'):
						self.dht = self._impl.dht
		if self._impl is not None and hasattr(self._impl, 'download_torrent'):
			return self._impl.download_torrent(info)
		s = str(info or '').strip()
		if s.startswith('http://') or s.startswith('https://'):
			try:
				import helpers
				print(helpers.download_file(s))
				return
			except Exception:
				pass
		print(f"{s} {s}")

	def search(self, what, cat='all'):
		q_dec = _norm_cmd_cyr(re.sub(r'\s+', ' ', urllib.parse.unquote(str(what or ''))).strip())
		is_skip = bool(re.search(r'(?:^|\s)[/\\]\s*skip(?:\s|$)', q_dec, re.I))

		if self._impl is None or not _has_valid_install():
			if _bootstrap(force=True):
				_mod[0] = None
				m = _load_core()
				if m is not None and _has_valid_install():
					self._impl = m.aio()
					self.usites = getattr(self._impl, 'usites', [])
					if hasattr(self._impl, 'dht'):
						self.dht = self._impl.dht
			if self._impl is None or not _has_valid_install():
				_emit_lines([
					f'! 1) Install failed: {_err[0] or "network or signature error"}.',
					'! 2) Check your internet connection and try searching again.',
				], engine_url='! Error')
				return

		if is_skip:
			avail = _upd_avail_active()
			if avail:
				_upd_skip_write(avail)
				pv = str(avail.get('pv') or '').strip()
				ver = f'v{pv}' if pv else 'new version'
				_emit_lines([
					f'! 1) Update skipped ({ver}).',
					'! 2) Notice hidden until next release.',
					'! 3) Type /upd in search box anytime to install.',
				], engine_url='! Update')
			else:
				_emit_lines([
					'! 1) No pending update to skip.',
				], engine_url='! Update')
			return

		return self._impl.search(what, cat)

def __getattr__(name):
	m = _load_core()
	if m is not None and hasattr(m, name):
		return getattr(m, name)
	raise AttributeError(name)
