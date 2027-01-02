"""Offline Amazon live playback fixtures."""
import json
import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from app.scrapers import amazon_prime_free, amazon_sports


@pytest.mark.parametrize('sports', [False, True])
def test_amazon_live_session(monkeypatch, sports):
    account = {'cookie_header': 'account=one', 'prs_device_id': 'device'}
    monkeypatch.setattr(amazon_sports, 'amazon_account_config', lambda: account)
    scraper = (amazon_sports.AmazonSportsScraper() if sports else
               amazon_prime_free.AmazonPrimeFreeScraper(account))
    scraper.cache.update(channel_pe={'group': {'pe': 'envelope', 'fetched_at': time.time()}},
                         sports_events={'group': {'playback_id': 'event'}})
    assert scraper.playback_drm == ('widevine', 'fairplay')
    assert scraper.widevine_stream_type == 'dash'
    assert scraper.fairplay_content_id == 'key_uri'
    post = Mock()
    monkeypatch.setattr('requests.post', post)
    sets = {'other': {'urls': {'manifest': {'url': 'https://other.example'}}},
            'default': {'urls': {'manifest': {'url': 'https://cdn.example/live.m3u8'}}}}
    post.return_value.json.return_value = {
        'livePlaybackUrls': {'result': {'defaultUrlSetId': 'default', 'urlSets': sets}},
        'fairPlayApplicationCertificate': {'result': {'encodedApplicationCertificate': 'Y2VydA=='}},
        'sessionization': {'sessionHandoffToken': 'token'},
    }
    session = scraper.resolve_fairplay('primefree://group')
    assert session['certificate'] == 'Y2VydA=='
    assert session['manifest'] == 'https://cdn.example/live.m3u8'
    title = 'event' if sports else 'group'
    request = post.call_args.kwargs
    assert request['params']['titleId'] == title
    assert request['json']['globalParameters']['playbackEnvelope'] == 'envelope'
    assert 'fairPlayApplicationCertificateRequest' in request['json']
    device = request['json']['livePlaybackUrlsRequest']['device']
    assert device['supportedStreamingTechnologies'] == ['HLS']
    assert device['streamingTechnologies']['HLS']['drmType'] == 'FairPlay'
    url = urlsplit(session['license_url'])
    assert url.path == ('/playback/drm' if sports else '/playback/drm-linear') + '/GetFairPlayLicense'
    assert parse_qs(url.query)['titleId'] == [title]
    assert parse_qs(url.query)['deviceID'] == ['device']
    body, headers = scraper.prepare_fairplay_license_request(b'\xfb\xff', 'skd://id', session)
    assert json.loads(body) == {'licenseChallenge': '+/8=', 'playbackEnvelope': 'envelope',
                                'sessionHandoffToken': 'token', 'includeHdcpTestKey': True}
    assert headers['Content-Type'] == 'text/plain'
    assert headers['Cookie'] == request['headers']['Cookie'] == 'account=one'
    assert scraper.process_fairplay_license_response(b'{"fairPlayLicense":{"license":"Y2tj"}}', session) == b'ckc'
    assert scraper.resolve_fairplay('primefree://group') == session
    assert post.call_count == 1
    account['cookie_header'] = 'account=two'
    other = type(scraper)(account)
    other.cache.update(scraper.cache)
    other.resolve_fairplay('primefree://group')
    assert post.call_count == 2
    assert post.call_args.kwargs['headers']['Cookie'] == 'account=two'


def test_upcoming_sports_event_does_not_fetch_linear_envelope(monkeypatch):
    monkeypatch.setattr(amazon_sports, 'amazon_account_config', lambda: {})
    scraper = amazon_sports.AmazonSportsScraper()
    scraper._refresh_envelope = Mock(side_effect=AssertionError)
    assert scraper.resolve_fairplay('primefree://upcoming') is None
