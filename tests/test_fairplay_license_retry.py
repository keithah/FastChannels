"""The FairPlay license proxy tries once more when a refusal makes the source
drop something it kept (app/routes/play.py)."""
from types import SimpleNamespace

import pytest
from flask import Flask

from app.routes import play


class _Answer:
    def __init__(self, status, content=b''):
        self.status_code, self.content = status, content


def _source(drops):
    """A scraper class that keeps an identity and drops it as `drops` says."""
    class Scraper:
        fairplay_enabled = True
        cache = {}

        def __init__(self, config=None):
            pass

        def resolve_fairplay(self, raw_url):
            return {'license_url': 'https://license.example/fp'}

        @classmethod
        def prepare_fairplay_license_request(cls, body, config, session, channel_id=None):
            return (config.get('identity') or 'fresh').encode() + b':' + body, {}

        @classmethod
        def process_fairplay_license_response(cls, response_bytes, session=None):
            if not response_bytes.startswith(b'ckc'):
                raise RuntimeError('not a license')
            return response_bytes

        @classmethod
        def fairplay_license_rejected(cls, status, config, channel_id=None):
            return {'identity': None} if drops and config.get('identity') else None

    return Scraper


@pytest.fixture
def proxy(monkeypatch):
    """post(scraper_cls, answers) -> (response, bodies sent upstream, updates kept)."""
    app = Flask(__name__)
    app.register_blueprint(play.play_bp)

    def post(scraper_cls, answers):
        sent, kept, answers = [], [], list(answers)
        channel = SimpleNamespace(stream_url='x://1', source_id=7,
                                  source=SimpleNamespace(config={'identity': 'stale'}))
        monkeypatch.setattr(play.registry, 'get', lambda name: scraper_cls)
        monkeypatch.setattr(play, '_fairplay_channel', lambda source, raw_id: channel)
        monkeypatch.setattr(play, '_persist_fairplay_updates', lambda *a, **k: None)
        monkeypatch.setattr(play, 'persist_source_cache_updates',
                            lambda source_id, updates, wait=True: kept.append(updates))

        def upstream(url, data=None, headers=None, timeout=None):
            sent.append(data)
            return answers.pop(0)
        monkeypatch.setattr(play._requests, 'post', upstream)
        return app.test_client().post('/play/test/fairplay/license?channel_id=1', data=b'spc'), sent, kept

    return post


def test_a_refusal_that_drops_the_identity_is_tried_again_without_it(proxy):
    r, sent, kept = proxy(_source(drops=True), [_Answer(403, b'device mismatch'), _Answer(200, b'ckc-1')])
    assert (r.status_code, r.data) == (200, b'ckc-1')
    assert sent == [b'stale:spc', b'fresh:spc']
    assert kept == [{'identity': None}]


def test_an_answer_that_is_no_license_is_tried_again_too(proxy):
    r, sent, _ = proxy(_source(drops=True), [_Answer(200, b'{"error": 1}'), _Answer(200, b'ckc-2')])
    assert (r.status_code, r.data) == (200, b'ckc-2')
    assert len(sent) == 2


def test_a_refusal_that_drops_nothing_is_not_tried_again(proxy):
    r, sent, kept = proxy(_source(drops=False), [_Answer(403), _Answer(200, b'ckc')])
    assert r.status_code == 502
    assert len(sent) == 1 and kept == []


def test_a_second_refusal_is_the_answer(proxy):
    r, sent, _ = proxy(_source(drops=True), [_Answer(403), _Answer(403), _Answer(200, b'ckc')])
    assert r.status_code == 502
    assert len(sent) == 2
