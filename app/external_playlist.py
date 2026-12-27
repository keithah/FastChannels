"""An external tuner's own M3U playlist (Bridge page, External tuners): read, and
matched to FastChannels' channels for the one bridge playlist at /channels.m3u8.

A wrong match plays the wrong channel without any error, so a channel is matched
by an ID that names it, and by number and name only as the last resort.
"""
import json
import logging
import re
import threading
import time
import uuid
from urllib.parse import urljoin

import requests

from . import folded_sources

log = logging.getLogger(__name__)

_TTL = 30.0          # a read playlist is used this long
_FAIL_TTL = 5.0      # after a failed read, the previous one is
_MAX_BYTES = 2 * 1024 * 1024
_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
_lock = threading.Lock()
_cached = ('', 0.0, {})   # url, fresh until (monotonic), entries


def parse(text: str, base_url: str) -> dict:
    """Index a playlist's stream URLs: 'ids' by tvg-id and channel-id, 'bare' by a
    channel-id that names no source (every stream that carries it), and 'num_name'
    by (channel number, name)."""
    by_tvg_id, by_channel_id, bare, num_name = {}, {}, {}, {}
    attrs = None
    for line in (text or '').lstrip('\ufeff').splitlines():
        line = line.strip()
        if line.startswith('#EXTINF'):
            attrs = dict(_ATTR_RE.findall(line))
            # The title follows the first comma outside the quoted values.
            title = _ATTR_RE.sub('', line).partition(',')[2]
        elif line and not line.startswith('#') and attrs is not None:
            stream = urljoin(base_url, line)
            tvg_id, channel_id = (attrs.get(k, '').strip() for k in ('tvg-id', 'channel-id'))
            if tvg_id:
                by_tvg_id[tvg_id] = stream
            if channel_id:
                by_channel_id[channel_id] = stream
                # A source-qualified guide ID already names the provider. Don't also
                # offer its stream to another provider through the bare ID.
                if not tvg_id.endswith(('.' + channel_id, ':' + channel_id)):
                    bare.setdefault(channel_id, []).append(stream)
            num = (attrs.get('tvg-chno') or attrs.get('channel-number') or '').strip()
            name = (attrs.get('tvg-name') or title).strip()
            if num and name:
                num_name[(num, name)] = stream
            attrs = None
    return {'ids': {**by_channel_id, **by_tvg_id}, 'bare': bare, 'num_name': num_name}


def entries(url: str | None) -> dict:
    """The tuner playlist at url, parsed; {} without one. Read at most every 30 seconds,
    one request at a time. A failed read keeps the last good answer."""
    global _cached
    url = (url or '').strip()
    if not url:
        return {}
    with _lock:
        cached_url, fresh_until, found = _cached
        if cached_url == url and fresh_until > time.monotonic():
            return found
        if cached_url != url:
            found = {}
        ttl = _FAIL_TTL
        try:
            with requests.get(url, timeout=(2, 5), stream=True) as resp:
                resp.raise_for_status()
                body = resp.raw.read(_MAX_BYTES + 1, decode_content=True)
            text = body.decode('utf-8', errors='replace')
            if len(body) > _MAX_BYTES or not text.lstrip('\ufeff \r\n').startswith('#EXTM3U'):
                raise ValueError('not an M3U playlist of at most 2 MB')
            found, ttl = parse(text, resp.url or url), _TTL
        except Exception as exc:  # noqa: BLE001 - the bridge playlist goes out without it
            log.warning('[bridge] external tuner playlist failed: %s', exc)
        _cached = (url, time.monotonic() + ttl, found)
        return found


def apituner_channel_id(ch) -> str:
    """The channel ID APITuner 0.1.36 gives an imported FastChannels channel
    (merge_catalog in apituner/fastchannels.py), which it keeps when the user renames
    or renumbers the channel. json.dumps' default spacing and escaping are part of it."""
    key = json.dumps((ch.source.name, ch.source_channel_id))
    return uuid.uuid5(uuid.NAMESPACE_URL, 'apituner:fastchannels:' + key).hex


def _unique_bare(bare: dict, channels) -> dict:
    """{bare channel-id: stream} for the IDs that name one stream and one local bridge channel."""
    if not any(ch.source_channel_id in bare for ch in channels):
        return {}
    from sqlalchemy import func
    from .generators.m3u import _build_channel_query
    from .models import Channel
    # Counted over the whole catalog even for a ?source= request. Otherwise leaving
    # one provider out could send its stream to another with the same ID.
    unique_ids = (_build_channel_query({}, activity='drm_bridge')
                  .with_entities(Channel.source_channel_id).order_by(None)
                  .group_by(Channel.source_channel_id).having(func.count() == 1))
    return {cid: bare[cid][0] for (cid,) in unique_ids if len(set(bare.get(cid, ()))) == 1}


def matcher(found: dict | None, channels):
    """A function giving a channel's stream URL in the tuner's playlist, or ''."""
    if not found:
        return lambda ch: ''
    ids, num_name = found['ids'], found['num_name']
    bare = _unique_bare(found['bare'], channels)

    def stream_url(ch) -> str:
        if ch.source and ch.source_channel_id:
            name, cid = ch.source.name, ch.source_channel_id
            for key in (folded_sources.tvg_id(ch), f'{name}:{cid}', f'{name}.{cid}', apituner_channel_id(ch)):
                if key in ids:
                    return ids[key]
            if cid in bare:
                return bare[cid]
        number = getattr(ch, 'number', None)
        return num_name.get(('' if number is None else str(number), ch.name or ''), '')

    return stream_url
