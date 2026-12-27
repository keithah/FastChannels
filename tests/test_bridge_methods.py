"""A source's bridge method choice: which routes may play it (app/drm_bridge.py)
and which one the preview hands out (app/routes/api_playback.py)."""
from types import SimpleNamespace

import pytest

from app import drm_bridge, fc_player_bridge
from app.routes import api_playback, play

from conftest import make_channel


def _source(method=''):
    return SimpleNamespace(name='roku', bridge_method=method)


def test_auto_belongs_to_every_method_and_a_choice_to_one():
    for method in drm_bridge.BRIDGE_METHOD_KEYS:
        assert drm_bridge.source_uses_bridge(_source(''), method)
        assert drm_bridge.source_uses_bridge(_source(method), method)
    assert not drm_bridge.source_uses_bridge(_source('charon'), 'prismcast')
    assert drm_bridge.source_uses_bridge(_source('charon'), None)
    assert drm_bridge.source_bridge_method(_source('  Charon ')) == 'charon'
    assert drm_bridge.source_bridge_method(_source('nonsense')) == ''


def test_a_route_of_another_method_answers_409():
    assert drm_bridge.wrong_bridge(_source(''), 'charon') is None
    assert drm_bridge.wrong_bridge(_source('charon'), 'charon') is None
    assert drm_bridge.wrong_bridge(_source('ah4c'), *drm_bridge.PLAYER_METHODS) is None
    assert drm_bridge.wrong_bridge(_source('charon'), *drm_bridge.PLAYER_METHODS).status_code == 409


@pytest.mark.parametrize('method, fallover, allowed', [
    ('', False, True), ('capture', False, True),
    ('ah4c', True, True), ('ah4c', False, False),       # ah4c's fallover lands on Capture
    ('charon', True, False), ('hdmi', True, False),
])
def test_capture_plays_its_own_sources_and_ah4c_fallover(monkeypatch, method, fallover, allowed):
    from app.routes import capture
    monkeypatch.setattr(capture.AppSettings, 'get',
                        staticmethod(lambda: SimpleNamespace(ah4c_capture_fallover=fallover)))
    monkeypatch.setattr(play, '_channel_needs_bridge', lambda ch: True)
    blocked = capture._wrong_bridge(SimpleNamespace(source=_source(method)))
    assert (blocked is None) is allowed


def test_capture_plays_a_clear_channel_whatever_its_source_is_assigned_to(monkeypatch):
    from app.routes import capture
    monkeypatch.setattr(play, '_channel_needs_bridge', lambda ch: False)
    assert capture._wrong_bridge(SimpleNamespace(source=_source('charon'))) is None


# ── preview play URL ──────────────────────────────────────────────────────────

@pytest.fixture
def bridges(monkeypatch):
    """Every bridge switched on, unless a test turns one off."""
    on = {'hdmi': True, 'ah4c': True, 'prismcast': True, 'charon': True, 'capture': True}
    monkeypatch.setattr(fc_player_bridge, 'hdmi_bridge_active', lambda s=None: on['hdmi'])
    monkeypatch.setattr(fc_player_bridge, 'ah4c_bridge_active', lambda s=None: on['ah4c'])
    monkeypatch.setattr(play, '_capture_can_take', lambda ch, name: on['capture'])
    from app.generators import m3u
    monkeypatch.setattr(m3u, '_prismcast_capturable', lambda ch: True)
    settings = SimpleNamespace(prismcast_capture_configured=lambda: on['prismcast'],
                               charon_capture_configured=lambda: on['charon'])
    return on, settings


@pytest.mark.parametrize('method, expected', [
    ('', '/play/fc-player/roku/a%2Fb.m3u8'),
    ('hdmi', '/play/fc-player/roku/a%2Fb.m3u8'),
    ('ah4c', '/play/auto/roku/a%2Fb.m3u8'),
    ('prismcast', '/play/prismcast/5.ts'),
    ('capture', '/play/capture/5.m3u8'),
    ('charon', '/play/charon/5.ts'),
    ('adbtuner', None),
    ('external', None),
])
def test_preview_follows_the_sources_choice(bridges, method, expected):
    _on, settings = bridges
    ch = make_channel('roku', 'a/b', bridge_method=method, id=5)
    assert api_playback._bridge_play_url(ch, settings) == expected


def test_auto_falls_back_to_prismcast_without_the_hdmi_player(bridges):
    on, settings = bridges
    on['hdmi'] = False
    assert api_playback._bridge_play_url(make_channel(id=5), settings) == '/play/prismcast/5.ts'
    on['prismcast'] = False
    assert api_playback._bridge_play_url(make_channel(id=5), settings) is None


@pytest.mark.parametrize('method', ['hdmi', 'ah4c', 'prismcast', 'capture', 'charon'])
def test_a_chosen_method_that_is_off_gives_no_route_of_another(bridges, method):
    on, settings = bridges
    on[method] = False
    assert api_playback._bridge_play_url(make_channel(bridge_method=method, id=5), settings) is None


def test_player_methods_need_a_trusted_source(bridges):
    _on, settings = bridges
    assert 'nosuchsource' not in drm_bridge.DRM_BRIDGE_TRUSTED_SOURCES
    for method in ('hdmi', 'ah4c'):
        ch = make_channel('nosuchsource', 'x', bridge_method=method, id=5)
        assert api_playback._bridge_play_url(ch, settings) is None
    # Auto: the HDMI player refuses it, PrismCast takes it.
    assert api_playback._bridge_play_url(make_channel('nosuchsource', 'x', id=5), settings) == '/play/prismcast/5.ts'
