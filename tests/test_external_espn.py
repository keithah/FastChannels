"""ESPN playback and license fixtures for linear channels and live events."""
from unittest.mock import Mock

from app.scrapers import espn


def playback_response():
    response = Mock(status_code=200, ok=True)
    response.json.return_value = {'stream': {
        'sources': [{'slide': {'url': 'https://cdn.example/live.m3u8'}}],
        'playbackRights': {'playbackRightsContext': 'rights'},
    }}
    return response


def test_espn_linear_account():
    scraper = espn.ESPNScraper({'access_token': 'signed', 'refresh_token': 'refresh', 'access_expires_at': 1e11})
    scraper._current_airing = Mock(return_value={'source': {'playbackId': 'pid'}})
    scraper.session.post = Mock(return_value=playback_response())
    raw = espn.SCHEME + next(iter(espn.NETWORKS))
    assert scraper.playback_drm == ('widevine', 'fairplay')
    assert scraper.widevine_stream_type == 'hls'
    session = scraper.resolve_fairplay(raw)
    request = scraper.session.post.call_args
    assert request.args[0].endswith('/playback/cbcs-high')
    assert request.kwargs['json']['playback']['attributes']['encryption'] == ['cbcs']
    assert session['license_url'] == espn._FAIRPLAY_LICENSE_URL
    body, headers = scraper.prepare_fairplay_license_request(b'fixture', 'skd://abc', session)
    assert body == b'fixture'
    assert headers['Authorization'] == 'signed'
    assert headers['x-playback-rights-authorization'] == 'rights'
    assert scraper.resolve(raw) == session['manifest']
    request = scraper.session.post.call_args
    assert request.args[0].endswith('/playback/ctr-regular')
    assert request.kwargs['json']['playback']['attributes']['encryption'] == ['ctr']


def test_espn_event_tve():
    scraper = espn.ESPNScraper({'adobe_client_id': 'client', 'adobe_device_fingerprint': 'device',
                                'adobe_mvpd': 'provider', 'anon_access_token': 'anon', 'anon_expires_at': 1e11})
    scraper._adobe_access_token = Mock(return_value='adobe')
    airing = Mock()
    airing.json.return_value = {'data': {'airing': {
        'source': {'playbackId': 'pid'}, 'network': {'adobeResource': 'acc'}, 'authTypes': ['MVPD']}}}
    scraper.session.post = Mock(side_effect=[airing, playback_response()])
    raw = espn.EVENT_STREAM_PREFIX + '55555555-4444-3333-2222-111111111111'
    session = scraper.resolve_fairplay(raw)
    request = scraper.session.post.call_args
    assert request.args[0].endswith('/dtc-tve/cbcs-high')
    assert request.kwargs['json']['tveAuth']['accessToken'] == 'adobe'
    assert session['license_url'] == espn._FAIRPLAY_EVENT_LICENSE_URL
    assert session['license_headers']['Authorization'] == 'anon'
    assert scraper.resolve_fairplay(raw + '?end=1') is None


def test_rotated_token_keeps_manifest_and_license_together(monkeypatch):
    scraper = espn.ESPNScraper({'refresh_token': 'initial'})
    monkeypatch.setattr(espn, '_refresh_bam_token', Mock(return_value={
        'accessToken': 'signed', 'refreshToken': 'rotated'}))
    scraper._current_airing = Mock(return_value={'source': {'playbackId': 'pid'}})
    scraper.session.post = Mock(return_value=playback_response())
    raw = espn.SCHEME + next(iter(espn.NETWORKS))
    assert scraper.resolve_fairplay(raw)['license_headers']['Authorization'] == 'signed'
    assert scraper.resolve_fairplay(raw)['license_headers']['Authorization'] == 'signed'
    assert scraper.session.post.call_count == 1
    scraper.config.update(refresh_token='other', access_token='new')
    assert scraper.resolve_fairplay(raw)['license_headers']['Authorization'] == 'new'
    assert scraper.session.post.call_count == 2
