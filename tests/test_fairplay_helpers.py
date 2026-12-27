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

def _ckc_in(where):
    return type('S', (_Scraper,), {'fairplay_ckc': where})


def test_bare_ckc_is_returned_as_is():
    assert _Scraper.process_fairplay_license_response(b'\x00\x01ckc') == b'\x00\x01ckc'


def test_base64_at_a_json_path():
    body = json.dumps({'ckc': base64.b64encode(b'KEY').decode()}).encode()
    assert _ckc_in('json:ckc').process_fairplay_license_response(body) == b'KEY'


def test_json_path_walks_dicts_and_list_indexes():
    body = json.dumps({'a': {'b': [{'x': 'no'}, {'x': base64.b64encode(b'KEY').decode()}]}}).encode()
    assert _ckc_in('json:a/b/1/x').process_fairplay_license_response(body) == b'KEY'


def test_base64_without_padding():
    unpadded = base64.b64encode(b'KEYS').rstrip(b'=')
    assert unpadded != base64.b64encode(b'KEYS')
    assert _ckc_in('base64').process_fairplay_license_response(unpadded + b'\n') == b'KEYS'


@pytest.mark.parametrize('body', [
    b'{"error": "denied"}',              # an error sent with HTTP 200
    b'{"a": {"b": []}}',                 # the list index is past the end
    b'{"a": "text"}',                    # the path runs into a string
    b'{"a": {"b": [7]}}',                # what is there is no text
    b'not json',
])
def test_missing_key_raises_instead_of_returning_the_error_body(body):
    with pytest.raises(ValueError, match='no key in the license answer'):
        _ckc_in('json:a/b/0').process_fairplay_license_response(body)


@pytest.mark.parametrize('where', ['', 'base64', 'json:ckc'])
def test_empty_answer_raises(where):
    with pytest.raises(ValueError):
        _ckc_in(where).process_fairplay_license_response(b'  \n' if where else b'')


def test_vix_answer():
    from app.scrapers.vix import ViXScraper
    body = json.dumps({'ckc': base64.b64encode(b'KEY').decode()}).encode()
    assert ViXScraper.process_fairplay_license_response(body) == b'KEY'
    with pytest.raises(ValueError):
        ViXScraper.process_fairplay_license_response(b'{"message": "Forbidden"}')


# ── what a player is told ─────────────────────────────────────────────────────

def test_the_request_template_goes_out_as_base64_and_the_unwrapper_in_kodis_words():
    cls = type('S', (_Scraper,), {
        'fairplay_fields': {'req_data': 'spc={CHA-B64}', 'license_headers': {'Content-Type': 'text/plain'}},
        'fairplay_ckc': 'json:a/0', 'fairplay_certificate_url': 'https://c/cert'})
    preview = cls.fairplay_preview('http://fc', 'a/b')
    assert preview == {'license_type': 'fairplay', 'req_data': base64.b64encode(b'spc={CHA-B64}').decode(),
                       'license_headers': {'Content-Type': 'text/plain'},
                       'server_certificate_url': 'http://fc/play/test/fairplay/certificate?channel_id=a%2Fb'}
    direct = cls.fairplay_direct({'license_url': 'https://l', 'license_headers': {'X': '1'}, 'expires_at': 5}, {})
    assert direct == {**preview, 'license_url': 'https://l', 'server_certificate_url': 'https://c/cert',
                      'license_headers': {'Content-Type': 'text/plain', 'X': '1'},
                      'unwrapper': 'json,base64', 'unwrapper_params': {'path_data': 'a/0'}, 'expires_at': 5}
    assert _ckc_in('base64').fairplay_direct({'license_url': 'l', 'certificate': 'Q0VSVA=='}, {}) == {
        'license_type': 'fairplay', 'license_url': 'l', 'server_certificate': 'Q0VSVA==', 'unwrapper': 'base64',
        'license_headers': {'Content-Type': 'application/octet-stream'}}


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
