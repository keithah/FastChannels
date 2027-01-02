"""Offline playback fixtures for TV-provider channels."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.scrapers import cnn_tve, nbc_tve, versant_tve


@pytest.mark.parametrize('provider', [nbc_tve.NbcTveScraper, cnn_tve.CNNTVEScraper, versant_tve.VersantTVEScraper])
def test_tve_modes(provider):
    assert provider.playback_drm_for(SimpleNamespace(source_channel_id='test')) == ('widevine', 'fairplay')
    assert provider.widevine_stream_type == 'dash'


def test_nbc_local_affiliate():
    scraper = nbc_tve.NbcTveScraper()
    scraper._mvpd_account = Mock(return_value=None)
    scraper._fetch_guide = Mock(return_value={'nbc': SimpleNamespace(station_id='123', free=True)})
    scraper._discover_page_config = Mock(return_value={'drm_proxy_secret': 'fixture'})
    scraper.session.get = Mock()
    scraper.session.get.return_value.json.return_value = {
        'playbackUrls': [{'url': 'https://cdn.example/Live/channel(wcmh)/master.m3u8'}]}
    session = scraper.resolve_fairplay(nbc_tve.SCHEME + 'nbc')
    assert scraper.session.get.call_args.kwargs['params']['browser'] == 'safari'
    assert session['license_url'].startswith(nbc_tve.DRM_PROXY_FAIRPLAY_URL + '?time=')
    assert session['license_url'].endswith('&keyId=wcmh')
    assert 'nbc_playback' not in scraper.cache
    assert scraper.prepare_fairplay_license_request(b'\xfb\xff', 'skd://AbC/path?x=y', session) == (
        b'spc=+/8=&assetId=AbC', {'Content-Type': 'text/plain'})
    assert scraper.process_fairplay_license_response(b'YWJj', session) == b'abc'


def test_cnn_ios_and_license():
    scraper = cnn_tve.CNNTVEScraper()
    cid = next(iter(cnn_tve.CHANNELS))
    auth = {'client_id': 'a', 'authn_token': 'fixture'}
    scraper._auth = Mock(return_value=(None, auth))
    scraper._media_token = Mock(return_value='media')
    scraper._bolt = Mock(return_value={'device_id': 'dev', 'token': 'bolt'})
    scraper._site_config = Mock(return_value={'app_id': 'id'})
    response = Mock(status_code=200, ok=True, headers={})
    response.json.return_value = {
        'manifest': {'url': 'https://cdn.example/master.m3u8'},
        'drm': {'schemes': {'fairplay': {'licenseUrl': 'https://license.example/',
                                         'certificateUrl': 'https://cert.example/'}}}}
    scraper.session.post = Mock(return_value=response)
    session = scraper.resolve_fairplay(cnn_tve.SCHEME + cid)
    request = scraper.session.post.call_args.kwargs
    assert request['json']['deviceInfo']['platform'] == 'IOS'
    assert request['json']['capabilities']['manifests']['formats'] == {'hls': {}}
    assert request['headers']['x-disco-client'].startswith('IOS:')
    assert session['certificate_url'] == 'https://cert.example/'
    body, headers = scraper.prepare_fairplay_license_request(b'abc', 'skd://Test?abc', session)
    assert body == b'{"assetId":"Test","spc":"YWJj"}'
    assert headers['Content-Type'] == 'application/json'
    assert headers['Origin'] == cnn_tve.SITE
    assert scraper.process_fairplay_license_response(b'{"ckc":"YWJj"}', session) == b'abc'
    assert scraper.resolve_fairplay(cnn_tve.SCHEME + cid) is session
    auth['client_id'] = 'b'
    assert scraper.resolve_fairplay(cnn_tve.SCHEME + cid) is not session


def test_versant_membership_and_provider(monkeypatch):
    scraper = versant_tve.VersantTVEScraper()
    channel = SimpleNamespace(source_channel_id=versant_tve.msnow.CHANNEL_ID, source=SimpleNamespace(
        config={'sign_in_method': 'subscription', 'msnow_email': 'a', 'msnow_password': 'b'}))
    account = SimpleNamespace(config={}, is_usable=lambda: True)
    monkeypatch.setattr(versant_tve, 'tve_account_for', lambda name: account)
    assert scraper.playback_drm_for(channel) == ('widevine',)
    account.config['versant_mvpd_auth'] = {'client_id': 'client'}
    assert scraper.playback_drm_for(channel) == ('widevine', 'fairplay')
    scraper._lookup = Mock(return_value=({}, {}, ('msnow', ('msnow', 'MS NOW', 'msnbc'))))
    scraper._viewlift_session = Mock(return_value={'token': 'fixture'})
    asset = {'url': 'https://cdn.example/master.m3u8', 'licenseToken': 'token'}
    scraper._entitlement = Mock(return_value=(200, {
        'linearchannel': {'streamingInfo': {'videoAssets': {'fairPlayCmaf': asset}}}}))
    session = scraper.resolve_fairplay(versant_tve.SCHEME + channel.source_channel_id)
    assert session['license_url'] == versant_tve.FAIRPLAY_LICENSE_URL
    body, headers = scraper.prepare_fairplay_license_request(b'abc', 'skd://host', session)
    assert body == b'abc'
    assert headers['X-AxDRM-Message'] == 'token'
    asset['licenseUrl'] = 'https://other.example/license'
    with pytest.raises(ValueError):
        scraper.resolve_fairplay(versant_tve.SCHEME + 'other')
