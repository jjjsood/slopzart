<p align="center">
  <img src="https://raw.githubusercontent.com/jjjsood/slopzart/main/assets/header.svg" alt="slopzart: a robot in a powdered wig sings &quot;100% human, I swear!&quot; next to a 94% AI verdict" width="850">
</p>

<p align="center">
  <strong>Is that song AI slop? Ask your terminal.</strong><br>
  Checks what is playing in your home and tells you. Runs on your computer. Free and open source.
</p>

<p align="center">
  <a href="https://github.com/jjjsood/slopzart/blob/main/LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-8b5cf6?style=for-the-badge"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-8b5cf6?style=for-the-badge&logo=python&logoColor=white">
  <img alt="Platforms: Linux, Windows, macOS" src="https://img.shields.io/badge/platform-linux%20%7C%20windows%20%7C%20macos-8b5cf6?style=for-the-badge">
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#usage">Usage</a> ·
  <a href="#how-it-decides">How it decides</a> ·
  <a href="#network-use">Network use</a> ·
  <a href="#limits">Limits</a> ·
  <a href="#license">License</a>
</p>

```console
$ slopzart
Example Artist - Example Song  [Kitchen, YouTube Music]
  verdict : AI LIKELY
  audio   : 94% AI (SONICS estimate, not proof)
  releases: 92+ tracks, 2026-06-09..2026-12-04, up to 24/day [!]
  tiktok  : @exampleartist (name match only): 5 videos, 0 declared AI, 5 labelled by TikTok [!]
```

*(Illustrative output with an invented artist.)*

## Features

- **Listens in on your own network:** Google Cast devices (Chromecast, Google Home, Nest) and
  the players on your computer (see [platforms](#platforms))
- **Takes what you give it:** audio file, `"Artist - Title"`, or a link from YouTube, Spotify,
  Deezer, Apple Music, SoundCloud and whatever else `yt-dlp` reads
- **Alarm mode:** says nothing at all until AI music plays, then prints and sends a desktop
  notification
- **Shows its reasons:** audio score, release volume, distributor credits, AI labels
- **Scriptable:** `--json` output and meaningful exit status
- **Small:** ONNX model, no PyTorch at run time
- **Leaves no trace:** audio goes to a temporary directory and is deleted after scoring

## Platforms

| | Linux | Windows | macOS |
|---|---|---|---|
| Files, links, Cast devices | yes | yes | untested |
| Playing on this computer | MPRIS players (browsers, Spotify, VLC …) | everything in the system media controls | Spotify and Music apps only |
| Desktop notification | `notify-send` | toast | Notification Center |

On Windows the first notification adds the registry key
`HKCU\Software\Classes\AppUserModelId\slopzart`, so that it shows the name and icon of
slopzart. `pip uninstall` leaves it behind; you can delete it.

Reading the local player and showing notifications on Windows needs a logged-in desktop
session; it does not work from SSH or a service. macOS asks once for permission to control
Spotify or Music. The macOS code has unit tests but has never run on a Mac.

## Install

You need Python 3.11+, plus `ffmpeg` and a recent `node` or `deno` (for YouTube) on your `PATH`.

| System | Prerequisites |
|---|---|
| Debian, Ubuntu | `sudo apt install ffmpeg nodejs pipx` |
| macOS | `brew install ffmpeg node pipx` |
| Windows | `winget install Gyan.FFmpeg DenoLand.Deno` |

Then:

```bash
pipx install slopzart       # or: pip install slopzart, inside a virtual environment
slopzart
```

The detector model (about 75 MB) is included in the package. There is nothing else to
download.

## Usage

```bash
slopzart                    # what is playing right now
slopzart --watch            # report every new song
slopzart --alarm            # keep watching, silent unless AI is detected
slopzart --alarm --skip     # ... and jump to the next song when it is
slopzart "Artist - Title"
slopzart song.mp3
slopzart https://open.spotify.com/track/…
```

| Option | Meaning |
|---|---|
| `-w`, `--watch` | check every new song as it plays |
| `-a`, `--alarm` | silent unless AI is detected; without a target it keeps watching |
| `--skip` | jump to the next song when AI is detected (Cast devices and local players); keeps watching |
| `--once` | while watching, do not report a song again when it is replayed |
| `-t`, `--threshold` | audio score counted as AI, `0`..`1` (default `0.65`) |
| `--interval` | seconds between polls (default `15`) |
| `--json` | one JSON object per result |
| `-v`, `--verbose` | diagnostics on stderr |

While watching, a song is reported again when it starts over after another song or a pause
of about half a minute. It is not downloaded or scored again.

Exit status: `0` no AI detected, `1` AI detected, `2` error.

## How it decides

**Audio.** [SONICS](https://github.com/awsaf49/sonics) scores a 120 s excerpt. This score
alone drives the alarm.

**Context.** Shown next to the score and used to word the verdict:

| Signal | Source | Flagged when |
|---|---|---|
| Release volume | iTunes catalog | 30+ tracks at 8+ per month |
| Distributor and credits | YouTube description | shown, never flagged |
| AI labels | artist's newest TikTok videos | any video is labelled |

| Verdict | Audio over threshold | Context flagged |
|---|---|---|
| `AI LIKELY` | yes | yes |
| `AI SUSPECTED (AUDIO ONLY)` | yes | no |
| `AI SUSPECTED (CONTEXT ONLY)` | no | yes |
| `NO AI SIGNS` | no | no |

Spotify, Deezer and Apple Music streams are DRM protected. slopzart looks the same song up
on YouTube and only accepts it if title, artist and (when known) length match.

## Network use

slopzart has no server and no telemetry. To do its job it talks to:

- Cast devices on your local network, read only unless you pass `--skip`
- YouTube, to find and download the song being checked
- Apple's iTunes Search API, with the artist name
- TikTok, with a handle derived from the artist name
- Spotify, Deezer or Apple, when you pass one of their links

The MIT license covers this code, not your use of those services. Their terms may restrict
downloading or automated access; check that yours is allowed.

## Limits

**A verdict is an estimate, not proof. Do not accuse anyone based on it.**

- The model can miss generators newer than its training data. Songs that look clearly
  synthetic by context have scored as low as 14%, so silence in alarm mode does not mean
  "human".
- It can flag human music.
- Release volume thresholds are hand picked, not calibrated.
- TikTok accounts are matched by name only, and the label field is undocumented.
- Sonos, AirPlay and phones playing to headphones are not detected. Pass a link instead.

## Development

```bash
git clone https://github.com/jjjsood/slopzart && cd slopzart
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/python -m unittest
```

The model is not stored in git. Download it from the model release:

```bash
curl -L -o slopzart/model.onnx https://github.com/jjjsood/slopzart/releases/download/model-1/model.onnx
```

Or rebuild it with [`export_model.py`](https://github.com/jjjsood/slopzart/blob/main/export_model.py),
which needs PyTorch once:

```bash
python3 -m venv .venv-export
.venv-export/bin/pip install torch torchaudio torchvision --index-url https://download.pytorch.org/whl/cpu
.venv-export/bin/pip install onnx onnxscript einops timm huggingface_hub numpy librosa pyyaml
.venv-export/bin/pip install --no-deps git+https://github.com/awsaf49/sonics.git
.venv-export/bin/python export_model.py
rm -rf .venv-export
```

**Releasing:** raise `version` in `pyproject.toml` and push to `main`. GitHub Actions tests
on Linux and Windows, publishes to PyPI and tags the release. macOS is tested alongside and
does not hold up the release. Pushes without a new
version only run the tests.

Code lives in [`slopzart/`](https://github.com/jjjsood/slopzart/blob/main/slopzart/__init__.py), tests in [`test_slopzart.py`](https://github.com/jjjsood/slopzart/blob/main/test_slopzart.py).
Issues and pull requests are welcome.

## License

slopzart is [MIT](https://github.com/jjjsood/slopzart/blob/main/LICENSE) licensed.

### Third-party software

The package ships the SONICS model as `slopzart/model.onnx`, with its license in
`slopzart/LICENSE.sonics`. Everything else is installed by `pip` or your system.

| Component | License | Used for |
|---|---|---|
| [SONICS](https://github.com/awsaf49/sonics) code and model, © awsaf49 | MIT | detector |
| [onnxruntime](https://github.com/microsoft/onnxruntime) | MIT | running the model |
| [NumPy](https://numpy.org) | BSD-3-Clause and others, all permissive | audio arrays |
| [python-soxr](https://github.com/dofuuz/python-soxr) (libsoxr) | LGPL-2.1-or-later | resampling |
| [PyChromecast](https://github.com/home-assistant-libs/pychromecast) | MIT | Cast devices |
| [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) (via PyChromecast) | LGPL-2.1-or-later | device discovery |
| [certifi](https://github.com/certifi/python-certifi) (via requests) | MPL-2.0 | TLS certificates |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) and yt-dlp-ejs | Unlicense (ejs also MIT, ISC) | fetching audio |
| [FFmpeg](https://ffmpeg.org) (separate program) | LGPL or GPL, depending on build | decoding |

The remaining transitive dependencies are MIT, BSD or Apache licensed. If you ever bundle
slopzart and its dependencies into one distributable, the LGPL, MPL and FFmpeg terms apply
to those parts.

The SONICS *dataset* is CC BY-NC 4.0. slopzart neither contains nor uses it. The authors
license the trained models under MIT. Paper:
[*SONICS: Synthetic Or Not – Identifying Counterfeit Songs*](https://arxiv.org/abs/2408.14080),
ICLR 2025.
