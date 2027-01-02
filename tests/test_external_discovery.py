"""Discovery keeps the existing catalog and the per-channel Bolt license URL."""
from unittest.mock import Mock

from app.scrapers import discovery_tve


def test_discovery_widevine_catalog(monkeypatch):
    scraper = discovery_tve.DiscoveryTVEScraper({'cookie_jar': {'cookies': [{'name': 'st', 'value': 'fixture'}]}})
    monkeypatch.setattr(discovery_tve, 'resolve_gracenote', lambda *args, **kwargs: None)
    names = ['TLC', 'Food Network', 'Discovery', 'ID', 'Science', 'Animal Planet', 'OWN', 'HGTV', 'Travel Channel']
    scraper._cms_channels = Mock(return_value=[
        {'name': name, 'edit_id': f'edit-{i}', 'id': f'bolt-{i}'} for i, name in enumerate(names)])
    scraper._bootstrap_state = Mock(return_value='')
    scraper.session.post = Mock()
    channels = scraper.fetch_channels()
    assert len(channels) == 9
    for i, channel in enumerate(channels):
        assert scraper.playback_drm_for(channel) == ('widevine',)
        assert scraper.widevine_stream_type == channel.stream_type == 'dash'
        response = Mock(status_code=200, ok=True)
        response.json.return_value = {
            'manifest': {'url': f'https://cdn.example/{i}.mpd'},
            'drm': {'schemes': {'widevine': {'licenseUrl': f'https://license.example/{i}'}}}}
        scraper.session.post.return_value = response
        assert scraper.resolve_widevine(channel) == f'https://cdn.example/{i}.mpd'
        body = scraper.session.post.call_args.kwargs['json']
        assert body['editId'] == f'edit-{i}'
        assert body['capabilities']['manifests']['formats'] == {'dash': {}}
    for i, channel in enumerate(channels):
        assert scraper.get_license_url(scraper.cache, channel.source_channel_id) == f'https://license.example/{i}'
