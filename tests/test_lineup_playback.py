"""Offline fixtures for external tuner playback."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from app.scrapers.fubo import FuboScraper
from app.scrapers.sling import SlingScraper


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(requests.Session, 'send', Mock(side_effect=AssertionError('network')))


def test_fubo_channel_and_protocol():
    scraper = FuboScraper({'username': 'first'})
    channel = SimpleNamespace(requires_drm_bridge=False, stream_url='fubo://42')
    assert scraper.playback_drm_for(channel) == ()
    channel.requires_drm_bridge = True
    assert scraper.playback_drm_for(channel) == ('widevine', 'fairplay')
    scraper._ensure_auth = Mock()
    asset = {'stream': {'url': 'https://cdn.fubo.tv/master.m3u8'}, 'drm': {'token': 'jwt'}}
    scraper._cffi_request = Mock(return_value=Mock(ok=True, json=lambda: asset))
    scraper.hls_skd_uri = Mock(return_value='skd://fubotv.live.ott.irdeto.com/license?kid=1')
    session = scraper.resolve_fairplay(channel.stream_url)
    headers = scraper._cffi_request.call_args.kwargs['headers']
    assert headers['x-drm-scheme'] == 'fairplay'
    assert headers['x-supported-streaming-protocols'] == 'hls'
    assert session['license_url'] == 'https://irdeto.fubo.tv/license?kid=1&ls_session=jwt'
    body, headers = scraper.prepare_fairplay_license_request(b'spc', '', session)
    assert body == b'spc' and headers['Authorization'] == 'Bearer jwt'
    scraper.config['username'] = 'second'
    scraper.hls_skd_uri.return_value = 'skd://irdeto.fubo.tv@other.example/license'
    assert scraper.resolve_fairplay(channel.stream_url) is None
    asset['stream'] = {'url': 'https://cdn.fubo.tv/live.mpd', 'packagingProtocol': 'dash'}
    asset['drm']['licenseUrl'] = 'https://irdeto.fubo.tv/wv'
    assert scraper.resolve_widevine(channel) == asset['stream']['url']
    assert scraper._cffi_request.call_args.kwargs['headers']['x-drm-scheme'] == 'widevine'


def test_sling_template_and_subscriber():
    scraper = SlingScraper({'subscriber_id': 'sub'})
    template = 'http://cdn.example/master_$version$_$target_duration$_$encryption_type$_$audio_type$.m3u8'
    scraper._get_json = Mock(return_value={'playback_info': {'m3u8_url_template': template}})
    key = 'p-drmfp.movetv.com/fairplay/id'
    scraper.session.get = Mock(return_value=Mock(ok=True, text=f'URI="skd://{key}"'))
    session = scraper.resolve_fairplay('sling://channel')
    assert session['manifest'] == 'https://cdn.example/master_7_5_fairplay.m3u8'
    assert session['license_url'] == 'https://' + key
    body, headers = scraper.prepare_fairplay_license_request(b'spc', '', session)
    assert body == b'spc'
    assert (headers['Env'], headers['User-Id'], headers['Channel-Id']) == ('production', 'sub', 'channel')
    assert scraper.resolve_fairplay('sling://channel') == session
    scraper.session.get.assert_called_once()
    scraper.config['subscriber_id'] = 'other'
    scraper.session.get.return_value.text = 'URI="skd://other.example/fairplay/id"'
    assert scraper.resolve_fairplay('sling://channel') is None
