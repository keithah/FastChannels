"""Offline DirecTV HLS and FairPlay license exchange."""
import base64
import json
import time
from unittest.mock import Mock

import requests

from app.scrapers import directv


def test_directv_channel_activation_and_identity_refresh(monkeypatch):
    scraper = directv.DirectvScraper({'bearer_token': 'bearer', 'activation_token': 'activation'})
    assert scraper.playback_drm == ('widevine', 'fairplay')
    assert scraper.widevine_stream_type == 'hls'
    assert scraper.resolve_fairplay('other://1') is None
    playback = Mock(return_value={
        'fallback_url': 'https://cdn.example/live.m3u8', 'play_token': 'channel-token',
        'license_content_id': 'content', 'cached_at': time.time(),
    })
    monkeypatch.setattr(directv, '_fetch_channel_playback', playback)
    session = scraper.resolve_fairplay('directv://123/resource')
    assert playback.call_args.args[-1] == '123'
    assert session['manifest'] == playback.return_value['fallback_url']
    assert base64.b64decode(session['certificate'], validate=True).startswith(b'0\x82')

    activation = Mock()
    activation.json.return_value = {'identityCookie': 'cookie',
                                    'idCookieExpiration': (time.time() + 3600) * 1000}
    license_response = Mock(status_code=200, headers={}, content=b'{"licenseData":["Y2tj"]}')
    refused = Mock()
    refused.raise_for_status.side_effect = requests.HTTPError()
    post = Mock(side_effect=[activation, license_response, refused, activation, license_response])
    monkeypatch.setattr(requests, 'post', post)
    assert scraper.fairplay_license(b'\xfb\xff', 'skd://AbC', session) == b'ckc'
    activate, license_call = post.call_args_list
    assert activate.args[0] == directv._FAIRPLAY_ACTIVATE_URL
    assert activate.kwargs['allow_redirects'] is False
    assert json.loads(activate.kwargs['data']) == {
        'activationChallenge': '+/8=', 'bearerToken': 'bearer', 'activationToken': 'activation'}
    assert license_call.args[0] == directv._FAIRPLAY_LICENSE_URL
    assert license_call.kwargs['headers']['Authorization'] == 'Bearer bearer'
    assert json.loads(license_call.kwargs['data']) == {
        'contentID': 'content', 'contentType': '2', 'identityCookie': 'cookie',
        'authorizationToken': 'channel-token', 'licenseChallenge': '+/8=', 'keyReference': 'AbC'}
    assert scraper.fairplay_license(b'new', 'skd://AbC', session) == b'ckc'
    assert [call.args[0] for call in post.call_args_list[2:]] == [
        directv._FAIRPLAY_LICENSE_URL, directv._FAIRPLAY_ACTIVATE_URL, directv._FAIRPLAY_LICENSE_URL]
    assert json.loads(post.call_args_list[3].kwargs['data'])['activationChallenge'] == 'bmV3'
    assert scraper._fairplay_identity() == 'cookie'
    scraper.config['bearer_token'] = 'other'
    assert not scraper._fairplay_identity()


def test_playback_does_not_follow_account_change(monkeypatch):
    scraper = directv.DirectvScraper({'bearer_token': 'first'})

    def fetch(bearer, cookies, context, ccid):
        return dict(fallback_url=f'https://cdn.example/{bearer}.m3u8',
                    play_token=bearer, cached_at=time.time())

    playback = Mock(side_effect=fetch)
    monkeypatch.setattr(directv, '_fetch_channel_playback', playback)
    raw = 'directv://123/resource'
    assert scraper.resolve_fairplay(raw)['play_token'] == 'first'
    assert scraper.resolve(raw) == 'https://cdn.example/first.m3u8'
    assert playback.call_count == 1
    scraper.config['bearer_token'] = 'second'
    assert scraper.resolve_fairplay(raw)['play_token'] == 'second'
    assert playback.call_count == 2
