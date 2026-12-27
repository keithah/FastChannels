"""Reading an external tuner's playlist and choosing which of its streams a channel
gets (app/external_playlist.py). A wrong match plays the wrong channel without any error."""
import uuid

import pytest

from app import external_playlist
from app.external_playlist import apituner_channel_id, matcher, parse

from conftest import make_channel

BASE = 'http://tuner:8000/lists/all.m3u'
EMPTY = {'ids': {}, 'bare': {}, 'num_name': {}}


def _parse(*lines):
    return parse('\n'.join(('#EXTM3U',) + lines), BASE)


# ── parsing ───────────────────────────────────────────────────────────────────

def test_entry_is_indexed_by_every_id_it_carries():
    found = _parse('#EXTINF:-1 channel-id="c1" tvg-id="roku.abc" tvg-chno="7" tvg-name="News",News HD',
                   'http://tuner:8000/s/1')
    url = 'http://tuner:8000/s/1'
    assert found == {'ids': {'c1': url, 'roku.abc': url}, 'bare': {'c1': [url]}, 'num_name': {('7', 'News'): url}}


def test_a_tvg_id_wins_over_another_entrys_channel_id():
    found = _parse('#EXTINF:-1 tvg-id="x",A', 'http://x/guide', '#EXTINF:-1 channel-id="x",B', 'http://x/other')
    assert found['ids'] == {'x': 'http://x/guide'}


def test_relative_stream_is_resolved_against_the_playlist_address():
    assert _parse('#EXTINF:-1 tvg-id="a",A', 'stream/1.ts')['ids'] == {'a': 'http://tuner:8000/lists/stream/1.ts'}
    assert _parse('#EXTINF:-1 tvg-id="a",A', '/s/1')['ids'] == {'a': 'http://tuner:8000/s/1'}


def test_comma_inside_a_quoted_attribute_does_not_end_the_attributes():
    found = _parse('#EXTINF:-1 group-title="News, Weather" tvg-id="a" tvg-chno="3",Name, with comma', 'http://x/1')
    assert found['ids'] == {'a': 'http://x/1'}
    assert found['num_name'] == {('3', 'Name, with comma'): 'http://x/1'}


def test_number_falls_back_to_channel_number_and_name_to_the_title():
    found = _parse('#EXTINF:-1 channel-number="12" tvg-name="",Title', 'http://x/1')
    assert found['num_name'] == {('12', 'Title'): 'http://x/1'}


def test_bom_blank_lines_and_other_tags_are_skipped():
    found = parse('\ufeff#EXTM3U\n\n#EXTINF:-1 tvg-id="a",A\n#EXTVLCOPT:x=1\n\n  http://x/1  \n', BASE)
    assert found['ids'] == {'a': 'http://x/1'}


def test_stream_line_without_an_entry_is_ignored():
    found = _parse('http://x/orphan', '#EXTINF:-1 tvg-id="a",A', 'http://x/1', 'http://x/second')
    assert found['ids'] == {'a': 'http://x/1'}


def test_source_qualified_guide_id_keeps_its_bare_id_from_other_providers():
    for tvg_id in ('roku.abc', 'roku:abc'):
        found = _parse(f'#EXTINF:-1 channel-id="abc" tvg-id="{tvg_id}",A', 'http://x/1')
        assert found['bare'] == {}
        assert found['ids']['abc'] == 'http://x/1'


def test_same_bare_id_twice_keeps_both_streams():
    found = _parse('#EXTINF:-1 channel-id="abc",A', 'http://x/1', '#EXTINF:-1 channel-id="abc",B', 'http://x/2')
    assert found['bare'] == {'abc': ['http://x/1', 'http://x/2']}


def test_empty_playlist():
    assert parse('', BASE) == EMPTY
    assert parse(None, BASE) == EMPTY


# ── matching ──────────────────────────────────────────────────────────────────

def test_apituner_id_matches_apituner_0_1_36():
    # APITuner hashes json.dumps((source, id)) with the default spacing; any
    # other spelling of the same pair gives a different ID.
    ch = make_channel('roku', 'abc"1')
    expected = uuid.uuid5(uuid.NAMESPACE_URL, 'apituner:fastchannels:["roku", "abc\\"1"]').hex
    assert apituner_channel_id(ch) == expected
    assert apituner_channel_id(make_channel('roku', 'abc')) != expected


@pytest.fixture
def unique(monkeypatch):
    """Stands in for the catalog query: the bare IDs that name one stream and one channel."""
    ids = {}
    monkeypatch.setattr(external_playlist, '_unique_bare', lambda bare, channels: ids)
    return ids


def test_no_playlist_means_no_match(unique):
    ch = make_channel()
    assert matcher(None, [ch])(ch) == ''
    assert matcher({}, [ch])(ch) == ''
    assert matcher(EMPTY, [ch])(ch) == ''


def test_matches_are_tried_in_order(unique):
    ch = make_channel('roku', 'abc', number=7, name='News')
    steps = [('ids', 'roku.abc'), ('ids', 'roku:abc'), ('ids', apituner_channel_id(ch)),
             ('unique', 'abc'), ('num_name', ('7', 'News'))]
    for first in range(len(steps)):
        found = {'ids': {}, 'bare': {}, 'num_name': {}}
        unique.clear()
        for rank, (where, key) in enumerate(steps[first:], start=first):
            (unique if where == 'unique' else found[where])[key] = f'http://x/{rank}'
        assert matcher(found, [ch])(ch) == f'http://x/{first}'


def test_bare_id_is_used_only_when_it_is_unique(unique):
    ch = make_channel('roku', 'abc')
    found = {**EMPTY, 'bare': {'abc': ['http://x/1']}}
    assert matcher(found, [ch])(ch) == ''          # the catalog query left it out
    unique['abc'] = 'http://x/1'
    assert matcher(found, [ch])(ch) == 'http://x/1'


def test_another_sources_qualified_id_does_not_match(unique):
    ch = make_channel('roku', 'abc')
    found = {**EMPTY, 'ids': {'pluto.abc': 'http://x/1', 'pluto:abc': 'http://x/1'}}
    assert matcher(found, [ch])(ch) == ''


def test_number_and_name_must_both_match(unique):
    match = matcher({**EMPTY, 'num_name': {('7', 'News'): 'http://x/1'}}, [])
    assert match(make_channel(number=7, name='News')) == 'http://x/1'
    assert match(make_channel(number=8, name='News')) == ''
    assert match(make_channel(number=7, name='Other')) == ''
    assert match(make_channel(number=None, name='News')) == ''


def test_unique_bare_needs_a_bare_id_of_a_listed_channel():
    # Returns before any database query when nothing could match.
    ch = make_channel('roku', 'abc')
    assert external_playlist._unique_bare({}, [ch]) == {}
    assert external_playlist._unique_bare({'zzz': ['http://x/1']}, [ch]) == {}


# ── reading ───────────────────────────────────────────────────────────────────

class _Answer:
    url = BASE

    def __init__(self, body, status=200):
        self.status_code = status
        self.raw = type('Raw', (), {'read': staticmethod(lambda n, decode_content=True: body[:n])})

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise external_playlist.requests.HTTPError(str(self.status_code))


@pytest.fixture
def tuner(monkeypatch):
    """answers: what each read of the playlist gets. Returns the list of reads made."""
    monkeypatch.setattr(external_playlist, '_cached', ('', 0.0, {}))
    clock = [1000.0]
    monkeypatch.setattr(external_playlist.time, 'monotonic', lambda: clock[0])
    answers, reads = [], []

    def get(url, **kwargs):
        reads.append(url)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(external_playlist.requests, 'get', get)
    return answers, reads, clock


GOOD = b'#EXTM3U\n#EXTINF:-1 tvg-id="a",A\nhttp://x/1\n'


def test_no_address_reads_nothing(tuner):
    _answers, reads, _clock = tuner
    assert external_playlist.entries('') == {} and external_playlist.entries(None) == {}
    assert reads == []


def test_a_read_playlist_is_kept_for_thirty_seconds(tuner):
    answers, reads, clock = tuner
    answers += [_Answer(GOOD), _Answer(GOOD.replace(b'x/1', b'x/2'))]
    assert external_playlist.entries(BASE)['ids'] == {'a': 'http://x/1'}
    clock[0] += 29
    assert external_playlist.entries(BASE)['ids'] == {'a': 'http://x/1'}
    assert len(reads) == 1
    clock[0] += 2
    assert external_playlist.entries(BASE)['ids'] == {'a': 'http://x/2'}


@pytest.mark.parametrize('bad', [
    _Answer(b'', 503), _Answer(b'<html>not a playlist</html>'),
    _Answer(b'#EXTM3U\n' + b'#' * external_playlist._MAX_BYTES), OSError('refused'),
])
def test_a_failed_read_keeps_the_last_good_playlist_and_is_tried_again_soon(tuner, bad):
    answers, reads, clock = tuner
    answers += [_Answer(GOOD), bad, _Answer(GOOD)]
    assert external_playlist.entries(BASE)['ids'] == {'a': 'http://x/1'}
    clock[0] += 31
    assert external_playlist.entries(BASE)['ids'] == {'a': 'http://x/1'}
    clock[0] += 4
    assert external_playlist.entries(BASE)['ids'] == {'a': 'http://x/1'} and len(reads) == 2
    clock[0] += 2
    external_playlist.entries(BASE)
    assert len(reads) == 3


def test_another_address_does_not_get_the_old_playlist(tuner):
    answers, _reads, _clock = tuner
    answers += [_Answer(GOOD), OSError('refused')]
    assert external_playlist.entries(BASE)['ids']
    assert external_playlist.entries('http://other/list.m3u') == {}
