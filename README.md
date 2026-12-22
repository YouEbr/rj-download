# RJ Download

Download playlists, albums, songs, artist collections and podcasts from
[Radio Javan](https://play.radiojavan.com) — with a friendly GUI for typical
users and a CLI for automation.

![RJ Download](docs/screenshot.png)

Paste a link, pick a folder, press **Download**. No command line, no Python.

## For users (no Python needed)

Go to **Releases** and download the app for your system:

| Platform | File | How to run |
|----------|------|------------|
| Windows  | `rj-download-windows.zip` | Unzip, double-click the app (portable, no install) |
| Windows (installer) | `rj-download-setup.exe` | Runs the installer: copies the app to your Programs folder and adds Start-menu / Desktop shortcuts. No admin rights needed |
| macOS    | `rj-download-macos.zip`    | Unzip, move to Applications (right-click → Open the first time if macOS warns) |
| Linux    | `rj-download-linux.zip`    | Unzip, run the binary |
| Android (arm64) | `rj-download-android-arm64.apk` | Most phones from ~2017 onward |
| Android (32-bit) | `rj-download-android-armeabi-v7a.apk` | Older 32-bit phones |
| Android (x86_64) | `rj-download-android-x86_64.apk` | Emulators and Intel tablets |

Then: paste a Radio Javan link → pick a save folder → **Download**.
Library pages (e.g. liked songs) ask for your Radio Javan email/password once.

## Command line (optional)

```sh
uv run --python 3.12 --with radiojavanapi --with requests --with curl_cffi \
     rj_download.py <url> [output_folder]
```

Supported URLs: playlists, liked songs (login), single songs, albums,
artist albums/songs/podcasts, podcast shows and episodes. See the docstring
at the top of `rj_download.py` for naming rules.

## Development

```sh
uv run --python 3.12 --with flet --with radiojavanapi --with requests \
     --with curl_cffi app.py        # or: double-click run_gui.bat on Windows
```

The GUI (`app.py`) imports `rj_download.py` as a module — all download logic
lives in one place. Packaging is done by `flet build` (see
`.github/workflows/release.yml`); pushing a tag like `v1.0.0` builds and
publishes installers for Windows, macOS, Linux and Android automatically.

`app.py` is the only GUI; all download logic lives in `rj_download.py`.