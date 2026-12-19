# rj-download

Radio Javan downloader: fetches playlists, albums, artists, songs and podcast episodes with
clean, human-readable filenames, using the Radio Javan private API.

## Usage

```sh
uv run --python 3.12 --with radiojavanapi --with requests --with curl_cffi rj_download.py <url> [output_folder]
```

Or with pip:

```sh
pip install radiojavanapi requests curl_cffi
python rj_download.py <url> [output_folder]
```

## Supported URLs

| Pattern | What it downloads |
|---|---|
| `https://play.radiojavan.com/playlist/mp3/<id>` | A playlist |
| `https://play.radiojavan.com/library/liked/songs` | Your liked songs (login) |
| `https://play.radiojavan.com/song/<slug>` | A single song |
| `https://play.radiojavan.com/album/<slug>` | An album |
| `https://play.radiojavan.com/artist/<slug>/albums` | An artist's albums, one subfolder each |
| `https://play.radiojavan.com/artist/<slug>/songs` | An artist's songs |
| `https://play.radiojavan.com/podcast/show/<slug>` | A podcast show's episodes |
| `https://play.radiojavan.com/podcast/<slug>-<n>` | A single podcast episode |

## Notes

- Library pages need your account: the script prompts once and caches the credentials in
  `rj_auth.json` next to it (delete the file to re-prompt).
- `curl_cffi` is required for podcast show pages (it passes the site's Cloudflare check).
- Podcast shows expose a rolling window of recent episodes; the script probes numeric gaps
  to recover older ones it can.
- Filenames follow tidy conventions per item type (`NN - Artist - Title` for playlists,
  `Artist - Title` for singles, album folders per release).
- Media quality: the best available link is used (mp3-256, then aac-256, then aac-128).

## Attribution

Protocol behavior ported from [xHossein/radiojavanapi](https://github.com/xHossein/radiojavanapi)
(MIT). This script contains no vendored Python from it.

## License

MIT — see [LICENSE](LICENSE).