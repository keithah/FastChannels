from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.scrapers import tennis_site
from app.scrapers.tennis_tve import TennisTVEScraper, TVEAuthError

TENNIS = 'tennis-tve://893/1641153'


@pytest.mark.parametrize('mode', ['subscription', 'provider', 'free'])
def test_tennis_site_fairplay(monkeypatch, mode):
    scraper = TennisTVEScraper({'sign_in_method': mode, 'email': 'test', 'password': 'test'})
    cookies = {'session': 'test'}
    scraper._cache = {
        tennis_site.PROVIDER_SESSION_KEY: {'key': 'provider:device', 'cookies': cookies},
        tennis_site.SESSION_KEY: {'key': tennis_site.login_key('test', 'test'), 'cookies': cookies, 'plan': 'active'},
    }
    monkeypatch.setattr(scraper, '_auth', lambda: {'mso_id': 'provider', 'site_device': 'device'})
    system = dict(system='fairplay', certificateUrl='https://cert', licenseUrl='https://license?pX=1')
    stream = dict(hls='https://manifest', drm=dict(token='test+token', systems=[system]))
    playback = Mock(return_value=({'status': 'READY', 'stream': stream}, {}))
    monkeypatch.setattr(tennis_site, 'request_playback', playback)
    url = 'tennis-tve://930/1755560?free=1' if mode == 'free' else TENNIS
    session = scraper.resolve_fairplay(url)
    assert session['license_url'] == 'https://license?pX=1&CustomData=test%2Btoken'
    assert session['certificate_url'] == 'https://cert'
    assert session['manifest'] == 'https://manifest'
    assert scraper.resolve_fairplay(url) == session
    if mode == 'free':
        playback.assert_called_once_with({}, tennis_site.CONTENT_IDS['930'])
    else:
        playback.assert_called_once_with(cookies)
    with patch('requests.post') as post:
        post.return_value = Mock(status_code=200, headers={}, content=b'raw')
        assert scraper.fairplay_license(b'spc', 'skd://key', session) == b'raw'
        post.assert_called_once_with('https://license?pX=1&CustomData=test%2Btoken', data=b'spc', timeout=20,
                                     allow_redirects=False, headers={'Content-Type': 'application/octet-stream'})


@pytest.mark.parametrize('method', ['resolve_fairplay', 'resolve'])
def test_legacy_tennis_prompts_for_site_link(monkeypatch, method):
    scraper = TennisTVEScraper()
    scraper._cache = {}
    monkeypatch.setattr(scraper, '_auth', lambda: {'mso_id': 'provider', 'device_identifier': 'old'})
    monkeypatch.setattr(scraper, '_sign_in_needed', TVEAuthError)
    monkeypatch.setattr(scraper, '_media_token', lambda: 'media')
    monkeypatch.setattr(scraper, '_access_code', lambda *args: 'code')
    refused = SimpleNamespace(status_code=400, ok=False, json=lambda: {'reason': 'Stream not available'})
    monkeypatch.setattr(scraper.session, 'post', Mock(return_value=refused))
    with pytest.raises(TVEAuthError, match='TV Everywhere'):
        getattr(scraper, method)(TENNIS)
    assert scraper.session.post.call_count == (method == 'resolve')


@pytest.mark.parametrize('url', [TENNIS, 'tennis-tve://930/1?free=1', 'tennis-tve://931/2?free=1'])
def test_site_channels(url):
    assert TennisTVEScraper.playback_drm_for(SimpleNamespace(stream_url=url)) == ('widevine', 'fairplay')
    assert TennisTVEScraper.widevine_stream_type == 'dash'


def test_unmapped_free_channel():
    channel = SimpleNamespace(stream_url='tennis-tve://932/3?free=1')
    assert TennisTVEScraper.playback_drm_for(channel) == ('widevine',)
    assert TennisTVEScraper().resolve_fairplay(channel.stream_url) is None


def test_bad_channel_url_does_not_break_catalog():
    assert TennisTVEScraper.playback_drm_for(SimpleNamespace(stream_url='invalid')) == ()


def test_relink_does_not_reuse_previous_license(monkeypatch):
    scraper = TennisTVEScraper()
    scraper._cache = {}
    monkeypatch.setattr(scraper, '_auth', lambda: {'mso_id': 'provider', 'site_device': 'first'})
    mint = Mock(return_value={'manifest': 'https://manifest', 'license_url': 'https://license'})
    monkeypatch.setattr(scraper, '_provider_stream', mint)
    scraper.resolve_fairplay(TENNIS)
    monkeypatch.setattr(scraper, '_auth', lambda: {'mso_id': 'provider', 'site_device': 'second'})
    scraper.resolve_fairplay(TENNIS)
    assert mint.call_count == 2
