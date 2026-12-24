"""slopzart - tell whether the music you are playing is AI-generated.

Nothing is stored: audio is downloaded to a temporary directory and deleted
after scoring, results go to stdout.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import wave
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from functools import partial
from http.client import HTTPException
from importlib.metadata import version
from pathlib import Path
from urllib.parse import unquote, urlencode, urlparse, parse_qs
from urllib.request import Request, urlopen

MODEL = Path(__file__).with_name("model.onnx")
CAST_MEDIA = "urn:x-cast:com.google.cast.media"
MAX_SECONDS = 900  # longer items are podcasts, mixes or videos, not songs
EXIT_CLEAN, EXIT_AI, EXIT_ERROR = 0, 1, 2
log = logging.getLogger("slopzart")


@dataclass(frozen=True)
class Track:
    artist: str = ""
    title: str = ""
    duration: float | None = None
    url: str | None = None  # anything yt-dlp can download
    path: str | None = None  # local audio file
    origin: str = ""
    # jumps to the next song on whatever is playing this one
    skip: Callable[[], object] | None = field(default=None, compare=False, repr=False)

    @property
    def key(self) -> tuple:
        return (self.path or "", self.artist, self.title) if self.title or self.path else (self.url,)

    @property
    def label(self) -> str:
        if self.title:
            return f"{self.artist} - {self.title}" if self.artist else self.title
        return self.path or self.url or "?"


@dataclass
class Result:
    track: str
    origin: str
    ai_score: float
    verdict: str
    alarm: bool
    releases: str = ""
    distribution: str = ""
    tiktok: str = ""


def clean(text: str) -> str:
    """Metadata comes from the network: drop terminal control characters."""
    return "".join(c for c in text if c.isprintable())


def fetch(url: str, agent: str = "slopzart/1.0") -> str:
    with urlopen(Request(url, headers={"User-Agent": agent}), timeout=20) as response:
        return response.read().decode(errors="replace")


# --- input: links, files, "Artist - Title" ---------------------------------

def spotify_meta(page: str) -> tuple[str, str, float | None]:
    def meta(name: str) -> str:
        found = re.search(rf'<meta (?:property|name)="{name}" content="([^"]*)"', page)
        return html.unescape(found[1]) if found else ""

    duration = meta("music:duration")
    return meta("music:musician_description"), meta("og:title"), float(duration) if duration else None


def from_target(target: str) -> Track:
    if Path(target).is_file():
        return Track(path=str(Path(target).resolve()), origin="file")
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https"):
        artist, sep, title = target.partition(" - ")
        if not sep:
            raise ValueError(f'not a file, link or "Artist - Title": {target}')
        return Track(artist.strip(), title.strip(), origin="search")
    host = parsed.hostname or ""
    if host == "open.spotify.com":
        found = re.search(r"/track/(\w+)", parsed.path)
        if not found:
            raise ValueError("only Spotify track links are supported")
        artist, title, duration = spotify_meta(fetch(f"https://open.spotify.com/track/{found[1]}"))
        if not (artist and title):
            raise LookupError("Spotify page had no track metadata")
        return Track(artist, title, duration, origin="spotify")
    if host.endswith("deezer.com") and (found := re.search(r"/track/(\d+)", parsed.path)):
        data = json.loads(fetch(f"https://api.deezer.com/track/{found[1]}"))
        return Track(data["artist"]["name"], data["title"], data.get("duration"), origin="deezer")
    if host == "music.apple.com":
        song = parse_qs(parsed.query).get("i", [parsed.path.rsplit("/", 1)[-1]])[0]
        results = json.loads(fetch(f"https://itunes.apple.com/lookup?{urlencode({'id': song})}"))["results"]
        if not results or "trackName" not in results[0]:
            raise ValueError("only Apple Music song links are supported")
        data = results[0]
        return Track(data["artistName"], data["trackName"], data["trackTimeMillis"] / 1000, origin="apple")
    return Track(url=target, origin="link")


# --- input: what is playing right now ---------------------------------------

def busctl(*args: str):
    out = subprocess.run(["busctl", "--user", "--json=short", *args],
                         capture_output=True, text=True, timeout=5, check=True)
    return json.loads(out.stdout)


def mpris_track(meta: dict, player: str) -> Track | None:
    """Track from MPRIS metadata as printed by `busctl --json=short`."""
    def get(key, default=""):
        return meta.get(key, {}).get("data", default)

    url, title = get("xesam:url"), clean(get("xesam:title"))
    artist = clean(", ".join(get("xesam:artist", [])))
    length = get("mpris:length", 0) / 1e6 or None
    if length and length > MAX_SECONDS:
        return None
    if url.startswith("file://"):
        return Track(artist, title, length, path=unquote(urlparse(url).path), origin=player)
    if not title:
        return None
    direct = url if "youtube.com/watch" in url else None
    return Track(artist, title, length, url=direct, origin=player)


def mpris_tracks() -> list[Track]:
    """Linux: browsers and desktop players."""
    if not shutil.which("busctl"):
        return []
    tracks = []
    try:
        names = [n["name"] for n in busctl("list") if n["name"].startswith("org.mpris.MediaPlayer2.")]
    except (subprocess.SubprocessError, ValueError) as error:
        log.info("local players unavailable: %s", error)
        return []
    for name in names:
        player = (name, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player")
        try:
            if busctl("get-property", *player, "PlaybackStatus")["data"] != "Playing":
                continue
            meta = busctl("get-property", *player, "Metadata")["data"]
        except (subprocess.SubprocessError, ValueError) as error:
            log.info("%s: %s", name, error)
            continue
        if track := mpris_track(meta, name.split(".")[3]):
            command = ["busctl", "--user", "call", *player, "Next"]
            tracks.append(replace(track, skip=partial(
                subprocess.run, command, check=True, capture_output=True, timeout=5)))
    return tracks


_warned: set[str] = set()


def warn_once(message: str):
    """In alarm mode a broken source must not look like "all clear"."""
    if message not in _warned:
        _warned.add(message)
        print(f"slopzart: {message}", file=sys.stderr)


def powershell(script: str, **env: str) -> str:
    """Run a script in Windows PowerShell. Data goes through the environment, never the code."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=True,
        env={**os.environ, **env}).stdout


def player_track(artist: str, title: str, seconds: float | None, player: str) -> Track | None:
    if not title or (seconds and seconds > MAX_SECONDS):
        return None
    return Track(clean(artist or ""), clean(title), seconds or None, origin=player)


# Windows PowerShell 5.1 cannot await WinRT calls itself, hence the AsTask detour.
WINDOWS_MEDIA = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($operation, $type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation))
    if (-not $task.Wait(5000)) { throw 'timeout' }
    $task.Result
}
$null = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime]
$manager = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
"""

WINDOWS_NOW_PLAYING = WINDOWS_MEDIA + r"""
$playing = foreach ($session in $manager.GetSessions()) {
    if ("$($session.GetPlaybackInfo().PlaybackStatus)" -ne 'Playing') { continue }
    $media = Await ($session.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])
    [pscustomobject]@{ artist = $media.Artist; title = $media.Title; app = $session.SourceAppUserModelId
                       seconds = $session.GetTimelineProperties().EndTime.TotalSeconds }
}
ConvertTo-Json -Compress -InputObject @($playing)
"""

WINDOWS_SKIP = WINDOWS_MEDIA + r"""
foreach ($session in $manager.GetSessions()) {
    if ($session.SourceAppUserModelId -eq $env:SLOPZART_APP) {
        $null = Await ($session.TrySkipNextAsync()) ([bool])
    }
}
"""

WINDOWS_TOAST = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$null = [Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$text = $xml.GetElementsByTagName('text')
$null = $text.Item(0).AppendChild($xml.CreateTextNode($env:SLOPZART_TITLE))
$null = $text.Item(1).AppendChild($xml.CreateTextNode($env:SLOPZART_BODY))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
try {
    # Show our own name and icon instead of "Windows PowerShell". The icon follows the system theme.
    $theme = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize' -ErrorAction SilentlyContinue
    $colour = if ($theme.SystemUsesLightTheme -eq 0) { 'white' } else { 'black' }
    $key = 'HKCU:\Software\Classes\AppUserModelId\slopzart'
    if (-not (Test-Path $key)) { $null = New-Item $key -Force }
    $null = New-ItemProperty $key -Name DisplayName -Value 'slopzart' -Force
    $null = New-ItemProperty $key -Name IconUri -Value "$env:SLOPZART_ICONS\icon-$colour.png" -Force
    $app = 'slopzart'
} catch { }  # without the registry entry the popup still appears, under PowerShell's name
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
"""


def windows_tracks() -> list[Track]:
    """Whatever shows up in the Windows media controls (browsers, Spotify, Media Player ...)."""
    try:
        items = json.loads(powershell(WINDOWS_NOW_PLAYING) or "[]")
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        warn_once("cannot read what Windows is playing (-v for details)")
        log.info("%s %s", error, getattr(error, "stderr", ""))
        return []
    tracks = []
    for item in filter(None, items):
        app = item.get("app") or "windows"
        if track := player_track(item.get("artist"), item.get("title"), item.get("seconds"), app):
            tracks.append(replace(track, skip=partial(powershell, WINDOWS_SKIP, SLOPZART_APP=app)))
    return tracks


# macOS has no public system-wide "now playing" API, so ask the two common players.
MAC_PLAYERS = {"Spotify": 1000, "Music": 1}  # app -> duration units per second
MAC_NOW_PLAYING = """tell application "{app}"
    if player state is playing then
        return (artist of current track) & tab & (name of current track) & tab & (duration of current track)
    end if
end tell"""


def mac_track(app: str, line: str) -> Track | None:
    parts = line.rstrip("\n").split("\t")
    if len(parts) != 3:
        return None
    try:  # AppleScript prints numbers with the locale's decimal mark
        seconds = float(parts[2].replace(",", ".")) / MAC_PLAYERS[app]
    except ValueError:
        seconds = None
    return player_track(parts[0], parts[1], seconds, app)


def mac_tracks() -> list[Track]:
    tracks = []
    for app in MAC_PLAYERS:
        # Only talk to running apps: a script must not launch a player or ask where it is.
        if subprocess.run(["pgrep", "-xq", app]).returncode:
            continue
        try:
            out = subprocess.run(["osascript", "-e", MAC_NOW_PLAYING.format(app=app)],
                                 capture_output=True, text=True, timeout=10, check=True).stdout
        except (OSError, subprocess.SubprocessError) as error:
            warn_once(f"cannot ask {app}: allow it under Privacy & Security > Automation")
            log.info("%s %s", error, getattr(error, "stderr", ""))
            continue
        if track := mac_track(app, out):
            command = ["osascript", "-e", f'tell application "{app}" to next track']
            tracks.append(replace(track, skip=partial(
                subprocess.run, command, check=True, capture_output=True, timeout=10)))
    return tracks


def local_tracks() -> list[Track]:
    """Songs playing on this computer."""
    if sys.platform == "win32":
        return windows_tracks()
    if sys.platform == "darwin":
        return mac_tracks()
    return mpris_tracks()


class Casts:
    """Google Cast devices on the LAN, discovered in the background."""

    def __init__(self):
        import pychromecast

        self.devices = {}
        self.browser = pychromecast.get_chromecasts(
            blocking=False, timeout=6,
            callback=lambda cast: self.devices.__setitem__(cast.uuid, cast))

    def tracks(self) -> list[Track]:
        found = []
        for cast in list(self.devices.values()):
            try:
                cast.wait(timeout=5)
                # The idle screen is an app too, but has no media channel. update_status() would
                # launch a media player there, which wakes the TV; the nocheck variant never launches.
                if not (cast.status and CAST_MEDIA in cast.status.namespaces):
                    continue
                cast.media_controller.send_message_nocheck({"type": "GET_STATUS"})
                time.sleep(1)
                if track := cast_track(cast.status.display_name or "",
                                       cast.media_controller.status, cast.cast_info.friendly_name):
                    found.append(replace(track, skip=cast.media_controller.queue_next))
            except Exception as error:  # one bad device must not stop the rest
                log.info("%s: %s", cast.cast_info.friendly_name, error)
        return found

    def close(self):
        self.browser.stop_discovery()


def cast_track(app: str, media, device: str) -> Track | None:
    if not media.player_is_playing or (media.duration or 0) > MAX_SECONDS:
        return None
    url = None
    if "YouTube" in app and re.fullmatch(r"[\w-]{11}", media.content_id or ""):
        url = f"https://www.youtube.com/watch?v={media.content_id}"
    title, artist = clean(media.title or ""), clean(media.artist or "")
    if not (url or (title and artist)):
        return None
    return Track(artist, title, media.duration, url=url, origin=clean(f"{device}, {app}"))


# --- audio -------------------------------------------------------------------

def norm(text: str) -> str:
    text = re.sub(r"\s+and \d+ more$| - Topic$|\s*[\(\[](feat|ft)\.?[^\)\]]*[\)\]]", "", text, flags=re.I)
    return "".join(c for c in unicodedata.normalize("NFKD", text).casefold() if c.isalnum())


def best_match(entries: list[dict], track: Track) -> dict | None:
    """First search hit that really is this song. A wrong song is worse than none."""
    title, artist = norm(track.title), norm(track.artist.split(",")[0])
    if not (title and artist):
        return None
    for entry in entries:
        found, channel = norm(entry.get("title") or ""), norm(entry.get("channel") or "")
        if title not in found:
            continue
        if not (artist in found or (len(channel) >= 3 and (channel in artist or artist in channel))):
            continue
        if track.duration and entry.get("duration") and abs(entry["duration"] - track.duration) > 7:
            continue
        return entry
    return None


class QuietLogger:
    def debug(self, message):
        log.debug(message)

    info = warning = error = debug


def ydl(**options):
    import yt_dlp

    return yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True,
                             "logger": QuietLogger(), "js_runtimes": {"deno": {}, "node": {}}, **options})


def obtain(track: Track, workdir: str) -> tuple[str, dict]:
    """Path to the audio of a track, plus whatever metadata the download gave."""
    if track.path:
        return track.path, {}
    url = track.url
    if not url:
        with ydl(extract_flat=True) as search:
            entries = search.extract_info(f"ytsearch8:{track.artist} {track.title}", download=False)["entries"]
        if not (hit := best_match(entries, track)):
            raise LookupError("no matching audio found on YouTube")
        url = f"https://www.youtube.com/watch?v={hit['id']}"
    from yt_dlp.utils import match_filter_func

    with ydl(format="bestaudio/best", noplaylist=True, outtmpl=f"{workdir}/audio.%(ext)s",
             match_filter=match_filter_func(f"!is_live & duration <=? {MAX_SECONDS}")) as downloader:
        info = downloader.extract_info(url)
    files = list(Path(workdir).glob("audio.*"))
    if not files:
        raise LookupError("skipped: live stream or longer than 15 minutes")
    return str(files[0]), info


def load_audio(path: str):
    """Mono 16 kHz. Resampled with soxr here, so scores do not depend on the local ffmpeg build."""
    import numpy as np
    import soxr

    with tempfile.TemporaryDirectory(prefix="slopzart-") as workdir:
        decoded = f"{workdir}/decoded.wav"
        result = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn",
                                 "-c:a", "pcm_s16le", decoded], capture_output=True)
        if result.returncode:
            raise LookupError("no decodable audio")
        with wave.open(decoded) as wav:
            rate, channels = wav.getframerate(), wav.getnchannels()
            pcm = np.frombuffer(wav.readframes(wav.getnframes()), np.int16)
    if not pcm.size:
        raise LookupError("no decodable audio")
    mono = (pcm.reshape(-1, channels).astype(np.float32) / 32768).mean(axis=1)
    return soxr.resample(mono, rate, 16000)


class Detector:
    """SONICS model (ONNX export, spectrogram included), loaded once on first use."""

    session = None

    def load(self):
        if self.session is None:
            if not MODEL.is_file():
                raise FileNotFoundError(f"model missing: {MODEL} (create it with export_model.py)")
            import onnxruntime

            self.session = onnxruntime.InferenceSession(str(MODEL), providers=["CPUExecutionProvider"])

    def score(self, path: str) -> float:
        """AI probability 0..1, excerpt chosen as in the official SONICS demo."""
        import numpy as np

        self.load()
        audio = load_audio(path)
        size = self.session.get_inputs()[0].shape[1]  # 120 s at 16 kHz
        start = (len(audio) // size // 2) * size
        chunk = audio[start:start + size]
        chunk = np.pad(chunk, (0, size - len(chunk)))
        logit = self.session.run(None, {"audio": chunk[None]})[0].item()
        return float(1 / (1 + np.exp(-logit)))


# --- context -----------------------------------------------------------------

def mass_stats(rows: list[tuple[str, str]]):
    """rows of (YYYY-MM-DD, title); the same song on single and album counts once."""
    rows = sorted(set(rows))
    first, last = date.fromisoformat(rows[0][0]), date.fromisoformat(rows[-1][0])
    per_month = len(rows) / max((last - first).days / 30, 1)
    per_day = max(Counter(day for day, _ in rows).values())
    # Heuristic threshold, not calibrated: human acts stay far below it.
    return len(rows), first, last, per_day, len(rows) >= 30 and per_month >= 8


def artist_names(artist: str) -> list[str]:
    """The full name, then the lead artist of a collaboration ("A, B und C" -> "A")."""
    lead = re.split(r",\s|\s(?:&|and|und|feat\.?|ft\.?)\s", artist, maxsplit=1, flags=re.I)[0].strip()
    return list(dict.fromkeys([artist, lead or artist]))


def releases(artist: str, title: str) -> tuple[str, bool]:
    for name in artist_names(artist):
        query = urlencode({"term": name, "entity": "song", "attribute": "artistTerm", "limit": 200})
        results = json.loads(fetch(f"https://itunes.apple.com/search?{query}"))["results"]
        same = [r for r in results if r["artistName"].casefold() == name.casefold()]
        if same:
            break
    # Namesakes: keep only the artist id this very title belongs to.
    ids = {r["artistId"] for r in same if r.get("trackName", "").casefold() == title.casefold()}
    ids = ids or {r["artistId"] for r in same}
    if len(ids) != 1:
        return f"artist not unique in iTunes catalog ({len(ids)} matches)", False
    count, first, last, per_day, flag = mass_stats(
        [(r["releaseDate"][:10], r["trackName"]) for r in same if r["artistId"] in ids])
    more = "+" if len(results) >= 200 else ""
    who = f"{name}: " if name != artist else ""
    return f"{who}{count}{more} tracks, {first}..{last}, up to {per_day}/day{' [!]' if flag else ''}", flag


def distribution(description: str) -> str:
    distributor = re.search(r"Provided to YouTube by (.+)", description)
    if not distributor:
        return ""
    credits = [line.strip() for line in description.splitlines()
               if line.startswith("\u2117") or re.match(r"(?!Released on)[A-Z][\w ,]+: ", line)]
    return clean("; ".join([distributor[1].strip(), *credits]))


def tiktok(artist: str) -> tuple[str, bool]:
    """AI labels on the newest videos. The account is matched by name only."""
    text = ""
    for name in artist_names(artist):
        found, flag = tiktok_account(name)
        if "no readable" not in found and found:
            return found, flag
        text = found or text
    return text, False


def tiktok_account(artist: str) -> tuple[str, bool]:
    handle = re.sub(r"[^a-z0-9_.]", "", artist.casefold())
    if not 2 <= len(handle) <= 24:
        return "", False
    import yt_dlp

    try:
        with ydl(extract_flat=True, playlistend=5) as lister:
            entries = lister.extract_info(f"https://www.tiktok.com/@{handle}", download=False)["entries"]
        ids = [e["id"] for e in entries if str(e["id"]).isdigit()]
    except yt_dlp.utils.DownloadError:
        ids = []
    declared = labelled = read = 0
    for video in ids:
        try:
            page = fetch(f"https://www.tiktok.com/@{handle}/video/{video}",
                         "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/140 Safari/537.36")
        except (OSError, HTTPException) as error:  # one broken page must not discard the others
            log.info("tiktok video %s: %s", video, error)
            continue
        read += '"IsAigc"' in page
        declared += '"IsAigc":true' in page
        labelled += bool(re.search(r'"(moderationAigcLabelType|aigcLabelType)":"?[1-9]', page))
    if not read:
        return f"@{handle}: no readable videos", False
    flag = bool(declared or labelled)
    return (f"@{handle} (name match only): {read} videos, {declared} declared AI, "
            f"{labelled} labelled by TikTok{' [!]' if flag else ''}"), flag


def safe(check, *args) -> tuple[str, bool]:
    """A broken third-party service must not block the audio verdict."""
    try:
        return check(*args)
    except Exception as error:
        log.info("%s failed: %s", check.__name__, error)
        return "unavailable", False


# --- verdict and output ------------------------------------------------------

def verdict(score: float, context: bool, threshold: float) -> str:
    audio = score >= threshold
    if audio and context:
        return "AI likely"
    if audio:
        return "AI suspected (audio only)"
    if context:
        return "AI suspected (context only)"
    return "no AI signs"


def analyse(track: Track, detector: Detector, threshold: float, alarm_only: bool) -> Result:
    with tempfile.TemporaryDirectory(prefix="slopzart-") as workdir:
        path, info = obtain(track, workdir)
        score = detector.score(path)
    artist = track.artist or clean(info.get("artist") or info.get("uploader") or "").removesuffix(" - Topic")
    title = track.title or clean(info.get("track") or info.get("title") or "")
    label = f"{artist} - {title}" if artist and title else track.label
    result = Result(label, track.origin, round(score, 4), "", score >= threshold)
    context = False
    # In alarm mode, look up context only when there is something to report.
    if artist and (result.alarm or not alarm_only):
        result.releases, mass = safe(releases, artist, title)
        result.tiktok, labelled = safe(tiktok, artist)
        result.distribution = distribution(info.get("description") or "")
        context = mass or labelled
    result.verdict = verdict(score, context, threshold)
    return result


def render(result: Result) -> str:
    lines = [f"{result.track}  [{result.origin}]",
             f"  verdict : {result.verdict.upper()}",
             f"  audio   : {result.ai_score:.0%} AI (SONICS estimate, not proof)"]
    for name, value in (("releases", result.releases), ("distrib", result.distribution),
                        ("tiktok", result.tiktok)):
        if value:
            lines.append(f"  {name:8}: {value}")
    return "\n".join(lines)


def popup(title: str, body: str):
    """Desktop notification with whatever the system brings along."""
    if sys.platform == "win32":
        powershell(WINDOWS_TOAST, SLOPZART_TITLE=title, SLOPZART_BODY=body,
                   SLOPZART_ICONS=str(Path(__file__).parent))
    elif sys.platform == "darwin":
        script = "on run argv\ndisplay notification (item 1 of argv) with title (item 2 of argv)\nend run"
        subprocess.run(["osascript", "-e", script, body, title], check=True, timeout=10, capture_output=True)
    elif shutil.which("notify-send"):
        icon = Path(__file__).with_name("icon-symbolic.svg")
        subprocess.run(["notify-send", "--app-name=slopzart", "--urgency=critical", f"--icon={icon}", "--",
                        title, html.escape(body)], check=True, timeout=5, capture_output=True)


def notify(result: Result):
    try:
        popup("AI music playing", f"{result.track}\n{result.verdict}: {result.ai_score:.0%} ({result.origin})")
    except (OSError, subprocess.SubprocessError) as error:  # the text on stdout still stands
        warn_once("desktop notification failed (-v for details)")
        log.info("%s %s", error, getattr(error, "stderr", ""))
    if sys.stderr.isatty():
        print("\a", end="", file=sys.stderr, flush=True)


def emit(result: Result, args):
    if args.alarm and not result.alarm:
        return
    print(json.dumps(asdict(result), ensure_ascii=False) if args.json else render(result), flush=True)
    if args.alarm:
        notify(result)


def process(track: Track, detector: Detector, args) -> Result:
    result = analyse(track, detector, args.threshold, args.alarm)
    emit(result, args)
    return result


# --- modes -------------------------------------------------------------------

def playing(casts: Casts) -> list[Track]:
    return list({t.key: t for t in casts.tracks() + local_tracks()}.values())


def skip_song(track: Track, casts: Casts):
    """Jump to the next song. Scoring takes a while, so only if this one is still playing."""
    for current in playing(casts):
        if current.key == track.key and current.skip:
            try:
                current.skip()
                print(f"slopzart: skipped {current.label}", file=sys.stderr, flush=True)
            except Exception as error:  # the next song simply does not come early
                print(f"slopzart: could not skip {current.label}", file=sys.stderr, flush=True)
                log.info("%s", error)


def monitor(args, detector: Detector, casts: Casts):
    done, failures = {}, Counter()  # done: song -> result, None if there is nothing to report
    # A song counts as restarted once it was missing from two polls; a single miss is a hiccup.
    recent = deque([set(), set()], maxlen=2)
    detector.load()  # fail loudly now, not silently later
    while True:
        tracks = playing(casts)
        for track in tracks:
            if track.key in done:
                restarted = not any(track.key in poll for poll in recent)
                if restarted and done[track.key]:
                    if not args.once:
                        emit(done[track.key], args)
                    if args.skip and done[track.key].alarm:
                        skip_song(track, casts)
                continue
            try:
                done[track.key] = process(track, detector, args)
                if args.skip and done[track.key].alarm:
                    skip_song(track, casts)
            except LookupError as error:  # not a song we can get: expected, stay quiet
                log.info("%s: %s", track.label, error)
                done[track.key] = None
            except Exception as error:
                failures[track.key] += 1
                log.info("%s: %s", track.label, error)
                if failures[track.key] == 3:  # silence must not look like "all clear"
                    print(f"slopzart: could not check {track.label}: {error}", file=sys.stderr)
                    done[track.key] = None
        recent.append({track.key for track in tracks})
        time.sleep(args.interval)


def once(args, detector: Detector) -> int:
    worst, tracks = EXIT_CLEAN, []
    for target in args.targets:
        try:
            tracks.append(from_target(target))
        except Exception as error:
            print(f"slopzart: {error}", file=sys.stderr)
            worst = EXIT_ERROR
    if not args.targets:
        casts = Casts()
        time.sleep(5)  # discovery
        tracks = playing(casts)
        casts.close()
        if not tracks and not args.alarm:
            print("slopzart: nothing is playing", file=sys.stderr)
    codes = [worst]
    for track in tracks:
        try:
            codes.append(EXIT_AI if process(track, detector, args).alarm else EXIT_CLEAN)
        except Exception as error:
            print(f"slopzart: {track.label}: {error}", file=sys.stderr)
            codes.append(EXIT_ERROR)
    # an AI hit is the most important answer, then an error
    return EXIT_AI if EXIT_AI in codes else max(codes)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="slopzart", description="Check whether music is AI-generated.",
        epilog="exit status: 0 no AI detected, 1 AI detected, 2 error")
    parser.add_argument("targets", nargs="*", metavar="TARGET",
                        help='audio file, link (YouTube, Spotify, Deezer, Apple Music, SoundCloud ...) '
                             'or "Artist - Title"; default: what is playing now')
    parser.add_argument("-w", "--watch", action="store_true", help="check every new song as it plays")
    parser.add_argument("-a", "--alarm", action="store_true",
                        help="stay silent unless AI music is detected, then print and notify; "
                             "without TARGET this keeps watching")
    parser.add_argument("--skip", action="store_true",
                        help="skip to the next song when AI music is detected; without TARGET this keeps watching")
    parser.add_argument("--once", action="store_true",
                        help="while watching, report each song only once, not again when it is replayed")
    parser.add_argument("-t", "--threshold", type=float, default=0.65,
                        help="audio score counted as AI, 0..1 (default: %(default)s)")
    parser.add_argument("--interval", type=float, default=15, help="seconds between polls (default: %(default)s)")
    parser.add_argument("--json", action="store_true", help="one JSON object per result")
    parser.add_argument("-v", "--verbose", action="store_true", help="show diagnostics on stderr")
    parser.add_argument("--version", action="version", version=f"slopzart {version('slopzart')}")
    args = parser.parse_args(argv)
    if (args.watch or args.skip) and args.targets:
        parser.error("--watch and --skip do not take targets")
    if not 0 <= args.threshold <= 1:
        parser.error("--threshold must be between 0 and 1")
    if args.interval < 1:
        parser.error("--interval must be at least 1")
    return args


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Windows uses a legacy code page when output is redirected; titles are Unicode.
        if sys.platform == "win32":
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)
    logging.basicConfig(format="slopzart: %(message)s", level=logging.CRITICAL)
    if args.verbose:
        log.setLevel(logging.INFO)
    if not shutil.which("ffmpeg"):
        print("slopzart: ffmpeg is required", file=sys.stderr)
        return EXIT_ERROR
    detector = Detector()
    try:
        if args.watch or args.skip or (args.alarm and not args.targets):
            casts = Casts()
            try:
                monitor(args, detector, casts)
            finally:
                casts.close()
        return once(args, detector)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"slopzart: {error}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
