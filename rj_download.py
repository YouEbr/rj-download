"""
Radio Javan downloader - auto-detects URL type.

Supported:
    https://play.radiojavan.com/playlist/mp3/<id>          (playlist)
    https://play.radiojavan.com/library/liked/songs        (liked songs, login)
    https://play.radiojavan.com/song/<slug>                (single song)
    https://play.radiojavan.com/album/<slug>               (album)
    https://play.radiojavan.com/artist/<slug>/albums       (artist - all albums,
                                                            one subfolder each)
    https://play.radiojavan.com/artist/<slug>/songs        (artist - all songs)
    https://play.radiojavan.com/artist/<slug>/podcasts     (guard: lists the
                                                            artist's shows +
                                                            tells you to use the
                                                            show URLs)
    https://play.radiojavan.com/podcast/show/<slug>        (podcast show - all episodes)
    https://play.radiojavan.com/podcast/<slug>-<n>         (single podcast episode)

Usage:
    uv run --python 3.12 --with radiojavanapi --with requests --with curl_cffi rj_download.py <url> [output_folder]

Folder / filename rules:
    playlist, liked songs      -> folder: auto | files: "NN - Artist - Title"
    single song                -> folder: "Artist - Title" | file: "Artist - Title"
    album                      -> folder: "Artist - Album (Album)" | files: "NN - Title"
    artist albums              -> folder: "Artist - Albums" | one subfolder per
                                  album: "Artist - Albums/Album (Album)/NN - Title"
                                  (numbering restarts per album)
    artist songs               -> folder: "Artist (Songs)" | files:
                                  "NN - Artist - Title" (chronological by song id)
    podcast episodes           -> folder: show name (RJ's show_permlink, e.g.
                                  "Gheramophone"; slug title-cased as fallback)
                                  | files: "Artist - Title" (podcast_artist -
                                  title, e.g. "DJ PS - Gheramophone 24 (Old School)")

Notes:
- curl_cffi is only needed for /podcast/show/ pages - it bypasses Cloudflare.
- Podcast shows: the page only renders the newest ~30 episodes; the script also
  probes numeric gaps AND 15 numbers below the lowest found.
- Podcast episodes are fetched as RAW API JSON (the pydantic Podcast model
  drops the 'podcast_artist' field, which is the DJ's name).
- Titles: RJ items carry 'song' (bare), 'name' (model) and 'title'
  ('Artist - "Song"'). Bare title always wins; if 'title' is ever used,
  clean_title strips the embedded artist + quotes (even repeated).
- Artist display names: the API echoes the URL slug back as the name, so
  '+' is turned into a space ('behnam+bani' -> 'Behnam Bani').
- Login credentials (only for /library/ pages) are cached in rj_auth.json
  next to this script. Delete that file to re-prompt.
"""
import getpass
import importlib
import json
import pathlib
import pkgutil
import re
import sys
import time
import warnings

import requests
from radiojavanapi import Client

warnings.filterwarnings("ignore", module=r"pydantic")

HERE = pathlib.Path(__file__).parent
AUTH_FILE = HERE / "rj_auth.json"


# ---------- library patches ----------

class _Model(dict):
    """Dict with attribute access - stands in for a pydantic model when
    an extractor falls back to raw data."""

    def __getattr__(self, item):
        try:
            return self[item]
        except KeyError:
            raise AttributeError(item) from None


def _attrify(obj):
    """Recursively wrap dicts/lists so attribute access works everywhere."""
    if isinstance(obj, dict):
        return _Model((k, _attrify(v)) for k, v in obj.items())
    if isinstance(obj, list):
        return [_attrify(v) for v in obj]
    return obj


def patch_rj_models():
    """Make every field on every radiojavanapi model optional (best effort)."""
    try:
        from radiojavanapi import types as rj_types
    except ImportError:
        try:
            from radiojavanapi import models as rj_types
        except ImportError:
            return
    for attr in dir(rj_types):
        model = getattr(rj_types, attr)
        if (isinstance(model, type) and hasattr(model, "model_fields")
                and hasattr(model, "model_rebuild")):
            changed = False
            for finfo in model.model_fields.values():
                if finfo.is_required():
                    finfo.default = None
                    changed = True
            if changed:
                model.model_rebuild(force=True)


def patch_rj_extractors():
    """Wrap every extract_* function: on pydantic failure return the raw
    API data (attribute-accessible), instead of crashing."""
    import radiojavanapi
    import radiojavanapi.extractors as ex

    originals = {n: getattr(ex, n) for n in dir(ex)
                 if n.startswith("extract_") and callable(getattr(ex, n))}

    def make_wrapper(fn):
        def inner(data):
            try:
                return fn(data)
            except Exception:
                print(f"  (patch: {fn.__name__} failed validation - "
                      f"using raw API data)")
                return _attrify(data)
        inner.__name__ = fn.__name__
        inner._rj_wrapper = True
        return inner

    wrappers = {n: make_wrapper(fn) for n, fn in originals.items()}

    mods = [ex]
    for mi in pkgutil.walk_packages(radiojavanapi.__path__,
                                    prefix="radiojavanapi."):
        try:
            mods.append(importlib.import_module(mi.name))
        except Exception:
            pass
    for mod in mods:
        for name in dir(mod):
            fn = getattr(mod, name, None)
            if (callable(fn) and name in wrappers
                    and not getattr(fn, "_rj_wrapper", False)
                    and fn is originals[name]):
                setattr(mod, name, wrappers[name])


patch_rj_models()
patch_rj_extractors()


# ---------- helpers ----------

def safe(name) -> str:
    return re.sub(r'[<>:"/\\|?*]', "", str(name)).strip()


def cap(s) -> str:
    """Title-case a name ONLY if it's entirely lowercase.

    'sasy' -> 'Sasy';  'Sasy', '2Pac', 'DJ Mamsi' stay untouched.
    (Deliberately not str.title(): that would mangle mixed-case names.)
    """
    s = str(s).strip()
    if s and s == s.lower():
        s = " ".join(w[:1].upper() + w[1:] for w in s.split())
    return s


def pretty_artist(aslug, name=None) -> str:
    """Artist display name from a URL slug + API echo.

    The API echoes the URL slug back as the artist 'name', so
    'behnam+bani' must become 'Behnam Bani' (not 'Behnam+bani').
    """
    n = str(name or "").strip()
    if not n or "+" in n:
        n = str(aslug).replace("+", " ")
    return cap(n)


def clean_title(title, artist):
    """Strip leading artist segments embedded in titles.

    Handles the bare form ('Sasy - Zakaria'), the quoted RJ title form
    ('Hamid Hiraad - "Nimeye Janam"') and artist repeated more than once
    ('A - A - Song'); repeats up to 3 times.
    """
    t = str(title).strip()
    a = str(artist).strip()
    if not a:
        return t
    for _ in range(3):
        if not t.lower().startswith(a.lower()):
            break
        rest = t[len(a):].lstrip()
        rest = re.sub(r'^[-–—:\s"]+', "", rest)   # quotes included!
        if not rest:
            break
        t = rest.strip()
    # tidy a dangling closing quote from the quoted form
    if t.endswith('"') and t.count('"') == 1:
        t = t[:-1].strip()
    return t or t


def as_dict(obj):
    """Normalize a model/dict (possibly nested) into a flat dict."""
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump()
    if isinstance(obj, dict) and len(obj) == 1 and isinstance(next(iter(obj.values())), dict):
        obj = next(iter(obj.values()))  # unwrap e.g. {'mp3': {...}}
    return obj if isinstance(obj, dict) else {"_value": obj}


def pick(d: dict, *keys):
    """First meaningful value among candidate keys (case-insensitive).

    Skips: empty strings, and nested dict/list values (RJ sometimes nests
    objects - e.g. localized names - under keys we'd otherwise pick first).
    Accepts everything else, including pydantic HttpUrl objects, which are
    NOT str subclasses in pydantic v2.
    """
    lower = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = lower.get(k)
        if not v:
            continue
        if isinstance(v, (dict, list)):
            continue  # nested object - keep looking
        if isinstance(v, str) and not v.strip():
            continue
        return v
    return None


def find_list(d: dict, *keys):
    """First non-empty list among candidate keys."""
    lower = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = lower.get(k)
        if isinstance(v, list) and v:
            return v
    return None


def _url_alive(url: str) -> bool:
    """Tiny range request to confirm a derived media URL actually exists."""
    try:
        r = requests.get(url, headers={"Range": "bytes=0-7"}, timeout=15)
        return r.status_code in (200, 206)
    except Exception:
        return False


def media_link(d: dict):
    """Best available media URL: mp3-256 > aac-256 > aac-128 > audio/raw.

    Premium-wall bypass: for premium_only episodes the API omits every link
    field even when logged in (the account's subscription, not the login,
    gates the payload). The media files are still public at predictable tier
    paths derived from the preview URL, e.g.
        .../media/podcast/preview/5501-abc.mp3  ->  .../media/podcast/mp3-256/5501-abc.mp3
    so when no link fields exist we derive the full-quality URL from
    'preview_link' and verify it with a range request before using it.
    """
    for key, q in (("link", "mp3-256"), ("hq_link", "aac-256"), ("lq_link", "aac-128"),
                   ("audio_link", "audio"), ("audio", "audio"), ("url", "raw")):
        v = pick(d, key)
        if v and str(v).startswith("http"):
            return str(v), q
    pv = pick(d, "preview_link")
    if pv and str(pv).startswith("http") and "/preview/" in str(pv):
        stem = str(pv).rsplit(".", 1)[0]
        for tier, q, ext in (("mp3-256", "mp3-256", ".mp3"),
                             ("aac-256", "aac-256", ".m4a"),
                             ("aac-128", "aac-128", ".m4a")):
            cand = stem.replace("/preview/", f"/{tier}/") + ext
            if cand != str(pv) and _url_alive(cand):
                return cand, q
    return None, None


def describe(label, obj):
    """Learning aid: print the schema of something unfamiliar."""
    print(f"\n--- schema of {label} ---")
    d = as_dict(obj)
    for k, v in d.items():
        if isinstance(v, list):
            kind = type(v[0]).__name__ if v else "?"
            print(f"  {k}: list[{len(v)}] of {kind}")
            if v:
                print(f"      first item keys: {list(as_dict(v[0]).keys())[:20]}")
        else:
            print(f"  {k}: {str(v)[:70]}")
    print("--- end schema ---\n")


def make_client(login: bool) -> Client:
    client = Client()
    if login:  # private pages need auth
        creds = {}
        if AUTH_FILE.exists():
            creds = json.loads(AUTH_FILE.read_text())
        if not creds.get("email"):
            creds["email"] = input("RJ email: ").strip()
            creds["password"] = getpass.getpass("RJ password: ")
        try:
            client.login(email=creds["email"], password=creds["password"])
            print("Logged in.")
            if not AUTH_FILE.exists():
                AUTH_FILE.write_text(json.dumps(creds))
        except Exception as e:
            print(f"Login failed: {e} - clearing cached credentials.")
            AUTH_FILE.unlink(missing_ok=True)
            sys.exit(1)
    return client


def raw_podcast(client, ep_path: str):
    """Raw episode JSON as a dict.

    The pydantic Podcast model drops 'podcast_artist' (the DJ's name -
    e.g. 'DJ PS'), which we need for file naming, so we go through the
    library's own request plumbing instead of get_podcast_by_url.
    ep_path: '/podcast/<slug>' (permlink; the API accepts it as id).
    """
    from radiojavanapi.helper import url_to_id
    sid = url_to_id(f"https://play.radiojavan.com{ep_path}")
    resp = client.private_request("podcast", params=f"id={sid}")
    return as_dict(resp.json())


def episode_item(p, fallback_title="episode"):
    d = as_dict(p)
    link, q = media_link(d)
    title = pick(d, "title", "name") or fallback_title
    # 'podcast_artist' first: that's the DJ (e.g. 'DJ PS'), while the
    # generic 'artist'/'show' fields carry the show name or nothing.
    artist = (pick(d, "podcast_artist", "artist", "show", "podcast")
              or "Podcast")
    return (title, artist, link, q)


def song_items(songs):
    """-> [(title, artist, url, quality), ...]"""
    items = []
    for s in songs:
        d = as_dict(s)
        link, q = media_link(d)
        artist = cap(pick(d, "artist") or "Unknown")
        # RJ items: 'song' (raw API) / 'name' (model) are the bare title;
        # 'title' is 'Artist - "Song"' - LAST RESORT only, otherwise the
        # artist ends up repeated in the filename.
        raw = pick(d, "song", "name") or pick(d, "title") or "track"
        items.append((clean_title(raw, artist), artist, link, q))
    return items


# ---------- fetch items per URL type ----------

def fetch(url: str):
    """Return (folder_title, items).

    items: 4-tuples (title, artist, url, quality) flat, or 5-tuples
           (subfolder, title, artist, url, quality) for artist/albums.
    """

    # --- Podcast SHOW: scrape links + probe missing numbers, API-fetch each ---
    if "/podcast/show/" in url:
        try:
            from curl_cffi import requests as cfr
        except ImportError:
            print("curl_cffi is required for podcast show pages.")
            print("Run with:")
            print("  uv run --python 3.12 --with radiojavanapi --with requests "
                  "--with curl_cffi rj_download.py <url>")
            sys.exit(1)

        html = cfr.get(url, impersonate="chrome", timeout=30).text
        slug = url.rstrip("/").split("/")[-1]
        print(f"Type: podcast show | {slug} | scraping episode links...")

        # RJ renders permlinks in lowercase, so a mixed-case show URL in the
        # terminal ('Abo-Atash') must still match - compare case-insensitively.
        pat = (r'\\?/podcast\\?/' + re.escape(slug)
               + r'-[A-Za-z0-9]+[^"\'<>\\\s]*')
        links = sorted({m.replace("\\/", "/").split("?")[0]
                        for m in re.findall(pat, html, re.IGNORECASE)
                        if "/show/" not in m})
        if not links:
            print("!! No episode links found on the page.")
            sys.exit(1)
        print(f"   found {len(links)} episode links on the page")

        client = make_client(login=False)

        def resolve(ep_path):
            try:
                d = raw_podcast(client, ep_path)
            except Exception:
                try:  # fallback: library method (loses podcast_artist)
                    d = as_dict(client.get_podcast_by_url(
                        f"https://play.radiojavan.com{ep_path}"))
                except Exception:
                    return None
            if not d or d == {"_value": None}:
                return None
            if not pick(d, "title", "name"):
                return None
            return episode_item(d, fallback_title=ep_path)

        nums = sorted(int(m) for m in
                      re.findall(re.escape(slug) + r'-(\d+)', " ".join(links),
                                 re.IGNORECASE)
                      if m.isdigit())
        # probe/resolve with the canonical permlink casing from the page
        probe_slug = slug
        if links:
            m0 = re.match(r'/podcast/(.+)-\d+', links[0])
            if m0:
                probe_slug = m0.group(1)
        probes = []
        if nums:
            have = set(nums)
            probes += [n for n in range(nums[0], nums[-1] + 1) if n not in have]
            probes += list(range(max(1, nums[0] - 15), nums[0]))
        if probes:
            print(f"   probing {len(probes)} candidate numbers: {probes}")
            extra = []
            for n in probes:
                item = resolve(f"/podcast/{probe_slug}-{n}")
                if item:
                    extra.append((f"/podcast/{probe_slug}-{n}", item))
            if extra:
                links = sorted({p for p, _ in extra} | set(links))
                print(f"   backfilled {len(extra)} episodes via API probe")

        items = []
        for i, ep_path in enumerate(links, 1):
            item = resolve(ep_path)
            if item is None:
                print(f"   [{i}/{len(links)}] FAILED: {ep_path}")
                items.append((ep_path.rsplit("/", 1)[-1], slug, None, None))
            else:
                print(f"   [{i}/{len(links)}] {item[1]} - {item[0]}")
                items.append(item)

        # pretty folder name: prefer RJ's own show permlink (correctly
        # cased, e.g. 'Gheramophone'), fall back to title-casing the slug
        show_name = None
        try:
            d0 = raw_podcast(client, links[0])
            sp = pick(d0, "show_permlink")
            if sp:
                show_name = cap(str(sp).replace("-", " "))
        except Exception:
            pass
        if not show_name:
            show_name = cap(slug.replace("-", " "))
        return show_name, items

    # --- Single podcast episode ---
    if "/podcast/" in url:
        client = make_client(login=False)
        ep_path = "/" + url.rstrip("/").split("/")[-1]
        try:
            d = raw_podcast(client, ep_path)
        except Exception:  # fallback: library method
            d = as_dict(client.get_podcast_by_url(url))
        if not d or d == {"_value": None}:
            print("!! Empty API response for this episode URL.")
            sys.exit(1)
        slug = url.rstrip("/").split("/")[-1]
        print(f"Type: podcast episode | {slug}")
        title, artist, link, q = episode_item(d, fallback_title=slug)
        # same folder-name convention as the show branch
        sp = pick(d, "show_permlink")
        if sp:
            folder = cap(str(sp).replace("-", " "))
        else:
            folder = cap(re.sub(r"-\d+$", "", slug).replace("-", " "))
        return folder, [(title, artist, link, q)]

    # --- Artist PODCASTS list page: no bulk API method - point to shows ---
    if re.search(r"/artist/[^/]+/podcasts", url):
        aslug = re.search(r"/artist/([^/]+)", url).group(1)
        client = make_client(login=False)
        artist = client.get_artist_by_url(
            f"https://play.radiojavan.com/artist/{aslug}")
        d = as_dict(artist)
        name = pretty_artist(aslug, pick(d, "name", "title"))
        shows = find_list(d, "podcasts") or []
        print(f"Type: artist podcasts | {name} | {len(shows)} show(s)")
        if not shows:
            print("!! The API listed no podcasts for this artist.")
            print("   Use show URLs directly:")
            print("   https://play.radiojavan.com/podcast/show/<slug>")
            sys.exit(1)
        print("   No bulk download exists for this page - download each show")
        print("   with its own URL:")
        for sh in shows:
            sd = as_dict(sh)
            plink = pick(sd, "permlink") or ""
            stitle = pick(sd, "name", "title") or plink
            print(f"   - {stitle}")
            print(f"     https://play.radiojavan.com/podcast/show/{plink}")
        sys.exit(1)

    # --- Library pages need login ---
    client = make_client(login="/library/" in url)

    if "/library/liked/songs" in url:
        songs = client.liked_songs()
        print(f"Type: liked songs | {len(songs)} songs")
        if not songs:
            print("!! liked_songs() returned nothing.")
            sys.exit(1)
        return "Liked Songs", song_items(songs)

    if "/library/podcasts/episodes" in url:
        print("!! The library has no API method for this page (confirmed:")
        print("   only get_podcast_by_id/url + catalog browsing exist).")
        print("   Use individual show URLs instead:")
        print("   https://play.radiojavan.com/podcast/show/<slug>")
        sys.exit(1)

    # --- Playlist ---
    if "/playlist/" in url:
        pl = client.get_music_playlist_by_url(url)
        if isinstance(pl, dict):
            title = pick(pl, "title", "name") or "playlist"
            songs = pick(pl, "songs", "tracks", "items") or []
        else:
            title, songs = pl.title, pl.songs
        print(f"Type: playlist | {title} | {len(songs)} songs")
        if not songs:
            print("!! API returned an empty songs list for this playlist.")
            describe("playlist", pl)
            sys.exit(1)
        return title, song_items(songs)

    # --- Single song ---
    if re.search(r"/song/", url):
        s = client.get_song_by_url(url)
        d = as_dict(s)
        if not d or d == {"_value": None}:
            print("!! Empty API response for this song URL.")
            sys.exit(1)
        link, q = media_link(d)
        artist = cap(pick(d, "artist") or "Unknown")
        raw = (pick(d, "song", "name") or pick(d, "title")
               or url.rstrip("/").split("/")[-1])
        title = clean_title(raw, artist)
        print(f"Type: single song | {artist} - {title}")
        return f"{artist} - {title}", [(title, artist, link, q)]

    # --- Album: search -> match -> get_album_by_id (bypasses the library's
    #     broken get_album_by_url attribute access on raw search results) ---
    if "/album/" in url:
        m = re.search(r"/album/([^/]+)", url)
        slug = m.group(1)
        query = slug.lower().replace("-", " ")
        print(f"Type: album | searching for '{query}'...")

        res = client.search(query)
        albums = find_list(as_dict(res), "albums") or []
        if not albums:
            print("!! Search returned no albums.")
            describe("search results", res)
            sys.exit(1)

        # same matching rule the library uses: artist AND name inside query
        target = None
        for alb in albums:
            a = as_dict(alb)
            artist = (pick(a, "artist") or "").lower()
            name = (pick(a, "album", "name", "title") or "").lower()
            if artist and name and artist in query and name in query:
                target = a
                break
        if target is None:
            target = as_dict(albums[0])
            print(f"   (no exact match - using first result: "
                  f"{pick(target, 'album', 'name', 'title')})")

        album_id = target.get("id")
        if album_id is None:
            print("!! Matched album has no id.")
            sys.exit(1)

        album = client.get_album_by_id(album_id)
        d = as_dict(album)
        tracks = find_list(d, "tracks", "songs", "items")
        if not tracks:
            describe("album", album)
            print("!! Track list not found - paste the schema back to me.")
            sys.exit(1)
        album_name = pick(d, "album", "name", "title") or slug
        album_artist = cap(pick(d, "artist") or pick(target, "artist") or "Unknown")
        title = f"{album_artist} - {album_name} (Album)"
        print(f"Type: album | {title} | {len(tracks)} tracks")
        return title, song_items(tracks)

    # --- Artist: /albums -> one subfolder per album;
    #     /songs  -> flat folder of all the artist's songs ---
    if "/artist/" in url:
        m = re.search(r"/artist/([^/]+)", url)
        aslug = m.group(1)

        if "/albums" not in url and "/songs" not in url:
            print("!! Artist URL without '/albums', '/songs' or '/podcasts'.")
            print("   Use one of:")
            print("   /artist/<slug>/albums     (subfolders per album)")
            print("   /artist/<slug>/songs      (flat folder of all songs)")
            print("   /artist/<slug>/podcasts   (lists the artist's shows)")
            sys.exit(1)

        client = make_client(login=False)
        artist = client.get_artist_by_url(
            f"https://play.radiojavan.com/artist/{aslug}")
        d = as_dict(artist)
        if not d or d == {"_value": None}:
            print("!! Empty API response for this artist URL.")
            sys.exit(1)
        # API echoes the slug as the name ('behnam+bani') - pretty-print it
        name = pretty_artist(aslug, pick(d, "name", "title"))

        # ---------- artist SONGS ----------
        if "/songs" in url:
            from urllib.parse import quote_plus

            # Fast path: the artist endpoint's own 'mp3s' already contains the
            # media links (the pydantic Artist model strips them down to ids,
            # so we ask the raw endpoint through the library's own request
            # plumbing - same headers/timeout, no hardcoded domain).
            raw_songs = []
            try:
                api_name = as_dict(client.private_request(
                    "artist", params=f"query={quote_plus(aslug)}")
                ).get("query") or name
                resp = client.private_request(
                    "artist", params=f"query={quote_plus(api_name)}")
                raw_songs = resp.json().get("mp3s") or []
            except Exception as e:
                print(f"   raw 'mp3s' path failed ({e}) - falling back to ids")

            if not raw_songs:
                # Fallback: ShortData entries from the model, one request each
                shorts = find_list(d, "songs") or []
                if not shorts:
                    print("!! No songs found for this artist.")
                    describe("artist", artist)
                    sys.exit(1)
                print(f"   resolving {len(shorts)} song ids individually...")
                for sh in shorts:
                    sid = as_dict(sh).get("id")
                    if sid is None:
                        continue
                    try:
                        raw_songs.append(as_dict(client.get_song_by_id(sid)))
                    except Exception as e:
                        print(f"   song id {sid}: FAILED - {e}")

            if not raw_songs:
                print("!! Artist songs list ended up empty.")
                sys.exit(1)

            # chronological order (RJ song ids increase over time)
            def _sort_key(s):
                try:
                    return int(pick(s, "id") or 0)
                except (TypeError, ValueError):
                    return 0
            raw_songs.sort(key=_sort_key)

            # dedupe by id, keep order
            seen_ids, songs = set(), []
            for s in raw_songs:
                sid = pick(s, "id")
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                songs.append(s)

            print(f"Type: artist songs | {name} | {len(songs)} songs")
            return f"{name} (Songs)", song_items(songs)

        # ---------- artist ALBUMS ----------
        albums = find_list(d, "albums", "latest_albums")
        if not albums:
            describe("artist", artist)
            print("!! Album list not found - paste the schema back to me.")
            sys.exit(1)
        print(f"Type: artist albums | {name} | {len(albums)} albums")

        items = []
        seen = {}
        for alb in albums:
            a = as_dict(alb)
            album_id = a.get("id")
            if album_id is None:
                print("   album entry with no id - SKIPPED")
                continue
            try:
                full = client.get_album_by_id(album_id)
            except Exception as e:
                print(f"   album id {album_id}: FAILED - {e}")
                continue
            fd = as_dict(full)
            tracks = find_list(fd, "tracks", "songs", "items") or []
            # real album name from the album DETAIL (same source the proven
            # single-album flow uses); dump entry fields only as fallback
            album_name = (pick(fd, "name", "album", "title")
                          or pick(a, "album", "name", "title")
                          or pick(a, "permlink")
                          or f"album {album_id}")

            # unique subfolder name per album (same convention as single albums)
            base = safe(f"{name} - {album_name} (Album)")
            seen[base] = seen.get(base, 0) + 1
            sub = base if seen[base] == 1 else f"{base} ({seen[base]})"

            print(f"   album: {album_name} ({len(tracks)} tracks) -> {sub}/")
            for it in song_items(tracks):
                items.append((sub, *it))

        if not items:
            print("!! No tracks collected from any album.")
            sys.exit(1)
        print(f"Total: {len(items)} songs across "
              f"{len({i[0] for i in items})} album folders")
        return f"{name} - Albums", items

    print("!! Unknown URL type. Supported patterns:")
    print("   /playlist/mp3/<id> | /library/liked/songs | /song/<slug> |")
    print("   /album/<slug> | /artist/<slug>/albums | /artist/<slug>/songs |")
    print("   /artist/<slug>/podcasts |")
    print("   /podcast/show/<slug> | /podcast/<slug>-<n>")
    sys.exit(1)


# ---------- download ----------

def download(title: str, items, out: pathlib.Path, naming: str = "index",
             cancel=None) -> None:
    """naming: 'index' -> 'NN - Artist - Title' | 'track' -> 'NN - Title'
              | 'plain' -> 'Artist - Title' | 'title' -> 'Title'

    items: 4-tuples (flat) or 5-tuples (subfolder, ...) for artist/albums.
    Numbering restarts inside each subfolder.

    cancel: optional zero-argument callable returning True to stop the loop
            between tracks (used by GUIs; the current file still finishes,
            and re-running skips existing files).
    """
    out.mkdir(parents=True, exist_ok=True)
    print(f"Saving to: {out.resolve()}\n")
    failed = []
    sub_counter = {}
    cancelled = False
    for i, entry in enumerate(items, 1):
        if cancel is not None and cancel():
            cancelled = True
            print(f"Cancelled after {i - 1} item(s).")
            break
        if len(entry) == 5:
            sub, song_title, artist, url, quality = entry
        else:
            sub, (song_title, artist, url, quality) = None, entry

        if not url:
            print(f"[{i:02d}] NO LINK for: {artist} - {song_title}")
            failed.append(f"{artist} - {song_title}")
            continue

        # numbering: restart per subfolder, else global counter
        if sub is not None:
            sub_counter[sub] = sub_counter.get(sub, 0) + 1
            n = sub_counter[sub]
        else:
            n = i

        if naming == "index":
            filename = safe(f"{n:02d} - {artist} - {song_title}")
        elif naming == "track":
            filename = safe(f"{n:02d} - {song_title}")
        elif naming == "plain":
            filename = safe(f"{artist} - {song_title}")
        else:
            filename = safe(song_title)

        folder = out
        if sub:
            folder = out / sub
            folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{filename}{ext_of(url)}"

        if path.exists() and path.stat().st_size > 0:
            print(f"[{i:02d}] skip (exists): {sub + '/' if sub else ''}{path.name}")
            continue
        print(f"[{i:02d}/{len(items)}] {sub + '/' if sub else ''}"
              f"{artist} - {song_title}  ({quality})")
        try:
            r = requests.get(url, stream=True, timeout=60)
            r.raise_for_status()
            tmp = path.with_suffix(path.suffix + ".part")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(64 * 1024):
                    f.write(chunk)
            tmp.rename(path)
        except Exception as e:
            print(f"       FAILED: {e} -- retrying in 5s...")
            time.sleep(5)
            try:
                r = requests.get(url, stream=True, timeout=60)
                r.raise_for_status()
                with open(path, "wb") as f:
                    for chunk in r.iter_content(64 * 1024):
                        f.write(chunk)
            except Exception as e2:
                print(f"       FAILED again: {e2}")
                failed.append(f"{artist} - {song_title}")
    print("\nDone!")
    if failed:
        print(f"Failed ({len(failed)}):")
        for n in failed:
            print(f"  - {n}")
        print("(Re-run the same command to retry only missing files.)")


def ext_of(url: str) -> str:
    return pathlib.Path(url.split("?")[0]).suffix or ".mp3"


# ---------- main ----------

def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    url = sys.argv[1]
    title, items = fetch(url)
    out = (pathlib.Path(sys.argv[2]) if len(sys.argv) > 2
           else pathlib.Path.cwd() / safe(title))
    if "/podcast/" in url:
        naming = "plain"       # "DJ PS - Gheramophone 24 (Old School).mp3"
    elif re.search(r"/song/", url):
        naming = "plain"       # "Sasy - Zakaria.mp3"
    elif "/album/" in url or "/albums" in url:
        naming = "track"       # "NN - Title" (artist lives in folder path)
    else:
        naming = "index"       # playlists / liked / artist songs:
                               # "NN - Artist - Title"
    download(title, items, out, naming=naming)


if __name__ == "__main__":
    main()
