#!/usr/bin/env python3
"""
Cover art downloader with multiple fallback sources.
Usage:
  python3 get_cover.py <track.mp3>                 # single file
  python3 get_cover.py --force <track.mp3>         # overwrite existing cover
  python3 get_cover.py --artist "Sandra" <dir>     # batch, filter by artist
  python3 get_cover.py --artist "Sandra" --force <dir>  # batch + overwrite

Sources (tried in priority order):
  1. Manual — adjacent .jpg/.png file next to the MP3
  2. Deezer API (free, no key)
  3. iTunes API (free, no key)
  4. Cover Art Archive via MusicBrainz (free, no key)
  5. Discogs API (free, no key)
  6. Bing Image Search (web scraping, no key)

Query sanitization: dirty ID3 tags are cleaned before searching
(e.g. "[muzmo.ru]", leading track numbers, OST prefixes).
"""

import argparse, json, os, re, struct, subprocess, sys, tempfile, unicodedata
import urllib.request, urllib.parse
from mutagen.id3 import ID3, APIC
from mutagen.flac import FLAC, Picture

# Cover normalization policy (same as scripts/cover_check/apply_fixes.py):
# longest side <= MAX_SIDE px, aspect ratio kept, no cropping, JPEG output.
MAX_SIDE = 2000
MAX_BYTES = 2 * 1024 * 1024

USER_AGENT = "SelfhostMusic/1.0 (selfhost-music; roman-redl@github)"
MUSICBRAINZ_AGENT = "SelfhostMusic/1.0 (roman-redl@github)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


# ============================================================
#  Query sanitization — clean dirty ID3 tags before API search
# ============================================================


def sanitize_query(artist, title):
    """Remove common garbage patterns from artist/title for better search results."""
    # Strip [site.ru] wrappers from both fields
    artist = re.sub(r"\[.*?\]", "", artist)
    title = re.sub(r"\[.*?\]", "", title)

    # Remove leading track numbers: "16. ", "01 - "
    artist = re.sub(r"^\d+[\.\-\)]\s*", "", artist)
    title = re.sub(r"^\d+[\.\-\)]\s*", "", title)

    # Remove "OST <show>" prefix — real artist is usually after a dash
    # "OST Shingeki no kyojin Attack On Titan - Sawano Hiroyuki [EMA ]"
    # -> keep "Sawano Hiroyuki"
    m = re.match(
        r"OST\s+.+?\s+-\s+(.+)", artist, re.IGNORECASE
    )
    if m:
        artist = m.group(1)

    # Collapse whitespace
    artist = re.sub(r"\s+", " ", artist).strip()
    title = re.sub(r"\s+", " ", title).strip()

    # Remove trailing empty after cleanup
    if not artist or not title:
        return None, None

    return artist, title


# ============================================================
#  Source functions — each returns a cover URL or None
# ============================================================


def manual_cover(filepath):
    """Read cover from adjacent .jpg/.png file. Returns raw bytes or None."""
    base = os.path.splitext(filepath)[0]
    for ext in (".jpg", ".jpeg", ".png"):
        cover_path = base + ext
        if os.path.exists(cover_path):
            try:
                with open(cover_path, "rb") as f:
                    data = f.read()
                if len(data) > 1000:
                    return data
            except Exception:
                pass
    return None


def deezer_search(artist, title):
    """Search Deezer for album art URL."""
    query = f"{artist} {title}"
    try:
        url = (
            "https://api.deezer.com/search?"
            f"q={urllib.parse.quote(query)}&limit=3"
        )
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        for item in data.get("data", []):
            alb = item.get("album", {})
            cover = (
                alb.get("cover_xl")
                or alb.get("cover_big")
                or alb.get("cover_medium")
            )
            if cover:
                art_name = item.get("artist", {}).get("name", "").lower()
                if artist.lower() in art_name or art_name in artist.lower():
                    return cover
    except Exception:
        pass
    return None


_APOSTROPHES = str.maketrans({c: "'" for c in "’ʼ‘`"})
_CYRILLIC_RE = re.compile(r"[Ѐ-ӿ]")
_TRAILING_BRACKETS_RE = re.compile(r"\s*[\(\[][^()\[\]]*[\)\]]\s*$")


def has_cyrillic(text):
    return bool(_CYRILLIC_RE.search(text or ""))


def normalize_name(name):
    """Normalize a name for exact comparison (not fuzzy): NFC, casefold,
    apostrophe variants -> ', ё -> е, collapsed whitespace."""
    name = unicodedata.normalize("NFC", name or "").translate(_APOSTROPHES)
    return re.sub(r"\s+", " ", name.casefold().replace("ё", "е")).strip()


def _contains_words(a, b):
    """True if a is inside b or b is inside a, on word boundaries."""
    if not a or not b:
        return False
    return bool(
        re.search(rf"(?<!\w){re.escape(a)}(?!\w)", b)
        or re.search(rf"(?<!\w){re.escape(b)}(?!\w)", a)
    )


_ARTIST_SEPARATORS_RE = re.compile(
    r"\s*(?:;|,|&|/|(?<!\w)(?:feat|ft|featuring|with)\b\.?)\s*"
)


def _artist_parts(name):
    """Normalized artist name split into collaborators ('A & B', 'A feat. B').
    'and' / 'и' / 'x' are NOT separators: 'Паша и Лена' is one act."""
    parts = _ARTIST_SEPARATORS_RE.split(normalize_name(name))
    return {p for p in parts if p}


def artist_matches(wanted, found):
    """Exact match after normalization: the whole names are equal, or a
    collaborator of one equals a collaborator of the other. Plain substring
    containment is not used ('Лена' must not match 'Паша и Лена')."""
    return bool(_artist_parts(wanted) & _artist_parts(found))


def title_matches(wanted, track_name):
    """Same as artist_matches, but trailing '(Remastered 2011)' / '[Live]'
    suffixes are stripped from the iTunes track/album name first."""
    track_name = track_name or ""
    while True:
        stripped = _TRAILING_BRACKETS_RE.sub("", track_name)
        if stripped == track_name:
            break
        track_name = stripped
    return _contains_words(normalize_name(wanted), normalize_name(track_name))


def _itunes_query(term, country):
    """One iTunes Search API call. Returns the list of results ([] on error)."""
    params = {"term": term, "entity": "song", "limit": 10, "media": "music"}
    if country:
        params["country"] = country
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read()).get("results", [])
    except Exception:
        return []


def itunes_search(artist, title):
    """Search iTunes for artwork URL.

    Cyrillic artist/title: the ru store first, then the default store. In each
    store: artist+title query, then (if no matching item) title only. An item
    is accepted only if both artist (collaborator-wise equality) and track or
    album title (containment on word boundaries) match after normalization.
    """
    countries = ["ru", None] if has_cyrillic(artist) or has_cyrillic(title) else [None]
    for country in countries:
        for term in (f"{artist} {title}", title):
            for item in _itunes_query(term, country):
                cover = item.get("artworkUrl100", "")
                if (
                    cover
                    and artist_matches(artist, item.get("artistName", ""))
                    and (
                        title_matches(title, item.get("trackName", ""))
                        # the library names albums after tracks, and a track
                        # may share its name with the real album
                        or title_matches(title, item.get("collectionName", ""))
                    )
                ):
                    return cover.replace("100x100", "1000x1000")
    return None


def cover_art_archive_search(artist, title):
    """Search MusicBrainz -> get release MBID -> fetch cover from Cover Art Archive."""
    try:
        query = f'artist:"{artist}" AND recording:"{title}"'
        mb_url = (
            "https://musicbrainz.org/ws/2/recording/?"
            f"query={urllib.parse.quote(query)}&fmt=json&limit=3"
        )
        req = urllib.request.Request(mb_url, headers={"User-Agent": MUSICBRAINZ_AGENT})
        with urllib.request.urlopen(req, timeout=10) as r:
            mb_data = json.loads(r.read())

        mbids = []
        for rec in mb_data.get("recordings", []):
            for rel in rec.get("releases", []):
                mbid = rel.get("id")
                if mbid and mbid not in mbids:
                    mbids.append(mbid)
                    if len(mbids) >= 3:
                        break
            if len(mbids) >= 3:
                break

        for mbid in mbids:
            caa_url = f"https://coverartarchive.org/release/{mbid}/front"
            try:
                req = urllib.request.Request(
                    caa_url, headers={"User-Agent": MUSICBRAINZ_AGENT}
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    if r.status == 200 and r.headers.get(
                        "Content-Type", ""
                    ).startswith("image/"):
                        return caa_url
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    continue
                raise
    except Exception:
        pass
    return None


def discogs_search(artist, title):
    """Search Discogs for cover art URL."""
    token = os.environ.get("DISCOGS_TOKEN")
    query = f"{artist} {title}"
    try:
        url = (
            "https://api.discogs.com/database/search?"
            f"q={urllib.parse.quote(query)}&type=release&per_page=3"
        )
        headers = {"User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = f"Discogs token={token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        for item in data.get("results", []):
            cover = item.get("cover_image")
            if cover:
                return cover
    except Exception:
        pass
    return None


def bing_image_search(artist, title):
    """Search Bing Images for cover art. Returns direct image URL or None."""
    query = f"{artist} {title}"
    try:
        bing_url = (
            "https://www.bing.com/images/async?"
            f"q={urllib.parse.quote(query)}&first=1&count=3&mmasync=1"
        )
        referer = (
            "https://www.bing.com/images/search?q="
            + urllib.parse.quote(query)
        )
        req = urllib.request.Request(
            bing_url,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.5",
                "Referer": referer,
            },
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            html = r.read().decode("utf-8", errors="ignore")

        # Strategy 1: extract original image URLs from murl fields
        murls = re.findall(r"murl&quot;:&quot;([^&]+)", html)
        if murls:
            return urllib.parse.unquote(murls[0])

        # Strategy 2: construct full-size URL from Bing thumbnail ID
        thumb_ids = re.findall(r"th\?id=([A-Za-z0-9.~_%-]+)", html)
        if thumb_ids:
            return f"https://www.bing.com/th?id={thumb_ids[0]}&pid=ImgRaw"

    except Exception:
        pass
    return None


# ============================================================
#  Helpers
# ============================================================


def download_cover(url):
    """Download cover image bytes from URL. Returns bytes or None."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read()
            if len(data) > 1000:
                return data
    except Exception:
        pass
    return None


def fetch_cover(url):
    """Download a cover and normalize it. Returns embeddable bytes or None."""
    data = download_cover(url)
    return normalize_cover(data) if data else None


def _is_jpeg(data):
    return data[:3] == b"\xff\xd8\xff"


def _is_png(data):
    return data[:8] == b"\x89PNG\r\n\x1a\n"


def _human(n):
    return f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{n / 1024:.0f} KB"


def _image_size(data):
    """Pure-Python (width, height) of a JPEG or PNG, or None if unreadable.
    Ignores EXIF orientation (fine for a size check)."""
    try:
        if _is_png(data):
            if data[12:16] != b"IHDR":
                return None
            w, h = struct.unpack(">II", data[16:24])
        elif _is_jpeg(data):
            i, n = 2, len(data)
            while i + 4 <= n:
                if data[i] != 0xFF:
                    i += 1
                    continue
                m = data[i + 1]
                if m == 0xFF:  # fill byte
                    i += 1
                    continue
                if m == 0x01 or 0xD0 <= m <= 0xD8:  # markers without payload
                    i += 2
                    continue
                if m in (0xD9, 0xDA):  # EOI / SOS reached before any SOFn
                    return None
                if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                    break
                i += 2 + struct.unpack(">H", data[i + 2 : i + 4])[0]
            else:
                return None
        else:
            return None
    except Exception:
        return None
    return (w, h) if w > 0 and h > 0 else None


def _probe_size(path):
    """Return (width, height) of the first video stream via ffprobe."""
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0", path,
        ],
        capture_output=True, timeout=60, check=True,
    ).stdout.decode("ascii", "ignore").strip()
    w, h = out.splitlines()[0].split(",")[:2]
    return int(w), int(h)


def normalize_cover(data):
    """Normalize cover bytes before embedding. Returns bytes or None.

    Policy: longest side <= MAX_SIDE, aspect ratio kept, no cropping, JPEG.
    JPEG/PNG that already fit (side <= MAX_SIDE and size <= MAX_BYTES) are
    returned unchanged (no generation loss; sizes read in pure Python, so
    ffmpeg is not needed). Everything else is re-encoded to JPEG with ffmpeg.
    If ffmpeg/ffprobe is missing or fails, a warning is printed and JPEG/PNG
    up to MAX_BYTES are embedded as they are; anything else gives None
    (a file ffmpeg cannot decode is never passed through).
    """
    is_jp = _is_jpeg(data) or _is_png(data)
    size = _image_size(data) if is_jp else None
    if size and max(size) <= MAX_SIDE and len(data) <= MAX_BYTES:
        return data
    try:
        with tempfile.TemporaryDirectory(prefix="getcover-") as tmp:
            src = os.path.join(tmp, "in.bin")
            dst = os.path.join(tmp, "out.jpg")
            with open(src, "wb") as f:
                f.write(data)
            w, h = size or _probe_size(src)
            if is_jp and max(w, h) <= MAX_SIDE and len(data) <= MAX_BYTES:
                return data
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y", "-i", src, "-frames:v", "1",
                    "-vf",
                    f"scale='min({MAX_SIDE},iw)':'min({MAX_SIDE},ih)'"
                    ":force_original_aspect_ratio=decrease",
                    "-q:v", "2", dst,
                ],
                capture_output=True, timeout=120, check=True,
            )
            with open(dst, "rb") as f:
                out = f.read()
            if not _is_jpeg(out):
                raise ValueError("ffmpeg produced no JPEG output")
            ow, oh = _image_size(out) or _probe_size(dst)
            print(
                f"  Re-encoded cover: {_human(len(data))} {w}x{h} -> "
                f"{_human(len(out))} {ow}x{oh}"
            )
            return out
    except Exception as e:
        detail = e
        if isinstance(e, subprocess.CalledProcessError):
            detail = (e.stderr or b"").decode("utf-8", "ignore").strip()[-200:] or e
        print(f"  WARNING: cover normalization failed: {detail}", file=sys.stderr)
        # ffmpeg itself rejected a file whose header we could not read: undecodable
        undecodable = size is None and isinstance(e, subprocess.CalledProcessError)
        if is_jp and len(data) <= MAX_BYTES and not undecodable:
            print("  WARNING: embedding original cover bytes unchanged", file=sys.stderr)
            return data
        return None


def embed_cover(filepath, image_data):
    """Embed JPEG/PNG cover art into MP3 or FLAC. Removes existing covers first."""
    mime = "image/jpeg"
    if image_data[:4] == b"\x89PNG":
        mime = "image/png"

    ext = os.path.splitext(filepath)[1].lower()
    try:
        if ext == ".flac":
            audio = FLAC(filepath)
            audio.clear_pictures()
            pic = Picture()
            pic.type = 3  # front cover
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = image_data
            audio.add_picture(pic)
            audio.save()
            return True

        audio = ID3(filepath)
        for apic in audio.getall("APIC"):
            del audio[apic.HashKey]
        audio.add(
            APIC(encoding=3, mime=mime, type=3, desc="Cover", data=image_data)
        )
        audio.save()
        return True
    except Exception as e:
        print(f"  Error embedding: {e}", file=sys.stderr)
        return False


def has_cover(filepath):
    """Return True if file already has embedded cover art."""
    try:
        ext = os.path.splitext(filepath)[1].lower()
        if ext == ".flac":
            return len(FLAC(filepath).pictures) > 0
        audio = ID3(filepath)
        return len(audio.getall("APIC")) > 0
    except Exception:
        return False


def parse_filename(filepath):
    """Parse 'Artist - Title.ext' from filename."""
    name = os.path.splitext(os.path.basename(filepath))[0]
    if " - " in name:
        return name.split(" - ", 1)
    return name, name


def get_track_tags(filepath):
    """Get artist/title from tags (ID3 or FLAC Vorbis), fall back to filename parsing."""
    ext = os.path.splitext(filepath)[1].lower()
    try:
        if ext == ".flac":
            audio = FLAC(filepath)
            artist = title = None
            if audio.get("artist"):
                artist = str(audio["artist"][0])
            if audio.get("title"):
                title = str(audio["title"][0])
            if artist and title:
                return artist, title
        else:
            audio = ID3(filepath)
            artist = title = None
            for tag in audio.getall("TPE1"):
                artist = str(tag)
            for tag in audio.getall("TIT2"):
                title = str(tag)
            if artist and title:
                return artist, title
    except Exception:
        pass
    return parse_filename(filepath)


# ============================================================
#  Core processing
# ============================================================


def process_file(filepath, force=False):
    """Download and embed cover for a single MP3/FLAC file.
    Returns True if cover was embedded, False otherwise.
    """
    # Manual cover (adjacent .jpg/.png) is an explicit user instruction —
    # it applies even when the file already has an embedded cover.
    manual_data = manual_cover(filepath)
    if manual_data:
        # An unusable manual cover stops the run (no online fallback), so the
        # watcher sees a failure and keeps the user's image.
        cover = normalize_cover(manual_data)
        if cover is None:
            print("  SKIP: manual cover unusable (cannot normalize, ffmpeg failed or not an image)")
            return False
        if embed_cover(filepath, cover):
            print(f"  COVER: manual ({len(cover)} bytes)")
            return True
        print("  SKIP: manual cover unusable (embedding failed)")
        return False

    if not force and has_cover(filepath):
        print("  SKIP: already has cover (use --force to overwrite)")
        return False

    raw_artist, raw_title = get_track_tags(filepath)
    artist, title = sanitize_query(raw_artist, raw_title)

    if artist != raw_artist or title != raw_title:
        print(f"  Tags: {raw_artist} - {raw_title}")
        print(f"  Clean: {artist} - {title}")
    else:
        print(f"  Track: {artist} - {title}")

    if not artist or not title:
        print("  SKIP: cannot determine artist/title after sanitization")
        return False

    # 1. Manual cover — handled at the top of this function (highest priority)

    # 2–6. API + web sources in priority order
    sources = [
        ("Deezer", deezer_search),
        ("iTunes", itunes_search),
        ("Cover Art Archive", cover_art_archive_search),
        ("Discogs", discogs_search),
        ("Bing Images", bing_image_search),
    ]

    for name, func in sources:
        url = func(artist, title)
        if url:
            data = fetch_cover(url)
            if data:
                if embed_cover(filepath, data):
                    print(f"  COVER: {name} ({len(data)} bytes)")
                    return True
        print(f"  No match: {name}")

    # Retry with raw (unsanitized) query if sanitized query failed
    if (artist != raw_artist or title != raw_title) and raw_artist and raw_title:
        print(f"  Retrying with raw tags: {raw_artist} - {raw_title}")
        for name, func in sources:
            url = func(raw_artist, raw_title)
            if url:
                data = fetch_cover(url)
                if data:
                    if embed_cover(filepath, data):
                        print(f"  COVER: {name} [{len(data)} bytes] (raw tags)")
                        return True

    print("  No cover found (all sources exhausted)")
    return False


# ============================================================
#  Main
# ============================================================


def main():
    parser = argparse.ArgumentParser(
        description="Download and embed cover art for MP3/FLAC files"
    )
    parser.add_argument("path", help="MP3/FLAC file or directory of files")
    parser.add_argument(
        "--force", action="store_true", help="Overwrite existing cover art"
    )
    parser.add_argument(
        "--artist",
        help="Only process tracks by this artist (batch mode, case-insensitive substring match)",
    )
    args = parser.parse_args()

    if not os.path.exists(args.path):
        print(f"ERROR: {args.path} not found", file=sys.stderr)
        sys.exit(1)

    if os.path.isdir(args.path):
        tracks = []
        for root, _dirs, files in os.walk(args.path):
            for f in files:
                if f.lower().endswith((".mp3", ".flac")):
                    tracks.append(os.path.join(root, f))

        if not tracks:
            print(f"No MP3/FLAC files found in {args.path}")
            sys.exit(0)

        if args.artist:
            before = len(tracks)
            tracks = [
                fp
                for fp in tracks
                if args.artist.lower() in get_track_tags(fp)[0].lower()
            ]
            print(
                f"Artist filter '{args.artist}': {len(tracks)}/{before} tracks match"
            )

        print(f"Processing {len(tracks)} file(s)...")
        ok = 0
        for fp in tracks:
            print(f"\n{fp}")
            if process_file(fp, force=args.force):
                ok += 1
        print(f"\nDone: {ok}/{len(tracks)} covers embedded")
        sys.exit(0 if ok == len(tracks) else 1)
    else:
        sys.exit(0 if process_file(args.path, force=args.force) else 1)


if __name__ == "__main__":
    main()
