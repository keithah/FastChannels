"""The FairPlay license exchange the proxy makes (BaseScraper.fairplay_license), DirecTV's
second try after a refused identity, and the proxy route's answers (app/routes/play.py)."""
from types import SimpleNamespace

import pytest
from flask import Flask

from app.routes import play
from app.scrapers import base
from app.scrapers.base import BaseScraper
from app.scrapers.directv import DirectvScraper


class _Answer:
    def __init__(self, status, content=b''):
        self.status_code, self.content = status, content


@pytest.fixture
def upstream(monkeypatch):
    """answers: what the license server says to each request. Returns the requests made."""
    answers, sent = [], []

    def post(url, data=None, headers=None, timeout=None, **kwargs):
        sent.append(SimpleNamespace(url=url, data=data, headers=headers))
        return answers.pop(0)
    monkeypatch.setattr(base.requests, 'post', post)
    return answers, sent


SESSION = {'license_url': 'https://license.example/fp', 'license_headers': {'Authorization': 't'}}


def test_the_players_body_goes_up_with_the_sessions_headers_and_the_ckc_comes_back(upstream):
    answers, sent = upstream
    answers.append(_Answer(200, b'ckc'))
    assert BaseScraper.fairplay_license(b'spc', {}, SESSION) == b'ckc'
    assert (sent[0].url, sent[0].data) == ('https://license.example/fp', b'spc')
    assert sent[0].headers == {'Content-Type': 'application/octet-stream', 'Authorization': 't'}


def test_a_refusal_raises_with_what_the_server_said(upstream):
    upstream[0].append(_Answer(403, b'device mismatch'))
    with pytest.raises(RuntimeError, match='403.*device mismatch'):
        BaseScraper.fairplay_license(b'spc', {}, SESSION)


def test_a_license_url_only_the_player_can_complete_is_not_posted(upstream):
    with pytest.raises(ValueError):
        BaseScraper.fairplay_license(b'spc', {}, {'license_url': 'https://l/fp?keyId={SKD-PARAM:keyId}'})
    assert upstream[1] == []


# ── DirecTV: a kept identity cookie that is no longer good ────────────────────

BODY = b'{"spc":"U1BD","key":"kid"}'
LICENSE = b'{"licenseData":["Q0tD"]}'       # base64 of CKC
KEPT = {'directv_fairplay_identity': {'cookie': 'stale', 'expires_at': 4e9}}


@pytest.fixture
def directv(upstream, monkeypatch):
    activated = []
    monkeypatch.setattr(DirectvScraper, '_fairplay_activate',
                        classmethod(lambda cls, config, spc: activated.append(spc) or 'fresh'))
    answers, sent = upstream
    return answers, sent, activated


def _identities(sent):
    import json
    return [json.loads(req.data)['identityCookie'] for req in sent]


def test_a_refused_identity_is_activated_again_in_the_same_request(directv):
    answers, sent, activated = directv
    answers += [_Answer(403, b'DRM Device ID mismatch'), _Answer(200, LICENSE)]
    assert DirectvScraper.fairplay_license(BODY, KEPT, SESSION, 'chan') == b'CKC'
    assert _identities(sent) == ['stale', 'fresh'] and activated == ['U1BD']


def test_an_answer_that_is_no_license_is_tried_again_too(directv):
    answers, sent, _ = directv
    answers += [_Answer(200, b'{"error": 1}'), _Answer(200, LICENSE)]
    assert DirectvScraper.fairplay_license(BODY, KEPT, SESSION, 'chan') == b'CKC'
    assert len(sent) == 2


def test_a_refusal_of_a_new_identity_is_not_tried_again(directv):
    answers, sent, activated = directv
    answers += [_Answer(403), _Answer(200, LICENSE)]
    with pytest.raises(RuntimeError):
        DirectvScraper.fairplay_license(BODY, {}, SESSION, 'chan')
    assert len(sent) == 1 and activated == ['U1BD']


def test_a_second_refusal_is_the_answer(directv):
    answers, sent, _ = directv
    answers += [_Answer(403), _Answer(403), _Answer(200, LICENSE)]
    with pytest.raises(RuntimeError):
        DirectvScraper.fairplay_license(BODY, KEPT, SESSION, 'chan')
    assert len(sent) == 2


# ── the proxy route ───────────────────────────────────────────────────────────

@pytest.fixture
def proxy(monkeypatch):
    """post(license, session=...) -> the route's response; license is fairplay_license's result."""
    app = Flask(__name__)
    app.register_blueprint(play.play_bp)

    def post(license, session=SESSION, body=b'spc'):
        def exchange(cls, body, config, session, channel_id=None):
            if isinstance(license, Exception):
                raise license
            return license
        scraper_cls = type('Scraper', (), {'fairplay_license': classmethod(exchange)})
        channel = SimpleNamespace(source_channel_id='1', source=SimpleNamespace(config={}))
        monkeypatch.setattr(play, '_fairplay_channel', lambda source, channel_id: (scraper_cls, channel))
        monkeypatch.setattr(play, 'fairplay_session', lambda ch: (SimpleNamespace(cache={}), session))
        return app.test_client().post('/play/test/fairplay/license?channel_id=1', data=body)

    return post


def test_the_route_answers_the_ckc(proxy):
    r = proxy(b'ckc-1')
    assert (r.status_code, r.data, r.mimetype) == (200, b'ckc-1', 'application/octet-stream')


def test_a_failed_exchange_is_502(proxy):
    assert proxy(RuntimeError('license HTTP 403')).status_code == 502


def test_no_body_is_400_and_a_huge_one_413(proxy):
    assert proxy(b'ckc', body=b'').status_code == 400
    assert proxy(b'ckc', body=b'x' * 131073).status_code == 413


def test_no_session_is_reported_as_unavailable(proxy):
    assert proxy(b'ckc', session=None).status_code >= 500
