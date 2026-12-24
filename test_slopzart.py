import contextlib
import io
import json
import unittest
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import slopzart
from slopzart import Result, Track


class Matching(unittest.TestCase):
    song = Track("neon_example", "Paper Lanterns | NX", 225)
    hit = {"title": "Paper Lanterns | NX", "channel": "neon and 2 more", "duration": 225}

    def test_accepts_real_song(self):
        self.assertIs(slopzart.best_match([self.hit], self.song), self.hit)

    def test_rejects_other_artist_length_or_title(self):
        for change in ({"channel": "somebody"}, {"duration": 300}, {"title": "Other"}):
            self.assertIsNone(slopzart.best_match([{**self.hit, **change}], self.song), change)

    def test_needs_artist(self):
        self.assertIsNone(slopzart.best_match([self.hit], Track("", "Paper Lanterns")))


class Parsing(unittest.TestCase):
    def test_artist_title(self):
        self.assertEqual(slopzart.from_target("Some Artist - Blue Hour").title, "Blue Hour")

    def test_garbage_is_rejected(self):
        with self.assertRaises(ValueError):
            slopzart.from_target("nonsense")

    def test_spotify_meta(self):
        page = ('<meta property="og:title" content="A &amp; B"/>'
                '<meta name="music:duration" content="225"/>'
                '<meta name="music:musician_description" content="x"/>')
        self.assertEqual(slopzart.spotify_meta(page), ("x", "A & B", 225.0))

    def test_cast_ignores_bad_id_and_paused(self):
        media = SimpleNamespace(player_is_playing=True, duration=200, content_id="x; rm",
                                title="t\x1b[2J", artist="a")
        track = slopzart.cast_track("YouTube Music", media, "Kitchen")
        self.assertIsNone(track.url)
        self.assertEqual(track.title, "t[2J")
        media.player_is_playing = False
        self.assertIsNone(slopzart.cast_track("Spotify", media, "Kitchen"))

    def test_mpris_skips_long_videos(self):
        meta = {"xesam:title": {"data": "t"}, "mpris:length": {"data": 3_330_000_000}}
        self.assertIsNone(slopzart.mpris_track(meta, "chromium"))


class Platforms(unittest.TestCase):
    def test_windows_media_sessions(self):
        out = ('[null,{"artist":"a","title":"t\\u001b","seconds":200,"app":"Spotify.exe"},'
               '{"artist":"a","title":"long video","seconds":3000,"app":"msedge"}]')
        with mock.patch.object(slopzart, "powershell", return_value=out):
            self.assertEqual(slopzart.windows_tracks(), [Track("a", "t", 200, origin="Spotify.exe")])

    def test_broken_source_is_reported_once(self):
        err = io.StringIO()
        slopzart._warned.clear()
        with mock.patch.object(slopzart, "powershell", side_effect=OSError), contextlib.redirect_stderr(err):
            slopzart.windows_tracks()
            slopzart.windows_tracks()
        self.assertEqual(err.getvalue().count("cannot read"), 1)

    def test_mac_durations(self):
        self.assertEqual(slopzart.mac_track("Spotify", "a\tb\t225000\n").duration, 225)
        self.assertEqual(slopzart.mac_track("Music", "a\tb\t225,5\n").duration, 225.5)
        self.assertIsNone(slopzart.mac_track("Music", "\n"))

    def test_popup_passes_text_as_data(self):
        evil = '"; do shell script "x'
        for platform in ("darwin", "win32"):
            with mock.patch.object(slopzart.sys, "platform", platform), \
                 mock.patch.object(slopzart.subprocess, "run") as run:
                slopzart.popup("t", evil)
            command = run.call_args.args[0]
            code = command[2] if platform == "darwin" else command[-1]
            self.assertNotIn(evil, code)


class Popup(unittest.TestCase):
    def test_windows_popup_points_at_shipped_icons(self):
        with mock.patch.object(slopzart.sys, "platform", "win32"), \
             mock.patch.object(slopzart, "powershell") as powershell:
            slopzart.popup("title", "body")
        icons = Path(powershell.call_args.kwargs["SLOPZART_ICONS"])
        for colour in ("black", "white"):
            self.assertTrue((icons / f"icon-{colour}.png").is_file(), colour)

    def test_linux_popup_passes_shipped_icon(self):
        with mock.patch.object(slopzart.sys, "platform", "linux"), \
             mock.patch.object(slopzart.shutil, "which", return_value="notify-send"), \
             mock.patch.object(slopzart.subprocess, "run") as run:
            slopzart.popup("title", "body")
        icon = next(a for a in run.call_args.args[0] if a.startswith("--icon="))
        self.assertTrue(Path(icon.removeprefix("--icon=")).is_file())


class CastPolling(unittest.TestCase):
    def poll(self, namespaces):
        cast = mock.Mock(status=SimpleNamespace(app_id="E8C28D3C", display_name="x", namespaces=namespaces))
        cast.media_controller.status = SimpleNamespace(player_is_playing=False, duration=None)
        casts = slopzart.Casts.__new__(slopzart.Casts)
        casts.devices = {"id": cast}
        with mock.patch.object(slopzart.time, "sleep"):
            casts.tracks()
        cast.media_controller.update_status.assert_not_called()  # may launch an app
        return cast.media_controller.send_message_nocheck.called

    def test_idle_device_is_left_alone(self):
        self.assertFalse(self.poll(["urn:x-cast:com.google.cast.debugoverlay"]))

    def test_player_is_asked(self):
        self.assertTrue(self.poll([slopzart.CAST_MEDIA]))


class Research(unittest.TestCase):
    def test_lead_artist(self):
        for name, lead in (("A, B und C", "A"), ("REDROOM und Dr.Sound", "REDROOM"), ("A & B", "A"),
                           ("A feat. B", "A")):
            self.assertEqual(slopzart.artist_names(name), [name, lead])
        for name in ("Bukovskis", "Andy Lund", "Tyler,The Creator"):
            self.assertEqual(slopzart.artist_names(name), [name])

    def test_releases_fall_back_to_lead_artist(self):
        song = {"artistName": "A", "artistId": 1, "trackName": "t", "releaseDate": "2026-01-01T00:00:00Z"}
        pages = [json.dumps({"results": r}) for r in ([], [song])]
        with mock.patch.object(slopzart, "fetch", side_effect=pages):
            self.assertTrue(slopzart.releases("A und B", "t")[0].startswith("A: 1 tracks"))

    def test_one_broken_tiktok_page_keeps_the_others(self):
        lister = mock.MagicMock()
        lister.__enter__.return_value.extract_info.return_value = {"entries": [{"id": "1"}, {"id": "2"}]}
        with mock.patch.object(slopzart, "ydl", return_value=lister), \
             mock.patch.object(slopzart, "fetch", side_effect=[IncompleteRead(b""), '"IsAigc":true']):
            text, flag = slopzart.tiktok("somebody")
        self.assertIn("1 videos", text)
        self.assertTrue(flag)


class Verdict(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(slopzart.verdict(0.9, True, 0.5), "AI likely")
        self.assertIn("audio only", slopzart.verdict(0.9, False, 0.5))
        self.assertIn("context only", slopzart.verdict(0.1, True, 0.5))
        self.assertEqual(slopzart.verdict(0.1, False, 0.5), "no AI signs")

    def test_mass(self):
        rows = [(f"2026-0{m}-{d:02}", f"t{m}{d}") for m in (6, 7) for d in range(1, 21)]
        self.assertEqual(slopzart.mass_stats(rows + rows)[0], 40)
        self.assertTrue(slopzart.mass_stats(rows)[4])
        slow = [(f"20{y}-01-01", f"t{y}{i}") for y in range(18, 23) for i in range(6)]
        self.assertFalse(slopzart.mass_stats(slow)[4])


class Alarm(unittest.TestCase):
    def run_emit(self, alarm):
        out = io.StringIO()
        args = SimpleNamespace(alarm=True, json=False)
        with contextlib.redirect_stdout(out), mock.patch.object(slopzart, "notify") as notify:
            slopzart.emit(Result("a - b", "x", 0.9 if alarm else 0.1, "v", alarm), args)
        return out.getvalue(), notify.called

    def test_silent_without_ai(self):
        self.assertEqual(self.run_emit(False), ("", False))

    def test_speaks_up_on_ai(self):
        out, notified = self.run_emit(True)
        self.assertIn("a - b", out)
        self.assertTrue(notified)

    def test_watch_rejects_targets(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            slopzart.parse_args(["--watch", "x - y"])


class Replay(unittest.TestCase):
    ai, human = Track("a", "ai", 100), Track("b", "human", 100)

    def reported(self, polls, once=False):
        args = SimpleNamespace(alarm=True, json=False, threshold=0.5, interval=15, once=once, skip=False)
        analyse = mock.Mock(side_effect=lambda t, *a: Result(t.label, "x", 0.9, "v", t.title == "ai"))
        with mock.patch.object(slopzart, "playing", side_effect=[*polls, KeyboardInterrupt]), \
             mock.patch.object(slopzart, "analyse", analyse), mock.patch.object(slopzart, "notify") as notify, \
             mock.patch.object(slopzart.time, "sleep"), contextlib.redirect_stdout(io.StringIO()), \
             self.assertRaises(KeyboardInterrupt):
            slopzart.monitor(args, mock.Mock(), None)
        return notify.call_count, analyse.call_count

    def test_running_song_alerts_once(self):
        self.assertEqual(self.reported([[self.ai]] * 4), (1, 1))

    def test_alerts_again_after_another_song_without_scoring_again(self):
        a, h = [self.ai], [self.human]
        self.assertEqual(self.reported([a, h, h, a]), (2, 2))

    def test_alerts_again_after_a_pause(self):
        self.assertEqual(self.reported([[self.ai], [], [], [self.ai]]), (2, 1))

    def test_one_missed_poll_is_no_restart(self):
        self.assertEqual(self.reported([[self.ai], [], [self.ai]]), (1, 1))

    def test_once(self):
        self.assertEqual(self.reported([[self.ai], [], [], [self.ai]], once=True), (1, 1))


class Skip(unittest.TestCase):
    def skipped(self, polls, once=False):
        skip = mock.Mock()
        songs = {name: Track("a", name, 100, skip=skip if name == "ai" else None) for name in ("ai", "human")}
        args = SimpleNamespace(alarm=True, json=False, threshold=0.5, interval=15, once=once, skip=True)
        analyse = lambda t, *a: Result(t.label, "x", 0.9, "v", t.title == "ai")
        with mock.patch.object(slopzart, "playing", side_effect=[*([songs[n] for n in p] for p in polls),
                                                                 KeyboardInterrupt]), \
             mock.patch.object(slopzart, "analyse", analyse), mock.patch.object(slopzart, "notify"), \
             mock.patch.object(slopzart.time, "sleep"), contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            slopzart.monitor(args, mock.Mock(), None)
        return skip.call_count

    # every new or restarted AI song is looked up a second time right before skipping it
    def test_skips_ai_song(self):
        self.assertEqual(self.skipped([["ai"], ["ai"]]), 1)

    def test_leaves_human_song_alone(self):
        self.assertEqual(self.skipped([["human"]]), 0)

    def test_never_skips_the_song_that_followed_while_scoring(self):
        self.assertEqual(self.skipped([["ai"], ["human"]]), 0)

    def test_skips_a_replay_even_with_once(self):
        self.assertEqual(self.skipped([["ai"], ["ai"], [], [], ["ai"], ["ai"]], once=True), 2)

    def test_local_player_gets_next(self):
        answers = {"list": [{"name": "org.mpris.MediaPlayer2.demo"}], "PlaybackStatus": {"data": "Playing"},
                   "Metadata": {"data": {"xesam:title": {"data": "Song"}}}}
        with mock.patch.object(slopzart.shutil, "which", return_value="busctl"), \
             mock.patch.object(slopzart, "busctl", side_effect=lambda *a: answers[a[-1]]), \
             mock.patch.object(slopzart.subprocess, "run") as run:
            track, = slopzart.mpris_tracks()
            track.skip()
        self.assertEqual(run.call_args.args[0][-1], "Next")


if __name__ == "__main__":
    unittest.main()
