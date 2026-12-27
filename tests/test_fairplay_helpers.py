"""The FairPlay helpers every scraper shares (app/scrapers/base.py) and the
session merge on save (app/config_store.py)."""
import base64
import json
import time

import pytest
from flask import Flask

from app import config_store
from app.extensions import db
from app.models import SourceCache
from app.scrapers import base
from app.scrapers.base import BaseScraper


class _Scraper(BaseScraper):
    source_name = 'test'

    def fetch_channels(self):
        return []

    def fetch_epg(self, channels, **kwargs):
        return []

    def resolve(self, raw_url):
        return raw_url


def _scraper(sessions=None):
    s = _Scraper({})
    s._cache = {'fairplay_sessions': sessions} if sessions is not None else {}
    return s


# ── process_fairplay_license_response ─────────────────────────────────────────

def _unwrapper(steps, path=''):
    return type('S', (_Scraper,), {
        'fairplay_unwrapper': steps,
        'fairplay_unwrapper_params': {'path_data': path} if path else {},
    })


def test_bare_ckc_is_returned_as_is():
    assert _Scraper.process_fairplay_license_response(b'\x00\x01ckc') == b'\x00\x01ckc'


def test_json_then_base64():
    body = json.dumps({'ckc': base64.b64encode(b'KEY').decode()}).encode()
    assert _unwrapper('json,base64', 'ckc').process_fairplay_license_response(body) == b'KEY'


def test_json_path_walks_dicts_and_list_indexes():
    body = json.dumps({'a': {'b': [{'x': 'no'}, {'x': base64.b64encode(b'KEY').decode()}]}}).encode()
    assert _unwrapper('json,base64', 'a/b/1/x').process_fairplay_license_response(body) == b'KEY'
    assert _unwrapper('json,base64', 'a.b.1.x').process_fairplay_license_response(body) == b'KEY'


def test_base64_without_padding():
    unpadded = base64.b64encode(b'KEYS').rstrip(b'=')
    assert unpadded != base64.b64encode(b'KEYS')
    assert _unwrapper('base64').process_fairplay_license_response(unpadded + b'\n') == b'KEYS'


@pytest.mark.parametrize('body', [
    b'{"error": "denied"}',              # an error sent with HTTP 200
    b'{"a": {"b": []}}',                 # the list index is past the end
    b'{"a": "text"}',                    # the path runs into a string
])
def test_missing_key_raises_instead_of_returning_the_error_body(body):
    with pytest.raises(ValueError):
        _unwrapper('json,base64', 'a/b/0').process_fairplay_license_response(body)


def test_empty_answer_raises():
    with pytest.raises(ValueError):
        _unwrapper('base64').process_fairplay_license_response(b'  \n')


def test_vix_answer():
    from app.scrapers.vix import ViXScraper
    body = json.dumps({'ckc': base64.b64encode(b'KEY').decode()}).encode()
    assert ViXScraper.process_fairplay_license_response(body) == b'KEY'
    with pytest.raises(ValueError):
        ViXScraper.process_fairplay_license_response(b'{"message": "Forbidden"}')


def test_directv_drops_a_refused_identity():
    from app.scrapers.directv import DirectvScraper
    cached = {'directv_fairplay_identity': {'cookie': 'c'}}
    for status in (200, 401, 403):
        assert DirectvScraper.fairplay_license_rejected(status, cached) == {'directv_fairplay_identity': None}
    assert DirectvScraper.fairplay_license_rejected(500, cached) is None
    assert DirectvScraper.fairplay_license_rejected(403, {}) is None
    assert BaseScraper.fairplay_license_rejected(403, cached) is None


# ── prepare_fairplay_license_request ──────────────────────────────────────────

def test_license_request_headers_session_wins_over_class():
    cls = type('S', (_Scraper,), {'fairplay_fields': {'license_headers': {'Content-Type': 'a', 'X': '1'}}})
    body, headers = cls.prepare_fairplay_license_request(
        b'spc', {}, {'license_headers': {'Content-Type': 'b', 'Authorization': 't'}})
    assert body == b'spc'
    assert headers == {'Content-Type': 'b', 'X': '1', 'Authorization': 't'}


# ── fairplay_cached ───────────────────────────────────────────────────────────

def test_cached_session_is_reused_without_minting():
    live = {'manifest': 'm', 'expires_at': time.time() + 60}
    s = _scraper({'k': live})
    assert s.fairplay_cached('k', lambda: pytest.fail('minted')) == live
    assert s._pending_cache_updates == {}


def test_expired_session_is_minted_again_and_pruned():
    s = _scraper({'k': {'manifest': 'old', 'expires_at': time.time() - 1},
                  'other': {'manifest': 'gone', 'expires_at': time.time() - 1},
                  'live': {'manifest': 'l', 'expires_at': time.time() + 60}})
    got = s.fairplay_cached('k', lambda: {'manifest': 'new', 'expires_at': time.time() + 60})
    assert got['manifest'] == 'new'
    assert set(s._pending_cache_updates['fairplay_sessions']) == {'k', 'live'}


def test_session_without_expiry_gets_ten_minutes():
    s = _scraper()
    got = s.fairplay_cached('k', lambda: {'manifest': 'm'})
    assert 590 < got['expires_at'] - time.time() <= 600


def test_no_session_is_not_cached():
    s = _scraper()
    assert s.fairplay_cached('k', lambda: None) is None
    assert s._pending_cache_updates == {}


def test_malformed_cache_entries_are_ignored():
    s = _scraper({'bad': 'text', 'k': {'manifest': 'no expiry'}})
    got = s.fairplay_cached('k', lambda: {'manifest': 'new'})
    assert got['manifest'] == 'new'
    assert set(s._pending_cache_updates['fairplay_sessions']) == {'k'}


# ── saving: two channels tuned at once ────────────────────────────────────────

@pytest.fixture
def app_db(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=f'sqlite:///{tmp_path}/t.db',
                      SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    with app.app_context():
        SourceCache.__table__.create(db.engine)
        yield app


def _stored(source_id=1):
    db.session.expire_all()
    return db.session.query(SourceCache).filter_by(source_id=source_id,
                                                   cache_key='fairplay_sessions').one().value


def test_concurrent_tunes_keep_each_others_session(app_db):
    later = time.time() + 300
    # Both scrapers loaded the cache while it was empty, then each saved its own.
    assert config_store.persist_source_cache_updates(1, {'fairplay_sessions': {'a': {'expires_at': later}}})
    assert config_store.persist_source_cache_updates(1, {'fairplay_sessions': {'b': {'expires_at': later}}})
    assert set(_stored()) == {'a', 'b'}


def test_expired_sessions_are_dropped_on_save(app_db):
    assert config_store.persist_source_cache_updates(
        1, {'fairplay_sessions': {'old': {'expires_at': time.time() - 1}}})
    assert config_store.persist_source_cache_updates(
        1, {'fairplay_sessions': {'new': {'expires_at': time.time() + 300}}})
    assert set(_stored()) == {'new'}


def test_newer_session_replaces_the_stored_one(app_db):
    later = time.time() + 300
    config_store.persist_source_cache_updates(1, {'fairplay_sessions': {'a': {'expires_at': later, 'v': 1}}})
    config_store.persist_source_cache_updates(1, {'fairplay_sessions': {'a': {'expires_at': later, 'v': 2}}})
    assert _stored()['a']['v'] == 2


# ── hls_skd_uri ───────────────────────────────────────────────────────────────

class _Response:
    def __init__(self, url, text, status=200):
        self.url, self.text, self.status_code = url, text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise base.requests.HTTPError(f'{self.status_code}')


class _Http:
    """Stands in for requests.Session: pages maps a requested URL to (final URL, text)."""
    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, headers=None, timeout=None):
        self.asked.append(url)
        if url not in self.pages:
            return _Response(url, '', 404)
        final, text = self.pages[url]
        return _Response(final, text)


def _serve(monkeypatch, pages):
    http = _Http(pages)
    monkeypatch.setattr(base.requests, 'Session', lambda: http)
    return http


KEY = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key-1",KEYFORMAT="com.apple.streamingkeydelivery"\nseg.ts\n'
MASTER = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv/low.m3u8\n'


def test_key_in_the_first_playlist(monkeypatch):
    http = _serve(monkeypatch, {'https://a/x.m3u8': ('https://a/x.m3u8', KEY)})
    assert BaseScraper.hls_skd_uri('https://a/x.m3u8', {}) == 'skd://key-1'
    assert http.asked == ['https://a/x.m3u8']


def test_key_in_the_child_playlist(monkeypatch):
    _serve(monkeypatch, {'https://a/p/x.m3u8': ('https://a/p/x.m3u8', MASTER),
                         'https://a/p/v/low.m3u8': ('https://a/p/v/low.m3u8', KEY)})
    assert BaseScraper.hls_skd_uri('https://a/p/x.m3u8', {}) == 'skd://key-1'


def test_child_is_resolved_against_the_address_after_a_redirect(monkeypatch):
    http = _serve(monkeypatch, {'https://a/x.m3u8': ('https://cdn.b/live/x.m3u8', MASTER),
                                'https://cdn.b/live/v/low.m3u8': ('https://cdn.b/live/v/low.m3u8', KEY)})
    assert BaseScraper.hls_skd_uri('https://a/x.m3u8', {}) == 'skd://key-1'
    assert http.asked[1] == 'https://cdn.b/live/v/low.m3u8'


def test_clear_stream_has_no_key(monkeypatch):
    _serve(monkeypatch, {'https://a/x.m3u8': ('https://a/x.m3u8', '#EXTM3U\n#EXTINF:6,\n')})
    assert BaseScraper.hls_skd_uri('https://a/x.m3u8', {}) == ''


def test_http_error_is_raised(monkeypatch):
    _serve(monkeypatch, {})
    with pytest.raises(base.requests.HTTPError):
        BaseScraper.hls_skd_uri('https://a/x.m3u8', {})
