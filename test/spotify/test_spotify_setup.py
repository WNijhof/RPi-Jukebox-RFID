# RPi-Jukebox-RFID Version 3 - Eigen uitbreiding muziekbox
# Copyright (c) See file LICENSE in project root folder
import json
import logging
import os
import stat
import subprocess
import sys
import types
from unittest import mock

import pytest

# In case this is run locally from
sys.path.append(os.path.abspath('../../src/jukebox'))

sys.modules.setdefault('jukebox.publishing', types.SimpleNamespace(get_publisher=mock.MagicMock))

import jukebox.plugs  # noqa: E402
jukebox.plugs.ALLOW_DIRECT_IMPORTS = True
from components.spotify import setup, webapi  # noqa: E402
from components.spotify.webapi import SpotifyApiError  # noqa: E402

CLIENT_ID = 'a' * 32
API_KEY = 'geheime-sleutel-1234'


class FakeCtrl:
    device_name = 'Muziekbox'

    def __init__(self, token_file):
        self.api = webapi.SpotifyWebApi(str(token_file))
        self.calls = []

    def release(self):
        self.calls.append('release')

    def forget_device(self):
        self.calls.append('forget_device')


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, 'SOLOIST_KEY_FILE', tmp_path / 'soloist' / 'soloist.env')
    binary = tmp_path / 'soloist-bin'
    binary.write_text('')
    monkeypatch.setattr(setup, 'SOLOIST_BINARY', binary)
    return tmp_path


@pytest.fixture
def systemctl(monkeypatch):
    calls = []

    def fake(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, '', '')

    monkeypatch.setattr(setup, '_systemctl', fake)
    return calls


@pytest.fixture
def box(paths):
    return setup.SpotifySetup(FakeCtrl(paths / 'token.json'))


def wait_for_pairing(box):
    box._pair_thread.join(timeout=5)
    assert not box.is_pairing


def test_api_key_is_stored_private_and_restarts_speaker(box, paths, systemctl):
    assert box.set_api_key(f"  {API_KEY}\n") == {'ok': True}
    key_file = setup.SOLOIST_KEY_FILE
    assert key_file.read_text() == f"SOLOIST_API_KEY={API_KEY}\n"
    if os.name == 'posix':
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert ('restart', 'soloist.service') in systemctl
    assert box.ctrl.calls == ['release', 'forget_device']


@pytest.mark.parametrize('bad', ['', 'kort', 'met spatie erin', 'regel1\nSOME_VAR=x', 'a"bcdefghij', '$(reboot)aa'])
def test_api_key_that_could_break_the_env_file_is_refused(box, systemctl, bad):
    assert box.set_api_key(bad) == {'ok': False, 'reason': 'invalid_key'}
    assert not setup.SOLOIST_KEY_FILE.exists()
    assert systemctl == []


def test_status_never_contains_the_api_key(box, systemctl):
    box.set_api_key(API_KEY)
    status = box.get_status()
    assert status['api_key_set'] is True
    assert API_KEY not in json.dumps(status)


def test_login_stores_the_new_account(box, paths, monkeypatch):
    monkeypatch.setattr(webapi, 'exchange_code', lambda client_id, code, verifier: {
        'refresh_token': 'r', 'access_token': 'a', 'expires_in': 3600})
    started = box.start_login(CLIENT_ID)
    state = webapi.urllib.parse.parse_qs(webapi.urllib.parse.urlparse(started['url']).query)['state'][0]

    assert box.finish_login(f"http://127.0.0.1:8888/callback?code=abc&state={state}") == {'ok': True}
    assert json.loads((paths / 'token.json').read_text())['client_id'] == CLIENT_ID
    assert box.api.client_id == CLIENT_ID
    assert box.ctrl.calls == ['release', 'forget_device']
    # The login is used up
    assert box.finish_login('whatever') == {'ok': False, 'reason': 'no_login'}


@pytest.mark.parametrize('url, reason', [
    ('http://127.0.0.1:8888/callback?code=abc&state=verkeerd', 'state'),
    ('http://127.0.0.1:8888/callback?error=access_denied', 'denied'),
    ('zomaar tekst', 'state'),
])
def test_wrong_address_keeps_the_current_account(box, paths, url, reason):
    box.start_login(CLIENT_ID)
    assert box.finish_login(url) == {'ok': False, 'reason': reason}
    assert not (paths / 'token.json').exists()


def test_refused_login_keeps_the_current_account(box, paths, monkeypatch):
    def refuse(*args):
        raise SpotifyApiError(400, 'invalid_grant')

    monkeypatch.setattr(webapi, 'exchange_code', refuse)
    url = box.start_login(CLIENT_ID)['url']
    state = webapi.urllib.parse.parse_qs(webapi.urllib.parse.urlparse(url).query)['state'][0]
    assert box.finish_login(f"http://x/?code=abc&state={state}") == {'ok': False, 'reason': 'exchange_failed'}
    assert not (paths / 'token.json').exists()


def test_invalid_client_id(box):
    assert box.start_login('geen id!') == {'ok': False, 'reason': 'invalid_client_id'}


def test_account_not_on_user_management_list_is_reported(box, paths):
    webapi.save_token_file(str(paths / 'token.json'), CLIENT_ID, {'refresh_token': 'r', 'access_token': 'a',
                                                                 'expires_in': 3600})

    def forbidden():
        raise SpotifyApiError(403, 'user not registered')

    box.api.me = forbidden
    status = box.get_status()
    assert status['authorized'] is True
    assert status['account_problem'] == 'not_allowed'


def test_status_shows_account_and_speaker(box, paths):
    webapi.save_token_file(str(paths / 'token.json'), CLIENT_ID, {'refresh_token': 'r', 'access_token': 'a',
                                                                 'expires_in': 3600})
    box.api.me = lambda: {'id': 'account-id', 'display_name': None}
    box.api.devices = lambda: [{'name': 'muziekbox'}]
    status = box.get_status()
    assert status['account'] == 'account-id'
    assert status['speaker_found'] is True


def test_pairing_needs_installation_and_key(box, paths, systemctl):
    assert box.start_pairing() == {'ok': False, 'reason': 'no_api_key'}
    setup.SOLOIST_BINARY.unlink()
    assert box.start_pairing() == {'ok': False, 'reason': 'not_installed'}
    assert systemctl == []


class FakeProc:
    def __init__(self, code=0, hang=False):
        self.code, self.hang, self.terminated = code, hang, False

    def wait(self, timeout=None):
        if self.hang and not self.terminated:
            raise subprocess.TimeoutExpired('soloist', timeout)
        return self.code

    def terminate(self):
        self.terminated = True


@pytest.mark.parametrize('proc, crash_sec, result', [
    (FakeProc(0), 5, 'ok'),
    (FakeProc(1), 0, 'failed'),
    # Stopping right away or by a signal: Soloist itself is broken (2026-11-03: half downloaded build)
    (FakeProc(1), 5, 'crashed'),
    (FakeProc(-11), 0, 'crashed'),
    (FakeProc(hang=True), 5, 'timeout')])
def test_speaker_always_comes_back_after_pairing(box, systemctl, monkeypatch, proc, crash_sec, result):
    monkeypatch.setattr(setup, 'PAIR_CRASH_SEC', crash_sec)
    box.set_api_key(API_KEY)
    systemctl.clear()
    started = []
    monkeypatch.setattr(setup.subprocess, 'Popen', lambda cmd, **kw: started.append(cmd) or proc)

    assert box.start_pairing() == {'ok': True}
    wait_for_pairing(box)

    assert systemctl == [('stop', 'soloist.service'), ('start', 'soloist.service')]
    assert started[0][1:4] == ['--pair', '--device-name', 'Muziekbox']
    assert box.get_status()['pair_result'] == result


def test_speaker_comes_back_when_soloist_cannot_start(box, systemctl, monkeypatch):
    box.set_api_key(API_KEY)
    systemctl.clear()

    def broken(cmd, **kw):
        raise OSError('exec format error')

    monkeypatch.setattr(setup.subprocess, 'Popen', broken)
    box.start_pairing()
    wait_for_pairing(box)
    assert systemctl[-1] == ('start', 'soloist.service')
    assert box.get_status()['pair_result'] == 'failed'


@pytest.mark.parametrize('active, running', [(0, True), (3, False)])
def test_status_shows_whether_the_speaker_runs(box, monkeypatch, active, running):
    calls = []

    def fake(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, active, '', '')

    monkeypatch.setattr(setup, '_systemctl', fake)
    assert box.get_status()['speaker_running'] is running
    assert calls == [('is-active', '--quiet', 'soloist.service')]


def test_secrets_stay_out_of_the_log(caplog, monkeypatch):
    received = []
    monkeypatch.setattr(jukebox.plugs, 'dereference',
                        lambda *a, args=None, kwargs=None: (lambda api_key: received.append(api_key), (), kwargs))
    with caplog.at_level(logging.DEBUG, logger='jb.plugin.call'):
        jukebox.plugs.call('testpkg', 'testplug', 'set_api_key', kwargs={'api_key': API_KEY})
    assert 'testpkg.testplug.set_api_key' in caplog.text
    assert API_KEY not in caplog.text
    # The call itself still gets the secret
    assert received == [API_KEY]


def test_secrets_stay_out_of_the_rpc_log():
    from jukebox.rpc import server
    request = {'package': 'spotify', 'plugin': 'setup', 'method': 'set_api_key', 'kwargs': {'api_key': API_KEY}}
    assert API_KEY not in str(server._loggable(request))
    request['method'] = 'finish_login'
    assert API_KEY not in str(server._loggable(request))
    other = {'package': 'volume', 'method': 'set_volume', 'kwargs': {'volume': 3}}
    assert server._loggable(other) == other
