"""A provider link must match the device expected by Tennis Channel playback."""
import pytest
from flask import Flask

from app import db
from app.models import Source, TVEAccount
from app.scrapers import tennis_site
from app.tve.link_login import _Tennis, TVEAuthError, TVENotAuthorizedError
from app.tve.status import tve_network_status


@pytest.fixture
def account():
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', TESTING=True)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        account = TVEAccount(provider_id='mvpd', display_name='TV', is_enabled=True, config={
            'tennis_mvpd_auth': {'mso_id': 'DTV', 'device_identifier': 'old', 'captured_at': 123},
        })
        db.session.add_all([account, Source(name='tennis_tve', display_name='Tennis')])
        db.session.commit()
        yield account


def status(account):
    return next(row for row in tve_network_status(account) if row['source'] == 'tennis_tve')


def test_relink(account, monkeypatch):
    row = status(account)
    assert row['needs_signin'] and not row['never_signed_in']
    assert not row['last_signed_in_at']
    link = _Tennis(account, 'DTV', None)
    monkeypatch.setattr(tennis_site, 'mvpd_start', lambda mso, device: 'https://example.test/login')
    url, ctx = link.start('Tennis Channel')
    assert url and ctx['site_device']
    monkeypatch.setattr(tennis_site, 'mvpd_status', lambda *_: ('authorized', '', {'session': 'test'}))
    assert link.save(ctx, link.poll(ctx)) == 'authorized'
    db.session.expire_all()
    saved = account.config['tennis_mvpd_auth']
    assert saved['site_device'] == ctx['site_device']
    assert 'device_identifier' not in saved
    assert not status(account)['needs_signin']
    assert status(account)['last_signed_in_at'] == saved['captured_at']


def test_no_legacy_fallback(account, monkeypatch):
    def failed(*args):
        raise TVEAuthError('no site link')

    monkeypatch.setattr(tennis_site, 'mvpd_start', failed)
    with pytest.raises(TVEAuthError, match='no site link'):
        _Tennis(account, 'DTV', None).start('Tennis Channel')


@pytest.mark.parametrize('state', ['denied', 'not_entitled'])
def test_failed_link_keeps_previous_record(account, monkeypatch, state):
    link = _Tennis(account, 'DTV', None)
    monkeypatch.setattr(tennis_site, 'mvpd_status', lambda *_: (state, '', {}))
    with pytest.raises(TVENotAuthorizedError):
        link.poll({'site_device': 'new'})
    assert account.config['tennis_mvpd_auth']['device_identifier'] == 'old'


@pytest.mark.parametrize('state', ['error', 'authorized'])
def test_wait_for_session_cookies(account, monkeypatch, state):
    link = _Tennis(account, 'DTV', None)
    monkeypatch.setattr(tennis_site, 'mvpd_status', lambda *_: (state, '', {}))
    assert link.poll({'site_device': 'new'}) is None


def test_no_prior_link(account):
    account.config = {}
    row = status(account)
    assert row['never_signed_in']
    assert not row['needs_signin']
