"""Reading an external tuner's playlist (app/routes/output.py) and choosing which
of its streams a channel gets (app/generators/m3u.py). A wrong match plays the
wrong channel without any error."""
import uuid

from app.generators import m3u
from app.routes.output import _parse_external_playlist

from conftest import make_channel

BASE = 'http://tuner:8000/lists/all.m3u'


def _parse(*lines):
    return _parse_external_playlist('\n'.join(('#EXTM3U',) + lines), BASE)


# ── parsing ───────────────────────────────────────────────────────────────────

def test_entry_is_indexed_by_every_id_it_carries():
    maps = _parse('#EXTINF:-1 channel-id="c1" tvg-id="roku.abc" tvg-chno="7" tvg-name="News",News HD',
                  'http://tuner:8000/s/1')
    url = 'http://tuner:8000/s/1'
    assert maps['by_tvg_id'] == {'roku.abc': url}
    assert maps['by_channel_id'] == {'c1': url, 'roku.abc': url}
    assert maps['by_num_name'] == {('7', 'News'): url}
    assert maps['raw_channel_id'] == {'c1': [url]}


def test_relative_stream_is_resolved_against_the_playlist_address():
    assert _parse('#EXTINF:-1 tvg-id="a",A', 'stream/1.ts')['by_tvg_id'] == {
        'a': 'http://tuner:8000/lists/stream/1.ts'}
    assert _parse('#EXTINF:-1 tvg-id="a",A', '/s/1')['by_tvg_id'] == {'a': 'http://tuner:8000/s/1'}


def test_comma_inside_a_quoted_attribute_does_not_end_the_attributes():
    maps = _parse('#EXTINF:-1 group-title="News, Weather" tvg-id="a" tvg-chno="3",Name, with comma',
                  'http://x/1')
    assert maps['by_tvg_id'] == {'a': 'http://x/1'}
    assert maps['by_num_name'] == {('3', 'Name, with comma'): 'http://x/1'}


def test_number_falls_back_to_channel_number_and_name_to_the_title():
    maps = _parse('#EXTINF:-1 channel-number="12",Title', 'http://x/1')
    assert maps['by_num_name'] == {('12', 'Title'): 'http://x/1'}


def test_bom_blank_lines_and_other_tags_are_skipped():
    maps = _parse_external_playlist(
        '\ufeff#EXTM3U\n\n#EXTINF:-1 tvg-id="a",A\n#EXTVLCOPT:x=1\n\n  http://x/1  \n', BASE)
    assert maps['by_tvg_id'] == {'a': 'http://x/1'}


def test_stream_line_without_an_entry_is_ignored():
    maps = _parse('http://x/orphan', '#EXTINF:-1 tvg-id="a",A', 'http://x/1', 'http://x/second')
    assert maps['by_tvg_id'] == {'a': 'http://x/1'}


def test_source_qualified_guide_id_keeps_its_bare_id_from_other_providers():
    for tvg_id in ('roku.abc', 'roku:abc'):
        maps = _parse(f'#EXTINF:-1 channel-id="abc" tvg-id="{tvg_id}",A', 'http://x/1')
        assert maps['raw_channel_id'] == {}
        assert maps['by_channel_id']['abc'] == 'http://x/1'


def test_same_bare_id_twice_keeps_both_streams():
    maps = _parse('#EXTINF:-1 channel-id="abc",A', 'http://x/1',
                  '#EXTINF:-1 channel-id="abc",B', 'http://x/2')
    assert maps['raw_channel_id'] == {'abc': ['http://x/1', 'http://x/2']}


def test_empty_playlist():
    assert _parse_external_playlist('', BASE) == {
        'by_num_name': {}, 'by_tvg_id': {}, 'by_channel_id': {}, 'raw_channel_id': {}}
    assert _parse_external_playlist(None, BASE)['by_tvg_id'] == {}


# ── matching ──────────────────────────────────────────────────────────────────

def test_apituner_id_matches_apituner_0_1_36():
    # APITuner hashes json.dumps((source, id)) with the default spacing; any
    # other spelling of the same pair gives a different ID.
    ch = make_channel('roku', 'abc"1')
    expected = uuid.uuid5(uuid.NAMESPACE_URL, 'apituner:fastchannels:["roku", "abc\\"1"]').hex
    assert m3u._apituner_channel_id(ch) == expected
    assert m3u._apituner_channel_id(make_channel('roku', 'abc')) != expected


def _entries(**maps):
    return {'by_num_name': {}, 'by_tvg_id': {}, 'by_channel_id': {}, 'raw_channel_id': {}, **maps}


def test_no_playlist_means_no_match():
    ch = make_channel()
    assert m3u._external_playlist_url(ch, None, {}) == ''
    assert m3u._external_playlist_url(ch, _entries(), {}) == ''


def test_matches_are_tried_in_order():
    ch = make_channel('roku', 'abc', number=7, name='News')
    steps = [
        ('by_tvg_id', 'roku.abc'),
        ('by_channel_id', 'roku:abc'),
        ('by_channel_id', 'roku.abc'),
        ('by_channel_id', m3u._apituner_channel_id(ch)),
        ('raw', 'abc'),
        ('by_num_name', ('7', 'News')),
    ]
    for first in range(len(steps)):
        entries, raw = _entries(), {}
        for rank, (where, key) in enumerate(steps[first:], start=first):
            (raw if where == 'raw' else entries[where])[key] = f'http://x/{rank}'
        assert m3u._external_playlist_url(ch, entries, raw) == f'http://x/{first}'


def test_bare_id_is_used_only_when_it_is_unique():
    ch = make_channel('roku', 'abc')
    entries = _entries(raw_channel_id={'abc': ['http://x/1']})
    # _unique_raw_streams decides; an ID it left out must not match.
    assert m3u._external_playlist_url(ch, entries, {}) == ''
    assert m3u._external_playlist_url(ch, entries, {'abc': 'http://x/1'}) == 'http://x/1'


def test_another_sources_qualified_id_does_not_match():
    ch = make_channel('roku', 'abc')
    entries = _entries(by_tvg_id={'pluto.abc': 'http://x/1'}, by_channel_id={'pluto:abc': 'http://x/1'})
    assert m3u._external_playlist_url(ch, entries, {}) == ''


def test_number_and_name_must_both_match():
    entries = _entries(by_num_name={('7', 'News'): 'http://x/1'})
    assert m3u._external_playlist_url(make_channel(number=7, name='News'), entries, {}) == 'http://x/1'
    assert m3u._external_playlist_url(make_channel(number=8, name='News'), entries, {}) == ''
    assert m3u._external_playlist_url(make_channel(number=7, name='Other'), entries, {}) == ''
    assert m3u._external_playlist_url(make_channel(number=None, name='News'), entries, {}) == ''


def test_unique_raw_streams_needs_a_bare_id_of_a_listed_channel():
    # Returns before any database query when nothing could match.
    ch = make_channel('roku', 'abc')
    assert m3u._unique_raw_streams([ch], None) == {}
    assert m3u._unique_raw_streams([ch], _entries()) == {}
    assert m3u._unique_raw_streams([ch], _entries(raw_channel_id={'zzz': ['http://x/1']})) == {}
