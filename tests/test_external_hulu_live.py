from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.scrapers import hulu_live


def test_hulu_fairplay_reuses_playlist_across_token_rotation():
    scraper = hulu_live.HuluLiveScraper({'device_identifier': 'device', 'home_location': '40,-75'})
    assert scraper.playback_drm_for(SimpleNamespace(source_channel_id='news')) == ('widevine', 'fairplay')
    assert scraper.widevine_stream_type == 'dash'
    scraper._link_cache = {'device_token': 'old'}
    scraper._current_eab = Mock(return_value='current')

    def playlist(*args, **kwargs):
        scraper._link_cache = {'device_token': 'new'}
        response = Mock(status_code=200)
        response.json.return_value = {'stream_url': 'https://cdn.example/live.m3u8',
                                      'fp_server': 'https://example/license', 'fp_cert': 'https://example/cert'}
        return response

    scraper._request = Mock(side_effect=playlist)
    url = 'hulu://channel/news'
    session = scraper.resolve_fairplay(url)
    assert session['license_url'] == 'https://example/license'
    assert session['certificate_url'] == 'https://example/cert'
    assert scraper.resolve_fairplay(url) == session
    scraper._request.assert_called_once()
    request = scraper._request.call_args.kwargs['json']
    assert request['channel_id'] == 'news'
    assert request['content_eab_id'] == 'current'
    assert request['playback']['manifest']['type'] == 'HLS'
    assert request['playback']['drm']['values'] == [{'type': 'FAIRPLAY'}]
    assert request['playback']['segments']['values'][0]['encryption']['mode'] == 'CBCS'
    assert scraper.prepare_fairplay_license_request(b'\xfb\xff', 'skd://id', session) == (
        b'+/8=', {'Content-Type': 'application/octet-stream'})
    assert scraper.process_fairplay_license_response(b'AQI=', session) == b'\x01\x02'
    assert 'dash_cache' not in scraper.cache
    scraper._link_cache = {'device_token': 'relinked'}
    scraper.resolve_fairplay(url)
    assert scraper._request.call_count == 2


@pytest.mark.parametrize('hd,level', [(False, 'L3'), (True, 'L1')])
def test_hulu_widevine_unchanged(hd, level):
    scraper = hulu_live.HuluLiveScraper({'device_identifier': 'device', 'home_location': '40,-75'})
    scraper._current_eab = Mock(return_value='current')
    scraper._request = Mock()
    response = scraper._request.return_value
    response.status_code = 200
    response.json.return_value = {'stream_url': 'https://cdn.example/live.mpd', 'wv_server': 'https://example/wv'}
    assert scraper.resolve('hulu://channel/news', hd=hd) == 'https://cdn.example/live.mpd'
    playback = scraper._request.call_args.kwargs['json']['playback']
    assert playback['manifest']['type'] == 'DASH'
    assert playback['drm']['values'][0]['security_level'] == level
    assert scraper.cache['dash_cache']['news']['license_url'] == 'https://example/wv'
