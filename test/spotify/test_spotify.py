# RPi-Jukebox-RFID Version 3 - Eigen uitbreiding muziekbox
# Copyright (c) See file LICENSE in project root folder
import os
import sys
import types
from unittest import mock

import pytest

# In case this is run locally from
sys.path.append(os.path.abspath('../../src/jukebox'))

# Avoid the ZeroMQ publisher and real timer threads
_publisher = mock.MagicMock()
sys.modules.setdefault('jukebox.publishing', types.SimpleNamespace(get_publisher=lambda: _publisher))

import jukebox.plugs  # noqa: E402
jukebox.plugs.ALLOW_DIRECT_IMPORTS = True
import jukebox.multitimer  # noqa: E402
import components.player  # noqa: E402
import components.spotify as spotify  # noqa: E402
from components.spotify.webapi import SpotifyApiError  # noqa: E402


class FakeApi:
    """Records the Web API calls instead of doing them"""

    def __init__(self):
        self.calls = []
        self.is_authorized = True
        self.fail_offset = False
        self.nothing_loaded = False
        # Like the real Spotify: accept a resume at a track that is not in the playlist, but play nothing
        self.playlists = {}
        self.state = None

    def devices(self):
        return [{'id': 'phone', 'name': 'Telefoon'}, {'id': 'box', 'name': 'Muziekbox'}]

    def playback_state(self):
        return self.state

    def play(self, device_id, context_uri=None, uris=None, offset_uri=None, position_ms=0):
        if offset_uri and self.fail_offset:
            raise SpotifyApiError(404, 'track not in context')
        if self.nothing_loaded and context_uri is None and uris is None:
            raise SpotifyApiError(403, 'Player command failed: Restriction violated')
        self.calls.append(('play', device_id, context_uri, uris, offset_uri, position_ms))
        if context_uri:
            tracks = self.playlists.get(context_uri, [])
            if offset_uri and offset_uri not in tracks:
                return  # state unchanged
            track = offset_uri or (tracks[0] if tracks else None)
            self.state = {'device': {'name': 'Muziekbox'}, 'context': {'uri': context_uri},
                          'item': {'uri': track, 'duration_ms': 200000} if track else None,
                          'is_playing': True, 'progress_ms': position_ms}

    def __getattr__(self, name):
        # pause, next, previous, shuffle, ...
        return lambda device_id, *args: self.calls.append((name, device_id, *args))


class FakeMpd:
    def __init__(self):
        self.calls = []

    def _record(self, name, *args):
        self.calls.append((name, *args))
        return name

    def play(self):
        return self._record('play')

    def pause(self, state=1):
        return self._record('pause', state)

    def toggle(self):
        return self._record('toggle')

    def next(self):
        return self._record('next')

    def prev(self):
        return self._record('prev')

    def stop(self):
        return self._record('stop')

    def rewind(self):
        return self._record('rewind')

    def replay(self):
        return self._record('replay')

    def replay_if_stopped(self):
        return self._record('replay_if_stopped')

    def seek(self, new_time):
        return self._record('seek', new_time)

    def shuffle(self, option='toggle'):
        return self._record('shuffle', option)

    def repeat(self, option='toggle'):
        return self._record('repeat', option)

    def playerstatus(self):
        return {'state': 'stop'}

    def get_single_coverart(self, song_url):
        return self._record('cover', song_url)

    def play_card(self, folder, recursive=False):
        return self._record('play_card', folder)

    def play_folder(self, folder, recursive=False):
        return self._record('play_folder', folder)

    def play_album(self, albumartist, album):
        return self._record('play_album', albumartist, album)

    def play_single(self, song_url):
        return self._record('play_single', song_url)

    def resume(self):
        return self._record('resume')


@pytest.fixture
def ctrl(tmp_path):
    cfg = spotify.cfg
    cfg.setn('spotify', 'resume_file', value=str(tmp_path / 'resume.json'))
    cfg.setn('spotify', 'token_file', value=str(tmp_path / 'token.json'))
    with mock.patch.object(jukebox.multitimer, 'GenericEndlessTimerClass'):
        c = spotify.SpotifyCtrl()
    c._resume = {}
    c.api = FakeApi()
    mpd = FakeMpd()
    c.route_player_controls(mpd)
    yield c, mpd
    components.player.set_external_source_active(False)


@pytest.mark.parametrize('link, uri', [
    ('https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc123', 'spotify:playlist:37i9dQZF1DXcBWIGoYBM5M'),
    ('https://open.spotify.com/intl-nl/album/1A2GTWGtFfWp7KSQTwWOyo', 'spotify:album:1A2GTWGtFfWp7KSQTwWOyo'),
    ('  spotify:track:4uLU6hMCjMI75M1A2tKUQC ', 'spotify:track:4uLU6hMCjMI75M1A2tKUQC'),
    ('https://open.spotify.com/show/5CfCWKI5pZ28U0uOzXkDHe', 'spotify:show:5CfCWKI5pZ28U0uOzXkDHe'),
])
def test_normalize_uri(link, uri):
    assert spotify.normalize_uri(link) == uri


def test_normalize_uri_rejects_other_links():
    with pytest.raises(ValueError):
        spotify.normalize_uri('https://www.youtube.com/watch?v=123')


def test_controls_go_to_mpd_while_spotify_inactive(ctrl):
    c, mpd = ctrl
    assert mpd.toggle() == 'toggle'
    assert mpd.next() == 'next'
    assert c.api.calls == []
    # Routed methods stay callable through the plugs interface
    assert mpd.toggle.plugs_callable is True


def test_card_takes_over_and_routes_controls(ctrl):
    c, mpd = ctrl
    c.play_card('https://open.spotify.com/playlist/abc', 'Kinderliedjes')

    assert c.is_active
    assert components.player.is_external_source_active()
    assert ('pause', 1) in mpd.calls  # MPD is silenced
    assert c.api.calls[0] == ('play', 'box', 'spotify:playlist:abc', None, None, 0)
    assert ('shuffle', 'box', False) in c.api.calls

    mpd.calls.clear()
    mpd.toggle()  # playing -> pause
    mpd.next()
    assert ('pause', 'box') in c.api.calls
    assert ('next', 'box') in c.api.calls
    assert mpd.calls == []


def test_playlist_starts_again_at_the_end(ctrl):
    c, _ = ctrl
    c.play_card('spotify:playlist:p1')
    assert ('repeat', 'box', 'context') in c.api.calls
    c.api.calls.clear()
    c.play_card('spotify:track:t1')  # a single track plays once
    assert ('repeat', 'box', 'off') in c.api.calls


def test_repeat_can_be_switched_off(ctrl):
    c, _ = ctrl
    c.default_repeat = 'off'
    c.play_card('spotify:album:a1')
    assert ('repeat', 'box', 'off') in c.api.calls


def test_local_content_releases_spotify(ctrl):
    c, mpd = ctrl
    c.play_card('spotify:album:xyz')
    mpd.play_folder('Nijntje')

    assert not c.is_active
    assert not components.player.is_external_source_active()
    assert ('pause', 'box') in c.api.calls
    assert ('play_folder', 'Nijntje') in mpd.calls


def test_track_is_played_as_single_item(ctrl):
    c, _ = ctrl
    c.play_card('spotify:track:t1')
    assert c.api.calls[0] == ('play', 'box', None, ['spotify:track:t1'], None, 0)


@pytest.fixture
def playlists(ctrl, monkeypatch):
    c, _ = ctrl
    monkeypatch.setattr(spotify, 'RESUME_CHECK_INTERVAL_SEC', 0)
    c.api.playlists = {'spotify:playlist:p1': ['spotify:track:a1', 'spotify:track:a7'],
                       'spotify:playlist:p2': ['spotify:track:b1'],
                       'spotify:playlist:p3': ['spotify:track:c1']}
    return c


def test_resume_where_left(playlists):
    c = playlists
    c.play_card('spotify:playlist:p1')
    c._apply_state({'context': {'uri': 'spotify:playlist:p1'}, 'is_playing': False, 'progress_ms': 61000,
                    'item': {'uri': 'spotify:track:a7', 'duration_ms': 200000}})
    c.play_card('spotify:playlist:p2')  # saves position of p1
    c.api.calls.clear()

    c.play_card('spotify:playlist:p1')
    assert c.api.calls[0] == ('play', 'box', 'spotify:playlist:p1', None, 'spotify:track:a7', 61000)
    assert len([call for call in c.api.calls if call[0] == 'play']) == 1


def test_quick_cards_do_not_save_the_track_of_another_playlist(playlists):
    """2026-11-04: only one of three playlists played, all had the track of that one saved"""
    c = playlists
    c.play_card('spotify:playlist:p1')
    c._apply_state(c.api.playback_state())  # Spotify reports a1 in p1
    c.play_card('spotify:playlist:p2')
    # Next card before Spotify reported p2: the item is still a1 of p1
    c.play_card('spotify:playlist:p3')
    assert 'spotify:playlist:p2' not in c._resume
    assert c._resume['spotify:playlist:p1']['uri'] == 'spotify:track:a1'


def test_saved_track_that_spotify_does_not_play_is_forgotten(playlists):
    c = playlists
    c._resume['spotify:playlist:p2'] = {'uri': 'spotify:track:a1', 'position_ms': 93000}
    c.play_card('spotify:playlist:p2')
    plays = [call for call in c.api.calls if call[0] == 'play']
    assert plays == [('play', 'box', 'spotify:playlist:p2', None, 'spotify:track:a1', 93000),
                     ('play', 'box', 'spotify:playlist:p2', None, None, 0)]
    assert 'spotify:playlist:p2' not in c._resume


def test_resume_falls_back_to_start(ctrl):
    c, _ = ctrl
    c._resume['spotify:playlist:p1'] = {'uri': 'spotify:track:gone', 'position_ms': 5000}
    c.api.fail_offset = True
    c.play_card('spotify:playlist:p1')
    assert c.api.calls[0] == ('play', 'box', 'spotify:playlist:p1', None, None, 0)
    assert 'spotify:playlist:p1' not in c._resume


def test_second_swipe_continues_when_paused(ctrl):
    c, _ = ctrl
    c.play_card('spotify:playlist:p1')
    c.is_playing = False
    c.api.calls.clear()

    c.play_card('spotify:playlist:p1')
    assert c.api.calls == [('play', 'box', None, None, None, 0)]

    c.api.calls.clear()
    c.play_card('spotify:playlist:p1')  # already playing: nothing happens
    assert c.api.calls == []


def test_second_swipe_starts_again_when_spotify_stopped(ctrl):
    c, _ = ctrl
    c.play_card('spotify:playlist:p1')
    c.is_playing = False
    c.api.nothing_loaded = True  # Spotify stopped in the meantime: resume is refused
    c.api.calls.clear()

    c.play_card('spotify:playlist:p1')
    assert ('play', 'box', 'spotify:playlist:p1', None, None, 0) in c.api.calls


def test_pause_when_already_stopped_is_no_error(ctrl):
    c, _ = ctrl
    c.play_card('spotify:playlist:p1')

    def refuse(device_id):
        raise SpotifyApiError(403, 'Player command failed: Restriction violated')
    c.api.pause = refuse
    c.pause()
    assert not c.is_playing


def test_playerstatus_has_mpd_format(ctrl):
    c, mpd = ctrl
    c.play_card('spotify:playlist:p1')
    c.item = {'id': 't1', 'uri': 'spotify:track:t1', 'name': 'Hoedje van papier', 'duration_ms': 90000,
              'artists': [{'name': 'Kinderkoor'}], 'album': {'name': 'Liedjes'}}
    status = mpd.playerstatus()  # routed through Spotify
    assert status['state'] == 'play'
    assert status['title'] == 'Hoedje van papier'
    assert status['artist'] == 'Kinderkoor'
    assert status['file'] == 'spotify:track:t1'
    assert status['duration'] == '90.000'


@pytest.fixture
def lost_speaker(ctrl, monkeypatch):
    """Soloist lost its session: the box is gone from the account until soloist.service restarts"""
    c, mpd = ctrl
    speaker = {'visible': False}
    c.api.devices = lambda: ([{'id': 'box', 'name': 'Muziekbox'}] if speaker['visible']
                             else [{'id': 'laptop', 'name': 'Web Player (Chrome)'}])
    systemctl = []

    def fake_systemctl(*args):
        systemctl.append(args)
        if args[0] == 'restart':
            speaker['visible'] = True
        return mock.Mock(returncode=0, stderr='')
    monkeypatch.setattr(spotify, '_systemctl', fake_systemctl)
    monkeypatch.setattr(spotify, 'SPEAKER_WAIT_INTERVAL_SEC', 0)
    return c, speaker, systemctl


def test_card_restarts_a_lost_speaker(lost_speaker):
    c, _, systemctl = lost_speaker
    c.play_card('spotify:playlist:p1')
    assert systemctl == [('restart', 'soloist.service')]
    assert c.api.calls[0] == ('play', 'box', 'spotify:playlist:p1', None, None, 0)


def test_speaker_is_restarted_at_most_once_a_minute(lost_speaker):
    c, speaker, systemctl = lost_speaker
    c.play_card('spotify:playlist:p1')
    speaker['visible'] = False
    c._device_id = None
    with pytest.raises(SpotifyApiError, match='not found'):
        c.play_card('spotify:playlist:p2')
    assert len(systemctl) == 1


def test_speaker_is_not_restarted_while_pairing(lost_speaker):
    c, _, systemctl = lost_speaker
    c.is_pairing = lambda: True
    with pytest.raises(SpotifyApiError, match='not found'):
        c.play_card('spotify:playlist:p1')
    assert systemctl == []


def test_speaker_comes_back_after_playback_moved_away(lost_speaker, monkeypatch):
    c, speaker, systemctl = lost_speaker
    speaker['visible'] = True
    c.play_card('spotify:playlist:p1')
    # The laptop starts playing; Soloist loses its session
    speaker['visible'] = False
    c.api.state = {'device': {'name': 'Web Player (Chrome)'}, 'is_playing': True}
    monkeypatch.setattr(spotify, 'SPEAKER_CHECK_DELAY_SEC', 0)
    for _ in range(2):
        c._last_poll = 0.0
        c._status_tick()
    assert not c.is_active
    c._status_tick()
    assert systemctl == [('restart', 'soloist.service')]
    assert speaker['visible']


def test_token_file_changed_on_disk_is_reloaded(tmp_path):
    from components.spotify import webapi
    token_file = str(tmp_path / 'token.json')
    webapi.save_token_file(token_file, 'oude-app', {'refresh_token': 'oud', 'access_token': 'a', 'expires_in': 3600})
    api = webapi.SpotifyWebApi(token_file)
    assert api._client_id == 'oude-app'

    # A new login (setup_spotify.sh auth) replaces the file while the Jukebox is running
    webapi.save_token_file(token_file, 'nieuwe-app', {'refresh_token': 'nieuw', 'access_token': 'b', 'expires_in': 3600})
    os.utime(token_file, (1, 1))
    assert api._token() == 'b'
    assert api._client_id == 'nieuwe-app'
    assert api.is_authorized


def test_token_file_appearing_after_start_is_picked_up(tmp_path):
    from components.spotify import webapi
    token_file = str(tmp_path / 'token.json')
    api = webapi.SpotifyWebApi(token_file)
    assert not api.is_authorized

    webapi.save_token_file(token_file, 'app', {'refresh_token': 'r', 'access_token': 'a', 'expires_in': 3600})
    assert api.is_authorized
