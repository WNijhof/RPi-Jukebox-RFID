# RPi-Jukebox-RFID Version 3 - Eigen uitbreiding muziekbox
# Copyright (c) See file LICENSE in project root folder
"""
Connect the box to a Spotify account from the Web App (Settings -> Spotify)

The box needs three things, which belong to the person using the box:

* the Soloist API key: Spotify requires every Soloist user to generate their own
* a login on the Web API (Client ID + refresh token): lets the box tell Spotify what to play
* a Spotify Connect session in Soloist: the account the speaker itself plays with

The last two are separate logins and both have to be switched to change the account of the box.

Methods in ``plugs.SENSITIVE_METHODS`` receive secrets: their arguments stay out of the log.
Expected failures are returned as ``{'ok': False, 'reason': ...}``, which the Web App translates.
"""
import logging
import os
import re
import secrets
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

import requests

import jukebox.plugs as plugs

from . import webapi
from .webapi import SpotifyApiError, SpotifyNotAuthorized

logger = logging.getLogger('jb.spotify.setup')

SOLOIST_BINARY = Path.home() / '.local/lib/soloist/soloist'
SOLOIST_KEY_FILE = Path.home() / '.config/soloist/soloist.env'
SOLOIST_SERVICE = 'soloist.service'
#: Time to pick the box in the Spotify app. Soloist does not play during pairing
PAIR_TIMEOUT_SEC = 300
#: Nobody can pick the box in the Spotify app this fast, so an earlier exit is a crash of Soloist
PAIR_CRASH_SEC = 5

_CLIENT_ID_PATTERN = re.compile(r'^[A-Za-z0-9]{16,64}$')
# The key ends up in a systemd environment file: no whitespace, quotes, escapes or variables
_API_KEY_PATTERN = re.compile(r'^[^\s"\'\\$`#]{8,1024}$')


def _systemctl(*args) -> subprocess.CompletedProcess:
    return subprocess.run(['systemctl', '--user', *args], capture_output=True, text=True, timeout=60)


def _speaker_running() -> bool:
    """False if soloist.service is not running, e.g. because the Soloist build crashes"""
    try:
        return _systemctl('is-active', '--quiet', SOLOIST_SERVICE).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class SpotifySetup:
    """Account setup of the box, used by the Web App"""

    def __init__(self, ctrl):
        self.ctrl = ctrl
        self.api = ctrl.api
        self._lock = threading.RLock()
        self._login: Optional[dict] = None
        self._pair_thread: Optional[threading.Thread] = None
        self._pair_proc: Optional[subprocess.Popen] = None
        self._pair_cancelled = False
        self._pair_result: Optional[str] = None

    # -----------------------------------------------------------------------
    # Status
    # -----------------------------------------------------------------------

    @property
    def is_pairing(self) -> bool:
        return self._pair_thread is not None and self._pair_thread.is_alive()

    @staticmethod
    def _read_api_key() -> Optional[str]:
        try:
            for line in SOLOIST_KEY_FILE.read_text().splitlines():
                if line.startswith('SOLOIST_API_KEY='):
                    return line.split('=', 1)[1].strip() or None
        except OSError:
            pass
        return None

    @plugs.tag
    def get_status(self) -> dict:
        """State of the setup. Never contains the API key or tokens"""
        status = {'installed': SOLOIST_BINARY.exists(),
                  'api_key_set': self._read_api_key() is not None,
                  'client_id': self.api.client_id or '',
                  'authorized': self.api.is_authorized,
                  'device_name': self.ctrl.device_name,
                  'pairing': self.is_pairing,
                  'pair_result': self._pair_result,
                  'speaker_running': self.is_pairing or _speaker_running(),
                  'account': None,
                  'account_problem': None,
                  'speaker_found': False}
        if status['authorized']:
            try:
                me = self.api.me()
                status['account'] = me.get('display_name') or me.get('id')
                name = self.ctrl.device_name.lower()
                status['speaker_found'] = any(d.get('name', '').lower() == name for d in self.api.devices())
            except SpotifyApiError as e:
                # 403: this account is not on the User Management list of the Spotify app
                status['account_problem'] = 'not_allowed' if e.status == 403 else 'failed'
                logger.warning(f"Could not read the Spotify account: {e}")
            except (SpotifyNotAuthorized, requests.RequestException) as e:
                status['account_problem'] = 'failed'
                logger.warning(f"Could not read the Spotify account: {e}")
        return status

    # -----------------------------------------------------------------------
    # Soloist API key
    # -----------------------------------------------------------------------

    @plugs.tag
    def set_api_key(self, api_key: str) -> dict:
        """Store the Soloist API key (write only) and restart the speaker with it"""
        api_key = str(api_key).strip()
        if not _API_KEY_PATTERN.match(api_key):
            return {'ok': False, 'reason': 'invalid_key'}
        if self.is_pairing:
            return {'ok': False, 'reason': 'pairing'}
        SOLOIST_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = f"{SOLOIST_KEY_FILE}.tmp"
        fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(f"SOLOIST_API_KEY={api_key}\n")
        os.replace(tmp_file, SOLOIST_KEY_FILE)
        logger.info("Soloist API key changed, restarting the speaker")
        self.ctrl.release()
        ret = _systemctl('restart', SOLOIST_SERVICE)
        if ret.returncode != 0:
            logger.error(f"Could not restart {SOLOIST_SERVICE}: {ret.stderr}")
            return {'ok': False, 'reason': 'restart_failed'}
        self.ctrl.forget_device()
        return {'ok': True}

    # -----------------------------------------------------------------------
    # Web API login
    # -----------------------------------------------------------------------

    @plugs.tag
    def start_login(self, client_id: str) -> dict:
        """Prepare a login and return the Spotify address to open in the browser"""
        client_id = str(client_id).strip()
        if not _CLIENT_ID_PATTERN.match(client_id):
            return {'ok': False, 'reason': 'invalid_client_id'}
        verifier, challenge = webapi.make_pkce_pair()
        state = secrets.token_urlsafe(16)
        with self._lock:
            self._login = {'client_id': client_id, 'verifier': verifier, 'state': state}
        return {'ok': True, 'url': webapi.build_authorize_url(client_id, challenge, state)}

    @plugs.tag
    def finish_login(self, redirected_url: str) -> dict:
        """Finish the login with the address Spotify redirected the browser to"""
        with self._lock:
            login = self._login
        if login is None:
            return {'ok': False, 'reason': 'no_login'}
        try:
            code = webapi.code_from_redirect(str(redirected_url).strip(), login['state'])
        except webapi.RedirectError as e:
            return {'ok': False, 'reason': e.reason}
        try:
            token = webapi.exchange_code(login['client_id'], code, login['verifier'])
        except SpotifyApiError as e:
            logger.error(f"Spotify login failed: {e.status}")
            return {'ok': False, 'reason': 'exchange_failed'}
        except requests.RequestException:
            return {'ok': False, 'reason': 'network'}
        self.ctrl.release()
        webapi.save_token_file(self.api.token_file, login['client_id'], token)
        self.ctrl.forget_device()
        with self._lock:
            self._login = None
        logger.info("Spotify account of the box changed")
        return {'ok': True}

    # -----------------------------------------------------------------------
    # Soloist pairing
    # -----------------------------------------------------------------------

    @plugs.tag
    def start_pairing(self) -> dict:
        """Stop the speaker and wait for somebody to pick the box in the Spotify app"""
        api_key = self._read_api_key()
        if not SOLOIST_BINARY.exists():
            return {'ok': False, 'reason': 'not_installed'}
        if api_key is None:
            return {'ok': False, 'reason': 'no_api_key'}
        with self._lock:
            if not self.is_pairing:
                self._pair_cancelled = False
                self._pair_result = None
                self._pair_thread = threading.Thread(target=self._pair, args=(api_key,),
                                                     name='spotify.pair', daemon=True)
                self._pair_thread.start()
        return {'ok': True}

    @plugs.tag
    def cancel_pairing(self) -> dict:
        with self._lock:
            self._pair_cancelled = True
            if self._pair_proc is not None:
                self._pair_proc.terminate()
        return {'ok': True}

    def _pair(self, api_key: str):
        """Only one process can use the Soloist data directory, so the speaker is always stopped and started again"""
        result = 'failed'
        try:
            self.ctrl.release()
            _systemctl('stop', SOLOIST_SERVICE)
            with self._lock:
                if self._pair_cancelled:
                    result = 'cancelled'
                    return
                self._pair_proc = subprocess.Popen(
                    [str(SOLOIST_BINARY), '--pair', '--device-name', self.ctrl.device_name, '--api-key', api_key],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            started = time.monotonic()
            try:
                code = self._pair_proc.wait(timeout=PAIR_TIMEOUT_SEC)
                if code == 0:
                    result = 'ok'
                else:
                    # Stopping right away (or by a signal) means Soloist itself does not run,
                    # not that the pairing in the Spotify app went wrong
                    crashed = code < 0 or time.monotonic() - started < PAIR_CRASH_SEC
                    result = 'crashed' if crashed and not self._pair_cancelled else 'failed'
                    logger.error(f"Soloist --pair stopped with exit code {code}")
            except subprocess.TimeoutExpired:
                self._pair_proc.terminate()
                self._pair_proc.wait(timeout=10)
                result = 'timeout'
            if self._pair_cancelled:
                result = 'cancelled'
        except (OSError, subprocess.SubprocessError) as e:
            logger.error(f"Soloist pairing failed: {e.__class__.__name__}")
        finally:
            with self._lock:
                self._pair_proc = None
            logger.info(f"Soloist pairing finished: {result}")
            self._pair_result = result
            try:
                _systemctl('start', SOLOIST_SERVICE)
            finally:
                self.ctrl.forget_device()

    def exit(self):
        if self.is_pairing:
            self.cancel_pairing()
            self._pair_thread.join(timeout=10)
