"""Disney TVE's Widevine license after its token ran out. Nothing renews the token between tunes, and a player that
asks for a license without tuning first (a saved recording, hours later) is refused with 401: the proxy then mints the
channel again and asks once more (app/routes/play.py), and the scraper drops what it kept (expire_cached_stream)."""
from types import SimpleNamespace

import pytest
from flask import Flask

from app import models
from app.routes import play
from app.scrapers.disney_tve import DisneyTVEScraper

STREAM_URL = 'disney-tve://001/VDKA0_x/abc-id'
KEPT = {'disney_streams': {'VDKA0_x': {'key': 'abc', 'rights_ctx': 'old-rights', 'manifest_url': 'old.mpd',
                                       'cached_at': 4e9},
                           'VDKA0_y': {'key': 'abc', 'rights_ctx': 'other', 'manifest_url': 'y.mpd', 'cached_at': 4e9}},
        'disney_bam_tokens': {'abc': {'token': 'stale', 'exp': 4e9}, 'fx': {'token': 'fx-token', 'exp': 4e9}}}


def test_expiring_a_stream_drops_it_and_its_brands_token_and_nothing_else(monkeypatch):
    monkeypatch.setattr(DisneyTVEScraper, '_load_source_cache', lambda self: {k: dict(v) for k, v in KEPT.items()})
    scraper = DisneyTVEScraper(config={})
    scraper.expire_cached_stream('VDKA0_x')
    assert list(scraper.cache['disney_streams']) == ['VDKA0_y']
    assert scraper.cache['disney_bam_tokens'] == {'fx': {'token': 'fx-token', 'exp': 4e9}}
    assert set(scraper._pending_cache_updates) == {'disney_streams', 'disney_bam_tokens'}
    scraper.expire_cached_stream('never-played')        # nothing kept for it: no error
    assert list(scraper.cache['disney_streams']) == ['VDKA0_y']


class _Answer:
    def __init__(self, status, content=b''):
        self.status_code, self.content = status, content


class _Query:
    def __init__(self, row):
        self.row = row

    def join(self, *args, **kwargs):
        return self

    filter = filter_by = join

    def first(self):
        return self.row


@pytest.fixture
def proxy(monkeypatch):
    """post(answers, source=...) -> (the route's response, the tokens sent, the streams minted again)."""
    app = Flask(__name__)
    app.register_blueprint(play.play_bp)

    def post(answers, source='disney_tve', channel=True):
        kept = {k: {name: dict(entry) for name, entry in v.items()} for k, v in KEPT.items()}
        sent, minted = [], []

        class Scraper(DisneyTVEScraper):
            def _load_source_cache(self):
                return kept

            def _mint(self, brand, channel_id, free, fairplay=False):
                minted.append((brand, channel_id))
                kept['disney_bam_tokens']['abc'] = {'token': 'fresh', 'exp': 4e9}
                return {'key': 'abc', 'rights_ctx': 'new-rights', 'manifest_url': 'new.mpd', 'cached_at': 4e9}

        def upstream(url, data=None, headers=None, timeout=None):
            sent.append((headers.get('Authorization'), headers.get('x-playback-rights-authorization')))
            return answers.pop(0)

        monkeypatch.setattr(play.registry, 'get', lambda name: Scraper)
        row = SimpleNamespace(id=1, name=source, config={})
        monkeypatch.setattr(models, 'Source', SimpleNamespace(query=_Query(row), name='name'))
        monkeypatch.setattr(play, 'Channel', SimpleNamespace(
            query=_Query(SimpleNamespace(stream_url=STREAM_URL) if channel else None), source_channel_id='id'))
        monkeypatch.setattr(play, 'load_source_cache', lambda source_id: kept)
        monkeypatch.setattr(play, 'persist_source_cache_updates',
                            lambda source_id, updates, wait=True: kept.update(updates))
        monkeypatch.setattr(play, '_amazon_sht_redis', lambda: None)
        monkeypatch.setattr(play, '_record_proxy_failure', lambda **kwargs: None)
        monkeypatch.setattr(play._requests, 'post', upstream)
        r = app.test_client().post('/play/%s/license?channel_id=VDKA0_x' % source, data=b'challenge')
        return r, sent, minted

    return post


def test_a_good_token_is_asked_once(proxy):
    r, sent, minted = proxy([_Answer(200, b'license')])
    assert (r.status_code, r.data) == (200, b'license')
    assert sent == [('stale', 'old-rights')] and minted == []


def test_a_401_mints_the_channel_again_and_asks_once_more(proxy):
    r, sent, minted = proxy([_Answer(401, b'{"errors":[{"code":"access-token.invalid"}]}'), _Answer(200, b'license')])
    assert (r.status_code, r.data) == (200, b'license')
    assert sent == [('stale', 'old-rights'), ('fresh', 'new-rights')] and minted == [('001', 'abc-id')]


def test_a_second_401_is_the_answer(proxy):
    r, sent, minted = proxy([_Answer(401), _Answer(401), _Answer(200, b'license')])
    assert r.status_code == 401 and len(sent) == 2 and len(minted) == 1


def test_another_refusal_is_not_tried_again(proxy):
    r, sent, minted = proxy([_Answer(403), _Answer(200, b'license')])
    assert r.status_code == 403 and len(sent) == 1 and minted == []


def test_a_channel_that_is_gone_keeps_the_401(proxy):
    r, sent, minted = proxy([_Answer(401), _Answer(200, b'license')], channel=False)
    assert r.status_code == 401 and len(sent) == 1 and minted == []
