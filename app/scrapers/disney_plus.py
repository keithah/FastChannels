"""
disney_plus.py — Disney+ via a direct subscription: live events as event channels.

Disney+ runs on Disney Media Platform (BAM), the same stack as disney_tve.py and
espn.py. This source uses the Android TV client identity the Disney+ TV app uses:

- Device/account auth is BAM's public GraphQL API (registerDevice, loginTv,
  switchProfile, refreshToken). The app's API key and client ids are public
  values shipped in the Android TV APK; the account signs in with its Disney+
  email and password. Tokens are refreshed with the saved refresh token, so the
  password is only used on the first sign-in (or if the refresh token expires).
- Live events come from the Explore API: the same page rows the TV app's Home /
  Live surfaces show. An item whose playback action is `linear` (or carries an
  `airingEventState` timeline) is a live airing/event. Each event becomes a
  temporary channel: it retires two hours after its scheduled end and is
  deleted a day later, like the other event sources.
- Playback: Explore deeplink `action=playback` (channelId, or deeplinkId when no
  channel id is known) → resourceId → POST /v7/playback/ctr-regular → Widevine
  HLS (slide source for linear). The Widevine license is at the linear license
  endpoint; every channel needs the DRM bridge.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .base import (BaseScraper, ChannelData, ConfigField, EVENT_CHANNEL_TAG,
                   ProgramData, ScrapeSkipError, infer_language_from_metadata)
from ..tve.adobe_pass import TVENotAuthorizedError

logger = logging.getLogger(__name__)

SCHEME = 'disney-plus://'
SOURCE_NAME = 'disney_plus'

SITE = 'https://www.disneyplus.com'
CLIENT_ID = 'disney-svod-3d9324fc'
# Public Android TV client api key (same tier as espn.py's BAM key).
API_KEY = 'ZGlzbmV5JmFuZHJvaWQmMS4wLjA.bkeb0m230uUhv8qrAXuNu39tbE_mD5EEhM_NAcohjyA'
APP_VERSION = '26.6.0+rc5-2026.04.21.0'
CLIENT_VERSION = '19.0.0'
SDK_VERSION = '7.0'
EXPLORE_VERSION = 'v1.10'
UA = f'BAMSDK/v{CLIENT_VERSION} ({CLIENT_ID} {APP_VERSION}; v{SDK_VERSION}/v{CLIENT_VERSION}; android; tv)'

GRAPHQL_DEVICE = 'https://disney.api.edge.bamgrid.com/graph/v1/device/graphql'
GRAPHQL_PUBLIC = 'https://disney.api.edge.bamgrid.com/v1/public/graphql'
EXPLORE_BASE = 'https://disney.api.edge.bamgrid.com/explore'
PLAYBACK_URL = 'https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular'
LICENSE_URL = 'https://disney.playback.edge.bamgrid.com/widevine/v1/channel/obtain-license'
IMAGE_URL = ('https://disney.images.edge.bamgrid.com/ripcut-delivery/v2/variant/disney/'
             '{}/scale?width=800&aspectRatio=1.78')

EVENT_CHANNEL_PREFIX = 'event:'
EVENT_END_GRACE_SECONDS = 2 * 3600
EVENT_LOOKAHEAD_HOURS = 48
_EVENT_DEEPLINKS = ('live', 'sports', 'espn', 'home')
_TOKEN_REFRESH_MARGIN = 10 * 60
_STREAM_CACHE_TTL = 10 * 60
_EVENT_LABEL = 'Disney+ Events'

_SIGN_IN_MSG = 'Disney+: not signed in — add your Disney+ email and password on the source card.'

_BASE_HEADERS = {
    'User-Agent': UA,
    'x-application-version': APP_VERSION,
    'x-bamsdk-platform-id': 'android-tv',
    'x-bamsdk-client-id': CLIENT_ID,
    'x-bamsdk-platform': 'android/google/tv',
    'x-bamsdk-version': CLIENT_VERSION,
    'x-dss-edge-accept': 'vnd.dss.edge+json; version=2',
    'Accept': 'application/json',
    'Origin': SITE,
    'Referer': SITE + '/',
}

_REGISTER_DEVICE = ('mutation ($registerDevice: RegisterDeviceInput!) '
                    '{registerDevice(registerDevice: $registerDevice) {__typename}}')
_LOGIN_TV = ('mutation loginTv($input: LoginInput!) { login(login: $input) { '
             'account { id activeProfile { id } profiles { id name attributes { isDefault kidsModeEnabled } } } '
             'actionGrant activeSession { sessionId isSubscriber } } }')
_SWITCH_PROFILE = ('mutation switchProfile($input: SwitchProfileInput!) { '
                   'switchProfile(switchProfile: $input) { account { id activeProfile { id } } } }')
_REFRESH_TOKEN = ('mutation refreshToken($input:RefreshTokenInput!) '
                  '{ refreshToken(refreshToken:$input) { activeSession{sessionId} } }')


class DisneyPlusAPIError(RuntimeError):
    """An Explore/BAM request failed."""

    def __init__(self, message: str, code: str = '', status: int | None = None):
        super().__init__(message)
        self.code = code or ''
        self.status = status


class DisneyPlusAuthError(DisneyPlusAPIError):
    """Disney+ rejected the account sign-in or token."""


def _find_playback_action(item: dict) -> dict | None:
    """The item's playback action, looking inside a modal action when needed."""
    actions = item.get('actions') if isinstance(item, dict) else None
    if not isinstance(actions, list):
        return None
    for action in actions:
        if not isinstance(action, dict):
            continue
        if action.get('type') == 'playback' and (action.get('resourceId') or action.get('deeplinkId')):
            return action
        if action.get('type') == 'modal':
            nested = _find_playback_action(action)
            if nested:
                return nested
    return None


def _channel_id_from_resource(resource_id) -> str | None:
    """The linear channelId encoded in a base64 playback resourceId."""
    if isinstance(resource_id, dict):
        return (resource_id.get('channelId') or resource_id.get('contentId') or None)
    if not isinstance(resource_id, str) or not resource_id:
        return None
    try:
        padded = resource_id + '=' * (-len(resource_id) % 4)
        data = json.loads(base64.b64decode(padded).decode('utf-8'))
    except Exception:
        return None
    if isinstance(data, dict):
        return data.get('channelId') or data.get('contentId') or None
    return None


def _item_title(item: dict) -> str:
    for row in item.get('containers') or []:
        if isinstance(row, dict) and row.get('type') == 'details':
            visuals = row.get('visuals') or {}
            title = visuals.get('title') or visuals.get('name')
            if isinstance(title, str) and title.strip():
                return title.strip()
    visuals = item.get('visuals') or {}
    for key in ('title', 'name', 'showTitle'):
        value = visuals.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def _description(visuals: dict) -> str | None:
    desc = visuals.get('description')
    if isinstance(desc, str) and desc.strip():
        return desc.strip()
    if isinstance(desc, dict):
        for key in ('medium', 'brief', 'full'):
            value = desc.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    prompt = visuals.get('prompt')
    return prompt.strip() if isinstance(prompt, str) and prompt.strip() else None


def _image_url(node) -> str | None:
    """First image URL/imageId in a visuals subtree (imageId → ripcut URL)."""
    found: list[str] = []

    def walk(value):
        if isinstance(value, dict):
            image_id = value.get('imageId')
            if isinstance(image_id, str) and image_id:
                found.append(IMAGE_URL.format(image_id))
            for key, child in value.items():
                if key in ('url', 'src') and isinstance(child, str) and child.startswith('http'):
                    found.append(child)
                else:
                    walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(node)
    return found[0] if found else None


def _dt(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = value / 1000 if value > 10_000_000_000 else value
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    try:
        text = str(value).strip()
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _safe_key(value: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]+', '-', value or '').strip('-')[:160]


def _parse_event_item(item: dict) -> dict | None:
    """Parse one Explore item into an event dict, or None when it isn't one."""
    if not isinstance(item, dict):
        return None
    action = _find_playback_action(item)
    if not action:
        return None
    visuals = item.get('visuals') or {}
    badging = visuals.get('badging') or {}
    state_obj = badging.get('airingEventState') if isinstance(badging, dict) else None
    state_obj = state_obj if isinstance(state_obj, dict) else {}
    contentType = (action.get('contentType') or '').lower()
    timeline = state_obj.get('timeline') or {}
    is_linear = contentType == 'linear'
    has_timeline = bool(timeline.get('startTime') or timeline.get('endTime'))
    if not is_linear and not (state_obj and has_timeline):
        return None

    start = _dt(timeline.get('startTime') or visuals.get('startTime') or visuals.get('startDateTime'))
    end = _dt(timeline.get('endTime') or visuals.get('endTime') or visuals.get('endDateTime'))
    if not start and not end:
        return None
    if not start:
        start = end
    if not end:
        end = start + timedelta(hours=4)

    resource_id = action.get('resourceId') or ''
    channel_id = _channel_id_from_resource(resource_id) or action.get('channelId') or visuals.get('channelId')
    deeplink_id = str(action.get('deeplinkId') or item.get('deeplinkId') or '')
    if deeplink_id.startswith('entity-'):
        deeplink_id = deeplink_id[len('entity-'):]

    title = _item_title(item)
    attribution = visuals.get('networkAttribution') or {}
    network = (attribution.get('ttsText') or '').strip() if isinstance(attribution, dict) else ''
    if not title:
        title = network or 'Disney+ Event'
    if network and title and network.casefold() not in title.casefold():
        name = f'{network} - {title}'
    else:
        name = title

    raw_key = deeplink_id or (
        f'{channel_id}-{int(start.timestamp())}' if channel_id else '')
    if not raw_key:
        raw_key = hashlib.sha1(f'{title}|{start.isoformat()}'.encode()).hexdigest()[:16]
    event_key = _safe_key(raw_key) or hashlib.sha1(
        f'{title}|{start.isoformat()}'.encode()).hexdigest()[:16]

    meta = visuals.get('metastringParts') or {}
    league = meta.get('sportsLeague') if isinstance(meta, dict) else None
    league = league.get('name') if isinstance(league, dict) else None
    sport = None
    if isinstance(meta, dict):
        for key in ('sportsSport', 'sport'):
            value = meta.get(key)
            if isinstance(value, dict) and value.get('name'):
                sport = value['name']
                break
            if isinstance(value, str) and value.strip():
                sport = value.strip()
                break
    if not sport and isinstance(meta.get('sportsLeague'), dict):
        sport = meta['sportsLeague'].get('sportName') or meta['sportsLeague'].get('sport')

    logo = None
    if isinstance(attribution, dict):
        logo = _image_url(((attribution.get('artwork') or {}).get('brand') or {}).get('logo'))
    if not logo:
        logo = _image_url(visuals.get('artwork')) or _image_url(visuals)

    state = str(state_obj.get('state') or '').strip().lower()
    return {
        'key': event_key,
        'title': title.strip()[:256],
        'name': name.strip()[:256],
        'description': _description(visuals),
        'start': start,
        'end': end,
        'state': state,
        'channel_id': channel_id,
        'deeplink_id': deeplink_id,
        'resource_id': resource_id if isinstance(resource_id, str) else '',
        'logo': logo,
        'sport': sport,
        'league': league,
        'language': infer_language_from_metadata(title),
    }


def extract_events(payload) -> list[dict]:
    """Walk an Explore response and return its live/upcoming event items."""
    events: list[dict] = []

    def walk(node):
        if isinstance(node, dict):
            parsed = _parse_event_item(node)
            if parsed:
                events.append(parsed)
                return
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(payload)
    return events


def event_in_window(event: dict, now: datetime | None = None) -> bool:
    """Live now/upcoming within the lookahead, not a replay or already over."""
    now = now or datetime.now(timezone.utc)
    state = (event.get('state') or '').lower()
    if state in ('replay', 'ended', 'complete', 'completed'):
        return False
    start, end = event.get('start'), event.get('end')
    if end and end + timedelta(seconds=EVENT_END_GRACE_SECONDS) <= now:
        return False
    if start and start > now + timedelta(hours=EVENT_LOOKAHEAD_HOURS):
        return False
    return True


class DisneyPlusScraper(BaseScraper):
    """Disney+ live events as temporary event channels."""

    source_name = SOURCE_NAME
    added_in = '6.4.0'
    display_name = 'Disney+'
    source_category = 'premium'
    is_premium = True
    scrape_interval = 120
    stream_audit_enabled = True
    config_required = True
    license_url = LICENSE_URL
    all_channels_require_drm_bridge = True

    config_schema = [
        ConfigField('email', 'Disney+ email', required=True, placeholder='you@example.com',
                    help_text='The email for your Disney+ account (the MyDisney login).'),
        ConfigField('password', 'Disney+ password', field_type='password', required=True,
                    secret=True, help_text='Your Disney+ password. It is only used to sign in; '
                    'the session is kept with a refresh token.'),
        ConfigField('profile_id', 'Profile ID (optional)', placeholder='Leave blank for the default profile',
                    help_text='Disney+ profile to use. Leave blank to use the account default.'),
        ConfigField('profile_pin', 'Profile PIN (optional)', field_type='password', secret=True,
                    help_text='Only needed when the chosen profile is PIN-protected.'),
        ConfigField('include_events', 'Include live events', field_type='toggle', default='true',
                    help_text='Live events your Disney+ subscription includes, as temporary channels, '
                              'one per event.'),
    ]

    def __init__(self, config: dict | None = None):
        super().__init__(config)
        self.session.headers.update(_BASE_HEADERS)
        self.hide_missing_event_channels = True
        self._events_cache: list[dict] | None = None
        self._config_cache: dict | None = None

    # ── auth ────────────────────────────────────────────────────────────────

    def _flag(self, key: str) -> bool:
        return str(self.config.get(key, 'true')).strip().lower() in ('1', 'true', 'yes', 'on')

    @staticmethod
    def _sdk_token(data: dict) -> dict:
        sdk = ((data or {}).get('extensions') or {}).get('sdk') or {}
        token = sdk.get('token') if isinstance(sdk, dict) else None
        return token if isinstance(token, dict) else {}

    def _store_sdk_token(self, data: dict, *, new_sign_in: bool = False) -> str:
        token = self._sdk_token(data)
        access = token.get('accessToken')
        if not access:
            raise DisneyPlusAuthError('Disney+: sign-in did not return an access token.')
        refresh = token.get('refreshToken')
        try:
            expires_in = float(token.get('expiresIn') or 4 * 3600)
        except (TypeError, ValueError):
            expires_in = 4 * 3600
        self._update_config('access_token', access)
        if refresh:
            self._update_config('refresh_token', refresh)
        self._update_config('expires_at', time.time() + expires_in)
        if new_sign_in:
            self._update_config('signed_in_at', int(time.time()))
        self._update_config('signin_error', None)
        return access

    def _check_errors(self, data, *, auth: bool = False, context: str = 'request'):
        if not isinstance(data, dict):
            return
        errors = data.get('errors') or []
        if errors:
            first = errors[0] if isinstance(errors[0], dict) else {'message': str(errors[0])}
            extensions = first.get('extensions') or {}
            code = extensions.get('code') or first.get('code') or ''
            message = first.get('message') or first.get('description') or code or 'unknown error'
            cls = DisneyPlusAuthError if auth else DisneyPlusAPIError
            raise cls(f'Disney+ {context} failed: {message}', code=code)
        err = data.get('error')
        if err:
            code = data.get('error_code') or str(err)
            message = data.get('error_description') or str(err)
            cls = DisneyPlusAuthError if auth else DisneyPlusAPIError
            raise cls(f'Disney+ {context} failed: {message}', code=code)

    def _register_device(self) -> str:
        payload = {
            'variables': {'registerDevice': {
                'applicationRuntime': 'android',
                'attributes': {
                    'osDeviceIds': [], 'manufacturer': 'NVIDIA', 'model': 'SHIELD Android TV',
                    'operatingSystem': 'Android', 'operatingSystemVersion': '11', 'brand': 'NVIDIA',
                },
                'deviceFamily': 'android', 'deviceLanguage': 'en', 'deviceProfile': 'tv',
                'devicePlatformId': 'android-tv',
            }},
            'query': _REGISTER_DEVICE,
        }
        r = self.session.post(GRAPHQL_DEVICE, json=payload,
                              headers={'authorization': API_KEY, 'Content-Type': 'application/json'},
                              timeout=25)
        data = self._json(r)
        self._check_errors(data, context='device registration')
        token = self._sdk_token(data).get('accessToken')
        if not token:
            raise DisneyPlusAuthError('Disney+: device registration returned no token.')
        return token

    def _login_with_password(self) -> str:
        email = (self.config.get('email') or '').strip()
        password = self.config.get('password') or ''
        if not email or not password:
            raise ScrapeSkipError('Disney+ requires your email and password — add them on the source card.')
        anonymous = self._register_device()
        payload = {
            'operationName': 'loginTv',
            'variables': {'input': {'email': email, 'password': password}},
            'query': _LOGIN_TV,
        }
        r = self.session.post(GRAPHQL_PUBLIC, json=payload,
                              headers={'authorization': anonymous, 'Content-Type': 'application/json'},
                              timeout=25)
        data = self._json(r)
        errors = data.get('errors') if isinstance(data, dict) else None
        if r.status_code in (400, 401, 403) or errors:
            message = self._login_error_message(errors)
            self._update_config('signin_error', message)
            raise DisneyPlusAuthError(message)
        self._check_errors(data, auth=True, context='sign-in')
        self._store_sdk_token(data, new_sign_in=True)

        login = ((data.get('data') or {}).get('login') or {})
        account = login.get('account') or {}
        profiles = account.get('profiles') or []
        active = (account.get('activeProfile') or {}).get('id')
        wanted = (self.config.get('profile_id') or '').strip()
        profile_id = wanted or active or next(
            (p.get('id') for p in profiles if isinstance(p, dict)
             and ((p.get('attributes') or {}).get('isDefault'))), None)
        if not profile_id and profiles:
            first = profiles[0]
            profile_id = first.get('id') if isinstance(first, dict) else None
        if profile_id:
            try:
                self._switch_profile(profile_id)
            except DisneyPlusAuthError:
                # Don't leave a session bound to the account's default profile:
                # the next run must sign in and select the requested profile again.
                self._clear_session_tokens()
                raise
        return self.config.get('access_token') or ''

    @staticmethod
    def _login_error_message(errors) -> str:
        first = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
        extensions = first.get('extensions') if isinstance(first.get('extensions'), dict) else {}
        code = str(extensions.get('code') or first.get('code') or '').lower()
        if 'password-reset' in code:
            return ('Disney+ says this account must reset its password. '
                    'Reset it on disneyplus.com, then try again.')
        description = str(first.get('description') or '').strip()
        if description:
            return f'Disney+ sign-in failed: {description}'
        return 'Disney+ rejected the email or password.'

    def _switch_profile(self, profile_id: str) -> str:
        token = self.config.get('access_token') or ''
        variables = {'profileId': profile_id}
        pin = (self.config.get('profile_pin') or '').strip()
        if pin:
            variables['entryPin'] = pin
        payload = {
            'operationName': 'switchProfile',
            'variables': {'input': variables},
            'query': _SWITCH_PROFILE,
        }
        r = self.session.post(GRAPHQL_PUBLIC, json=payload,
                              headers={'authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
                              timeout=25)
        data = self._json(r)
        errors = data.get('errors') if isinstance(data, dict) else None
        if errors and 'pin' in json.dumps(errors).lower():
            raise DisneyPlusAuthError('Disney+: the chosen profile PIN was required or rejected.')
        self._check_errors(data, auth=True, context='profile switch')
        if self._sdk_token(data).get('accessToken'):
            return self._store_sdk_token(data)
        return token

    def _refresh(self) -> str:
        refresh_token = self.config.get('refresh_token')
        if not refresh_token:
            raise DisneyPlusAuthError('Disney+: no refresh token saved.')
        payload = {
            'operationName': 'refreshToken',
            'variables': {'input': {'refreshToken': refresh_token}},
            'query': _REFRESH_TOKEN,
        }
        r = self.session.post(GRAPHQL_DEVICE, json=payload,
                              headers={'authorization': API_KEY, 'Content-Type': 'application/json'},
                              timeout=25)
        data = self._json(r)
        self._check_errors(data, auth=True, context='token refresh')
        return self._store_sdk_token(data)

    def _ensure_session(self, force: bool = False) -> str:
        now = time.time()
        token = self.config.get('access_token')
        expires_at = float(self.config.get('expires_at') or 0)
        if token and not force and expires_at - now > _TOKEN_REFRESH_MARGIN:
            return token
        if not force and self.config.get('refresh_token'):
            try:
                return self._refresh()
            except Exception as exc:
                logger.warning('[disney_plus] token refresh failed, signing in again: %s', exc)
        try:
            return self._login_with_password()
        except ScrapeSkipError:
            raise
        except DisneyPlusAPIError as exc:
            self._update_config('signin_error', str(exc))
            raise

    def _clear_expired_token(self) -> None:
        self._update_config('access_token', None)
        self._update_config('expires_at', 0)

    def _clear_session_tokens(self) -> None:
        self._update_config('access_token', None)
        self._update_config('refresh_token', None)
        self._update_config('expires_at', 0)
        self._update_config('signed_in_at', None)

    def _signed_in(self) -> bool:
        return bool(self.config.get('access_token'))

    def pre_run_setup(self) -> None:
        if (self.config.get('email') or '').strip() and self.config.get('password'):
            self._ensure_session()

    # ── API helpers ─────────────────────────────────────────────────────────

    @staticmethod
    def _json(r) -> dict:
        try:
            data = r.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _explore_get(self, path: str, params: dict | None = None) -> dict:
        url = f'{EXPLORE_BASE}/{EXPLORE_VERSION}{path}'
        for attempt in range(2):
            token = self._ensure_session()
            headers = {'Authorization': f'Bearer {token}', 'x-bamsdk-transaction-id': str(uuid.uuid4())}
            r = self.session.get(url, params=params, headers=headers, timeout=25)
            if r.status_code == 401 and attempt == 0:
                self._clear_expired_token()
                continue
            if r.status_code in (401, 403):
                raise DisneyPlusAuthError(
                    'Disney+: the saved session was rejected — check your Disney+ sign-in.', status=r.status_code)
            data = self._json(r)
            if not r.ok:
                raise DisneyPlusAPIError(
                    f'Disney+ request failed (HTTP {r.status_code}).', status=r.status_code)
            self._check_errors(data, context='request')
            return data
        raise DisneyPlusAuthError(_SIGN_IN_MSG)

    def _deeplink_action(self, ref_id: str, ref_type: str = 'deeplinkId',
                         action: str = 'browse') -> dict:
        data = self._explore_get('/deeplink', params={
            'refId': ref_id, 'refIdType': ref_type, 'action': action})
        return (data.get('data') or {}).get('deeplink') or {}

    def _browse_page_id(self, ref_id: str) -> str | None:
        for ref_type in ('deeplinkId', 'slug'):
            try:
                deeplink = self._deeplink_action(ref_id, ref_type=ref_type, action='browse')
            except DisneyPlusAuthError:
                raise
            except DisneyPlusAPIError:
                if ref_type == 'slug':
                    raise
                continue
            for action in deeplink.get('actions') or []:
                if isinstance(action, dict) and action.get('type') == 'browse' and action.get('pageId'):
                    return action['pageId']
        return None

    def _page(self, page_id: str) -> dict:
        data = self._explore_get(f'/page/{page_id}', params={
            'disableSmartFocus': 'true', 'limit': 999, 'enhancedContainersLimit': 99})
        return (data.get('data') or {}).get('page') or {}

    # ── channels / events ───────────────────────────────────────────────────

    def _switched_off_ids(self) -> set[str]:
        """Stored event rows when the user has turned events off, so they leave
        the output as excluded rather than waiting for the missing grace."""
        if self._flag('include_events'):
            return set()
        from ..models import Channel, Source
        rows = (Channel.query.join(Source).with_entities(Channel.source_channel_id)
                .filter(Source.name == SOURCE_NAME).all())
        return {cid for (cid,) in rows if cid.startswith(EVENT_CHANNEL_PREFIX)}

    def _fetch_events(self) -> list[dict]:
        if not self._flag('include_events'):
            self._events_cache = []
            return []
        now = datetime.now(timezone.utc)
        merged: dict[str, dict] = {}
        errors = 0
        for ref in _EVENT_DEEPLINKS:
            try:
                page_id = self._browse_page_id(ref)
                if not page_id:
                    continue
                payload = self._page(page_id)
            except DisneyPlusAuthError:
                raise
            except ScrapeSkipError:
                raise
            except Exception as exc:  # noqa: BLE001
                errors += 1
                logger.warning('[disney_plus] event page %s failed: %s', ref, exc)
                continue
            for event in extract_events(payload):
                if event['key'] in merged:
                    continue
                if not event_in_window(event, now):
                    continue
                merged[event['key']] = event
        if not merged and errors == len(_EVENT_DEEPLINKS):
            raise RuntimeError('Disney+: could not load live events (all event pages failed)')
        events = sorted(merged.values(), key=lambda e: (e.get('start') or now, e['key']))
        self._events_cache = events
        self._update_cache('disney_plus_events', {
            e['key']: {
                'channel_id': e.get('channel_id'), 'deeplink_id': e.get('deeplink_id'),
                'start': e['start'].isoformat() if e.get('start') else None,
                'end': e['end'].isoformat() if e.get('end') else None,
            } for e in events})
        return events

    def fetch_channels(self) -> list[ChannelData]:
        self.excluded_channel_ids = self._switched_off_ids()
        if not self._flag('include_events'):
            self._events_cache = []
            return []
        events = self._fetch_events()
        out = []
        for ev in events:
            stream_url = f'{SCHEME}{ev["key"]}/{ev.get("channel_id") or ""}'
            out.append(ChannelData(
                source_channel_id=f'{EVENT_CHANNEL_PREFIX}{ev["key"]}',
                name=ev['name'],
                slug=f'disney-plus-{ev["key"]}',
                logo_url=ev.get('logo'),
                stream_url=stream_url,
                stream_type='hls',
                category='Sports',
                language=ev.get('language') or 'en',
                country='US',
                description=ev.get('description'),
                guide_key=f'{EVENT_CHANNEL_PREFIX}{ev["key"]}',
                tags=[EVENT_CHANNEL_TAG, _EVENT_LABEL],
                sport=ev.get('sport'),
                league=ev.get('league'),
                gracenote_mode='off',
                retire_at=ev['end'] + timedelta(seconds=EVENT_END_GRACE_SECONDS),
                delete_at=ev['end'] + timedelta(seconds=EVENT_END_GRACE_SECONDS + 24 * 3600),
            ))
        logger.info('[disney_plus] %d event channel(s)', len(out))
        return out

    def fetch_epg(self, channels: list[ChannelData], **kwargs) -> list[ProgramData]:
        by_id = {c.source_channel_id: c for c in channels}
        events = self._events_cache
        if events is None:
            if self._flag('include_events') and (
                    self._signed_in() or ((self.config.get('email') or '').strip()
                                          and self.config.get('password'))):
                try:
                    events = self._fetch_events()
                except Exception as exc:  # noqa: BLE001
                    logger.warning('[disney_plus] no event guide this run: %s', exc)
                    events = []
            else:
                events = []
        programs = []
        for ev in events:
            cid = f'{EVENT_CHANNEL_PREFIX}{ev["key"]}'
            if cid not in by_id:
                continue
            programs.append(ProgramData(
                source_channel_id=cid,
                title=ev.get('title') or ev['name'],
                start_time=ev['start'],
                end_time=ev['end'],
                description=ev.get('description'),
                poster_url=ev.get('logo'),
                category='Sports',
                is_live=True,
                episode_id=ev['key'],
            ))
        logger.debug('[disney_plus] %d guide entries', len(programs))
        return programs

    # ── playback / DRM ──────────────────────────────────────────────────────

    def audit_resolve(self, raw_url: str) -> str:
        # An upcoming event's stream isn't live yet; its place in the schedule
        # is the check (same as hbomax). Live/current events resolve normally.
        event_key = _parse_stream_url(raw_url)[0]
        info = (self.cache.get('disney_plus_events') or {}).get(event_key) or {}
        start = _dt(info.get('start'))
        if start and start > datetime.now(timezone.utc) + timedelta(minutes=10):
            return raw_url
        try:
            return self.resolve(raw_url)
        except TVENotAuthorizedError:
            raise

    def resolve(self, raw_url: str) -> str:
        event_key, channel_id, deeplink_id = _parse_stream_url(raw_url)
        streams = dict(self.cache.get('disney_plus_streams') or {})
        # Keyed by the event key: the license proxy passes the channel's
        # source_channel_id (`event:<key>`) and strips that prefix to find it.
        cache_key = event_key
        cached = streams.get(cache_key)
        if cached and time.time() - float(cached.get('at') or 0) < _STREAM_CACHE_TTL:
            return cached['manifest_url']

        info = (self.cache.get('disney_plus_events') or {}).get(event_key) or {}
        channel_id = channel_id or info.get('channel_id')
        deeplink_id = deeplink_id or info.get('deeplink_id')
        if not (channel_id or deeplink_id):
            raise RuntimeError('Disney+: this event has no channel or deeplink id to play.')
        if channel_id:
            ref_id, ref_type = channel_id, 'channelId'
        else:
            ref_id, ref_type = deeplink_id, 'deeplinkId'
        deeplink = self._deeplink_action(ref_id, ref_type=ref_type, action='playback')
        actions = deeplink.get('actions') or []
        playback = next((a for a in actions if isinstance(a, dict) and a.get('resourceId')), None)
        if not playback:
            raise RuntimeError('Disney+: playback is not available for this event right now.')
        resource_id = playback['resourceId']

        body = {
            'playbackId': resource_id,
            'playback': {'attributes': {
                'codecs': {'supportsMultiCodecMaster': False},
                'protocol': 'HTTPS',
                'frameRates': [60],
                'assetInsertionStrategy': 'SGAI',
                'playbackInitializationContext': 'ONLINE',
            }},
        }
        for attempt in range(2):
            token = self._ensure_session()
            r = self.session.post(PLAYBACK_URL, json=body, timeout=25, headers={
                'Accept': 'application/vnd.media-service+json',
                'Authorization': f'Bearer {token}',
                'x-dss-feature-filtering': 'true',
            })
            data = self._json(r)
            err = ((data.get('errors') or [{}])[0] or {}) if isinstance(data, dict) else {}
            code = err.get('code') or (err.get('extensions') or {}).get('code') or ''
            if r.status_code == 401 and attempt == 0:
                self._clear_expired_token()
                continue
            break
        if r.status_code in (401, 403) and _not_entitled(code):
            raise TVENotAuthorizedError(
                'Disney+: this Disney+ account is not entitled to this event (plan too low).')
        if not r.ok:
            raise RuntimeError(f'Disney+: playback refused (HTTP {r.status_code} {code})'.strip())
        stream = data.get('stream') or {}
        manifest_url = _pick_manifest(stream)
        if not manifest_url:
            message = err.get('message') or err.get('description') or ''
            raise RuntimeError(f'Disney+: playback returned no stream URL. {message}'.strip())
        rights_ctx = (stream.get('playbackRights') or {}).get('playbackRightsContext')
        streams[cache_key] = {
            'manifest_url': manifest_url,
            'rights_ctx': rights_ctx,
            'at': time.time(),
        }
        self._update_cache('disney_plus_streams', streams)
        logger.info('[disney_plus] resolved %s (%s)', event_key,
                    urlsplit(manifest_url).hostname or '-')
        return manifest_url

    @classmethod
    def get_license_url(cls, config: dict, channel_id: str | None = None) -> str | None:
        return cls.license_url

    @classmethod
    def prepare_license_request(cls, challenge: bytes, config: dict,
                                channel_id: str | None = None, **kwargs):
        token = config.get('access_token') or ''
        headers = {
            'User-Agent': UA,
            'x-bamsdk-client-id': CLIENT_ID,
            'x-bamsdk-platform': 'android/google/tv',
            'x-bamsdk-version': CLIENT_VERSION,
            'x-dss-edge-accept': 'vnd.dss.edge+json; version=2',
            'x-dss-feature-filtering': 'true',
            'Accept': 'application/octet-stream',
            'Content-Type': 'application/octet-stream',
            'Origin': SITE,
            'Referer': SITE + '/',
            'x-bamsdk-transaction-id': str(uuid.uuid4()),
        }
        if token:
            headers['Authorization'] = f'Bearer {token}'
        license_key = (channel_id or '').removeprefix(EVENT_CHANNEL_PREFIX)
        entry = (config.get('disney_plus_streams') or {}).get(license_key) or {}
        if entry.get('rights_ctx'):
            headers['x-playback-rights-authorization'] = entry['rights_ctx']
        return challenge, headers


def _not_entitled(code: str) -> bool:
    code = (code or '').lower()
    if any(word in code for word in ('geo', 'concurr', 'limit', 'region', 'location')):
        return False
    return any(word in code for word in (
        'entitle', 'not-entitled', 'subscription', 'package', 'access-denied', 'access.denied'))


def _pick_manifest(stream: dict) -> str | None:
    """Manifest URL from a BAM playback stream: linear airings use `slide`.

    Keep BAM's priority order but move the ftc CDN edge last: its certificate
    chain is missing on some Fire OS / Android TV devices (see espn.py).
    """
    sources = sorted((s for s in (stream.get('sources') or []) if isinstance(s, dict)),
                     key=lambda s: s.get('priority') or 99)
    urls = []
    for source in sources:
        entry = source.get('slide') or source.get('complete')
        if isinstance(entry, dict) and entry.get('url'):
            urls.append(entry['url'])
    urls.sort(key=lambda u: '-ftc-' in (urlsplit(u).hostname or ''))
    return urls[0] if urls else None


def _parse_stream_url(raw_url: str) -> tuple[str, str | None, str | None]:
    """(event key, channel id, deeplink id) from a stored disney-plus:// URL."""
    if not (raw_url or '').startswith(SCHEME):
        raise ValueError(f'Unsupported Disney+ stream URL: {raw_url}')
    path = raw_url[len(SCHEME):].split('?', 1)[0]
    parts = path.split('/')
    event_key = parts[0] if parts else ''
    channel_id = parts[1] if len(parts) > 1 and parts[1] else None
    if not event_key:
        raise ValueError(f'Unsupported Disney+ stream URL: {raw_url}')
    return event_key, channel_id, None
