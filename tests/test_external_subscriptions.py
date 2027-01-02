"""Offline fixtures for subscription playback."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.scrapers import hbomax, paramount, peacock


@pytest.mark.parametrize('provider,cid,modes', [
    (peacock.PeacockScraper, 'service', ('widevine', 'fairplay')),
    (hbomax.HBOMaxScraper, 'edit', ('widevine', 'fairplay')),
    (paramount.ParamountScraper, 'channel:news', ('widevine', 'fairplay')),
    (paramount.ParamountScraper, 'local:cbs', ()),
    (paramount.ParamountScraper, 'event:game', ()),
])
def test_channel_modes(provider, cid, modes):
    assert provider.playback_drm_for(SimpleNamespace(source_channel_id=cid)) == modes
    assert provider.widevine_stream_type == 'dash'


def test_peacock_playout_and_signature(monkeypatch):
    scraper = peacock.PeacockScraper({'user_token': 'fixture'})
    scraper.session.post = Mock()
    scraper.session.post.return_value.json.return_value = {
        'asset': {'endpoints': [{'url': 'https://cdn.example/$dvrWindowDuration$/live.m3u8'}],
                  'streamVariants': [{'dvrWindowDuration': {'PT2H': {'value': '7200'}}}]},
        'protection': {'type': 'FPS', 'licenceToken': 'token'}}
    session = scraper.resolve_fairplay('peacock://service')
    device = json.loads(scraper.session.post.call_args.kwargs['data'])['device']
    assert device['capabilities'][0]['protection'] == 'FPS'
    assert device['capabilities'][0]['transport'] == 'HLS'
    assert scraper._playout_device()['capabilities'][0]['transport'] == 'DASH'
    assert session['manifest'] == 'https://cdn.example/7200/live.m3u8'
    assert session['license_url'] == peacock.OVP + '/drm/fairplay/acquirelicense?bt=token'
    signature = Mock(return_value='signed')
    monkeypatch.setattr(peacock, 'sky_signature', signature)
    body, headers = scraper.prepare_fairplay_license_request(b'\xfb\xff', 'skd://Id%2Fx/a', session)
    assert body == b'spc=-_8=&assetId=Id%2Fx'
    assert headers['X-SkyOTT-UserToken'] == 'fixture'
    assert headers['x-sky-signature'] == 'signed'
    signature.assert_called_once_with('POST', '/drm/fairplay/acquirelicense', 'bt=token', headers, body)
    assert scraper.process_fairplay_license_response(b'{"ckc":"AQI="}', session) == b'\x01\x02'


def test_peacock_rejects_foreign_license_host():
    scraper = peacock.PeacockScraper({'user_token': 'fixture'})
    scraper._playout = Mock(return_value=('https://cdn.example/master.m3u8', {
        'type': 'FPS', 'licenceAcquisitionUrl': 'https://play.ovp.peacocktv.com.example/license'}))
    with pytest.raises(ValueError, match='host'):
        scraper.resolve_fairplay('peacock://service')


def test_paramount_channel(monkeypatch):
    scraper = paramount.ParamountScraper({'cookies': {'CBS_COM': 'cookie'}})
    scraper._refresh_status = Mock()
    get = Mock()
    monkeypatch.setattr(paramount.requests, 'get', get)
    get.return_value.json.return_value = {'ls_session': 'abc', 'streamingUrl': 'https://cdn.example/live.m3u8'}
    key = 'skd://cbsi.live.ott.irdeto.com/fp?ContentId=News123'
    scraper.hls_skd_uri = Mock(return_value=key)
    url = 'paramount://channel/News123?slug=news'
    session = scraper.resolve_fairplay(url)
    assert '/iphone/' in get.call_args.args[0]
    assert get.call_args.kwargs['params']['contentId'] == 'News123'
    assert session['license_url'] == key.replace('skd:', 'https:')
    assert scraper.fairplay_content_id == 'query:ContentId'
    body, headers = scraper.prepare_fairplay_license_request(b'\xfb\xff', key, session)
    assert body == b'spc=%2B%2F8%3D&News123'
    assert headers['Authorization'] == 'Bearer abc'
    assert headers['Content-Type'] == 'application/x-www-form-urlencoded'
    scraper.config['cookies']['CBS_COM'] = 'other'
    scraper.hls_skd_uri.return_value = 'skd://elsewhere.example/license'
    with pytest.raises(ValueError, match='host'):
        scraper.resolve_fairplay(url)


@pytest.mark.parametrize('url', ['hbomax://channel/channel1/edit1', 'hbomax://edit/edit1'])
def test_hbo_playback(url):
    scraper = hbomax.HBOMaxScraper({'cookie_jar': {'cookies': [{'name': 'sid', 'value': 'token'}]}})
    scraper._bootstrap_state = Mock(return_value='state')
    scraper.session.post = Mock()
    reply = scraper.session.post.return_value
    reply.status_code = 200
    reply.json.return_value = {'manifest': {'url': 'https://cdn.example/master.m3u8'},
                               'drm': {'schemes': {'fairplay': {'licenseUrl': 'https://example/license',
                                                                'certificateUrl': 'https://example/cert'}}}}
    session = scraper.resolve_fairplay(url)
    req = scraper.session.post.call_args.kwargs
    assert req['json']['editId'] == 'edit1'
    assert req['json']['deviceInfo']['platform'] == 'IOS'
    assert req['json']['capabilities']['manifests']['formats'] == {'hls': {}}
    assert req['headers']['x-wbd-session-state'] == 'state'
    assert session['certificate_url'] == 'https://example/cert'
    body, headers = scraper.prepare_fairplay_license_request(b'\xfb\xff', 'skd://AbC/path', session)
    assert body == b'{"assetId":"AbC","spc":"+/8="}'
    assert headers['Content-Type'] == 'application/json'
    assert headers['Origin'] == hbomax.SITE
    assert scraper.process_fairplay_license_response(b'{"ckc":"AQI="}', session) == b'\x01\x02'
