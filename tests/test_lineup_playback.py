"""Offline fixtures for external tuner playback."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from app.scrapers.fubo import FuboScraper
from app.scrapers.pbs import PBSScraper
from app.scrapers.roku import RokuScraper
from app.scrapers.sling import SlingScraper
from app.scrapers.vix import ViXScraper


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
    channel = SimpleNamespace(stream_url='sling://channel')
    assert scraper.resolve_widevine(channel) is None
    scraper._get_json.return_value['playback_info']['dash_manifest_url'] = 'https://cdn.example/live.mpd'
    assert scraper.resolve_widevine(channel) == 'https://cdn.example/live.mpd'
    scraper.config['subscriber_id'] = 'other'
    scraper.session.get.return_value.text = 'URI="skd://other.example/fairplay/id"'
    assert scraper.resolve_fairplay('sling://channel') is None


def test_roku_protected_channel_only():
    scraper = RokuScraper()
    channel = SimpleNamespace(requires_drm_bridge=False, stream_url='roku://station')
    assert scraper.playback_drm_for(channel) == ()
    channel.requires_drm_bridge = True
    assert scraper.playback_drm_for(channel) == ('widevine', 'fairplay')
    scraper._cooldown_active = Mock(return_value=False)
    scraper._ensure_session = Mock(return_value=True)
    scraper._cached_play_id = Mock(return_value='play')
    scraper._persist_session = Mock()
    data = {'url': 'https://osm.sr.roku.com/live.m3u8'}
    scraper._api_post = Mock(return_value=Mock(status_code=200, json=lambda: data))
    assert scraper.resolve_fairplay(channel.stream_url) is None
    data['drm'] = {'fairplay': {'licenseServer': 'https://license.sr.roku.com/?session=fp'}}
    session = scraper.resolve_fairplay(channel.stream_url)
    body = scraper._api_post.call_args.kwargs['json_body']
    assert (body['playId'], body['mediaFormat'], body['drmType']) == ('play', 'm3u', 'fairplay')
    assert session['license_url'] == data['drm']['fairplay']['licenseServer']
    assert scraper.prepare_fairplay_license_request(b'spc', '', session)[0] == b'spc'
    data.update(url='https://osm.sr.roku.com/live.mpd', drm={'widevine': {'licenseServer': 'https://wv.sr.roku.com'}})
    assert scraper.resolve_widevine(channel) == data['url']
    body = scraper._api_post.call_args.kwargs['json_body']
    assert (body['mediaFormat'], body['drmType']) == ('mpeg-dash', 'widevine')


def test_vix_media_and_license():
    scraper = ViXScraper()
    scraper._video_token = Mock(return_value='token')
    content = {
        'media': [
            {'type': 'application/dash+xml', 'url': 'https://example/live.mpd', 'licenseUrl': 'https://example/wv'},
            {'type': 'application/x-mpegURL', 'url': 'https://example/live.m3u8', 'licenseUrl': 'https://example/fp'},
        ],
        'clientCertificates': {'fairplay': {'data': 'Y2Vy\ndA=='}},
    }
    scraper.session.post = Mock(return_value=Mock(json=lambda: {'content': content}))
    channel = SimpleNamespace(stream_url='vix://vid/chan')
    assert scraper.resolve_widevine(channel) == 'https://example/live.mpd'
    session = scraper.resolve_fairplay(channel.stream_url)
    assert session['certificate'] == 'Y2VydA=='
    assert session['license_url'] == 'https://example/fp'
    body, headers = scraper.prepare_fairplay_license_request(b'spc', 'skd://id', session)
    assert json.loads(body) == {'spc': 'c3Bj', 'assetid': 'id'}
    assert headers['Content-Type'] == 'application/json' and headers['Origin'] == 'https://vix.com'
    assert scraper.process_fairplay_license_response(b'{"ckc":"Y2tj"}', session) == b'ckc'


def test_pbs_uses_catalog_format_and_station_license(monkeypatch):
    scraper = PBSScraper()
    station = '00000000-0000-0000-0000-000000000001'
    channel = SimpleNamespace(stream_url=f'pbs://{station}/kids-main/feed', stream_type='hls')
    assert scraper.playback_drm_for(channel) == ()
    channel.stream_type = 'dash'
    assert scraper.playback_drm_for(channel) == ('widevine', 'fairplay')
    feed = {
        'profile': 'kids-main', 'associated_tvss_feed': 'feed',
        'non_drm_url': 'https://example/clear.m3u8',
        'drm_hls_url': 'https://example/live.m3u8', 'drm_dash_url': 'https://example/live.mpd',
    }
    scraper._station = Mock(return_value={'attributes': {'livestream_feeds': [feed]}})
    assert scraper.resolve(channel.stream_url) == feed['non_drm_url']
    assert scraper.resolve_widevine(channel) == feed['drm_dash_url']
    assert scraper.resolve_fairplay(channel.stream_url) is None
    feed['fairplay_license'] = 'https://proxy.drm.pbs.org/license/fairplay/est'
    session = scraper.resolve_fairplay(channel.stream_url)
    assert session['manifest'] == feed['drm_hls_url']
    post = Mock(return_value=Mock(status_code=200, headers={}, content=b'ckc'))
    monkeypatch.setattr(requests, 'post', post)
    assert scraper.fairplay_license(b'spc', 'skd://id', session) == b'ckc'
    assert post.call_args.args == (feed['fairplay_license'],)
    assert post.call_args.kwargs['data'] == b'spc'
    assert post.call_args.kwargs['headers']['Origin'] == 'https://player.pbs.org'
    post.return_value.content = b'{"message":"Request failed"}'
    with pytest.raises(ValueError):
        scraper.fairplay_license(b'spc', 'skd://id', session)
