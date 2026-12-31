"""Readers for common media-player playlist formats.

Every reader returns a list of playlists: [(playlist_title, [raw_entry, ...]), ...]
where raw_entry = {"artist": str|None, "title": str|None, "src": str}.

load_playlists() then fills in missing artist/title (file tags, then path guessing),
cleans titles and removes duplicates, so every format comes out the same way.

Supported:
  .wpl .zpl            Windows Media Player / Zune
  .xspf                VLC, Strawberry/Clementine, Amarok, Audacious
  .m3u .m3u8           almost everything (#EXTINF lines carry "Artist - Title")
  .pls                 Winamp and friends
  .asx .wax .wvx       Windows Media metafiles
  .xml (plist)         iTunes / Apple Music "Library.xml" export (many playlists in one file)
"""
import configparser
import json
import os
import plistlib
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urlparse
from xml.parsers.expat import ExpatError

SUPPORTED_EXTENSIONS = (".wpl", ".zpl", ".xspf", ".m3u", ".m3u8", ".pls", ".asx", ".wax", ".wvx", ".xml")


class PlaylistFormatError(Exception):
    pass


# --------------------------------------------------------------------------- helpers

def _local(tag):
    """'{namespace}Title' -> 'title' (also lowercases: ASX tags are case-insensitive)."""
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(el, name):
    for c in el:
        if _local(c.tag) == name and c.text and c.text.strip():
            return c.text.strip()
    return None


def _read_text(path):
    with open(path, "rb") as f:
        data = f.read()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _split_artist_title(text):
    """'Artist - Title' -> ('Artist', 'Title'); no separator -> (None, text)."""
    text = (text or "").strip()
    if not text:
        return None, None
    for sep in (" - ", " – ", " — "):
        if sep in text:
            a, t = text.split(sep, 1)
            if a.strip() and t.strip():
                return a.strip(), t.strip()
    return None, text


def _src_to_path(src):
    """Turn file:// URIs (XSPF, iTunes) into plain paths; leave other paths alone."""
    if src.lower().startswith("file:"):
        p = urlparse(src)
        path = unquote(p.path)
        if re.match(r"^/[A-Za-z]:/", path):  # file:///C:/Music/... -> C:/Music/...
            path = path[1:]
        return path
    return unquote(src) if "%" in src else src


# --------------------------------------------------------------------------- readers

def read_wpl(path):
    root = ET.parse(path).getroot()
    head_title = None
    for el in root.iter():
        if _local(el.tag) == "title" and el.text and el.text.strip():
            head_title = el.text.strip()
            break
    entries = []
    for el in root.iter():
        if _local(el.tag) == "media":
            entries.append({
                "artist": el.get("trackArtist") or el.get("albumArtist"),
                "title": el.get("trackTitle"),
                "src": el.get("src", ""),
            })
    return [(head_title, entries)]


def read_xspf(path):
    root = ET.parse(path).getroot()
    entries = []
    for el in root.iter():
        if _local(el.tag) == "track":
            entries.append({
                "artist": _child_text(el, "creator"),
                "title": _child_text(el, "title"),
                "src": _child_text(el, "location") or "",
            })
    return [(_child_text(root, "title"), entries)]


def read_m3u(path):
    title, entries, pending = None, [], None
    for line in _read_text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            upper = line.upper()
            if upper.startswith("#EXTINF:"):
                # #EXTINF:123,Artist - Title   (attributes like tvg-id="x" may sit before the comma)
                info = line.split(",", 1)[1] if "," in line else ""
                pending = _split_artist_title(info)
            elif upper.startswith("#PLAYLIST:"):
                title = line.split(":", 1)[1].strip() or None
            continue
        artist, ttl = pending or (None, None)
        entries.append({"artist": artist, "title": ttl, "src": line})
        pending = None
    return [(title, entries)]


def read_pls(path):
    cp = configparser.RawConfigParser(strict=False, interpolation=None)
    cp.optionxform = str.lower
    cp.read_string(_read_text(path))
    if not cp.has_section("playlist"):
        sec = next(iter(cp.sections()), None)
        if sec is None:
            raise PlaylistFormatError("no [playlist] section")
    else:
        sec = "playlist"
    nums = sorted(int(k[4:]) for k in cp.options(sec) if re.fullmatch(r"file\d+", k))
    entries = []
    for n in nums:
        artist, ttl = _split_artist_title(cp.get(sec, f"title{n}", fallback=""))
        entries.append({"artist": artist, "title": ttl, "src": cp.get(sec, f"file{n}")})
    return [(None, entries)]


def read_asx(path):
    text = _read_text(path)
    # ASX is often sloppy "XML": lowercase tags/attrs aren't guaranteed, & unescaped, etc.
    text = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#)", "&amp;", text)
    root = ET.fromstring(text)
    entries = []
    for el in root.iter():
        if _local(el.tag) != "entry":
            continue
        href = ""
        for c in el:
            if _local(c.tag) == "ref":
                href = next((v for k, v in c.attrib.items() if k.lower() == "href"), "")
                break
        entries.append({"artist": _child_text(el, "author"), "title": _child_text(el, "title"), "src": href})
    return [(_child_text(root, "title"), entries)]


ITUNES_SKIP_KINDS = ("Master", "Folder")


def read_itunes(path):
    with open(path, "rb") as f:
        lib = plistlib.load(f)
    tracks = lib.get("Tracks", {})
    playlists = []
    for pl in lib.get("Playlists", []):
        if any(pl.get(k) for k in ITUNES_SKIP_KINDS) or pl.get("Distinguished Kind") or pl.get("Visible") is False:
            continue  # "Library", "Music", "Podcasts", folders, hidden lists
        entries = []
        for item in pl.get("Playlist Items", []):
            t = tracks.get(str(item.get("Track ID"))) or tracks.get(item.get("Track ID"))
            if not t or t.get("Podcast") or t.get("Movie") or t.get("TV Show"):
                continue
            entries.append({
                "artist": t.get("Artist") or t.get("Album Artist"),
                "title": t.get("Name"),
                "src": t.get("Location", ""),
            })
        if entries:
            playlists.append((pl.get("Name"), entries))
    return playlists


def detect_format(path):
    ext = os.path.splitext(path)[1].lower()
    by_ext = {
        ".wpl": "wpl", ".zpl": "wpl", ".xspf": "xspf", ".m3u": "m3u", ".m3u8": "m3u",
        ".pls": "pls", ".asx": "asx", ".wax": "asx", ".wvx": "asx",
    }
    if ext in by_ext:
        return by_ext[ext]
    # Unknown extension or .xml: look at the content
    with open(path, "rb") as f:
        head = f.read(4096).decode("utf-8", "replace").lstrip("\ufeff \t\r\n")
    low = head.lower()
    if "<plist" in low or "<!doctype plist" in low:
        return "itunes"
    if "xspf.org" in low or "<playlist" in low:
        return "xspf"
    if "<smil" in low:
        return "wpl"
    if "<asx" in low:
        return "asx"
    if low.startswith("[playlist]"):
        return "pls"
    if low.startswith("#extm3u"):
        return "m3u"
    raise PlaylistFormatError(f"unrecognized playlist format: {path}")


READERS = {"wpl": read_wpl, "xspf": read_xspf, "m3u": read_m3u, "pls": read_pls,
           "asx": read_asx, "itunes": read_itunes}


# --------------------------------------------------------------------------- tag reading

class TagReader:
    """Reads artist/title from the audio files themselves (mutagen if installed, else ffprobe)."""

    def __init__(self, enabled=True, music_root=None):
        self.music_root = os.path.expanduser(music_root) if music_root else None
        self.backend = None
        self.files_read = 0
        if not enabled:
            return
        try:
            import mutagen  # noqa: F401
            self.backend = "mutagen"
        except ImportError:
            if shutil.which("ffprobe"):
                self.backend = "ffprobe"

    def resolve(self, src, playlist_dir):
        """Find the audio file on this machine, if possible."""
        if not src or re.match(r"^[a-z]+://", src, re.I) and not src.lower().startswith("file:"):
            return None  # streams/URLs
        raw = _src_to_path(src).replace("\\", "/")
        candidates = []
        if os.path.isabs(raw):
            candidates.append(raw)
        else:
            candidates.append(os.path.normpath(os.path.join(playlist_dir, raw)))
        if self.music_root:
            # Windows/other-machine paths: try the last 1-4 path parts under --music-root
            parts = [p for p in raw.split("/") if p and p not in ("..", ".") and not re.fullmatch(r"[A-Za-z]:", p)]
            for n in range(min(4, len(parts)), 0, -1):
                candidates.append(os.path.join(self.music_root, *parts[-n:]))
        for c in candidates:
            if os.path.isfile(c):
                return c
        return None

    def read(self, src, playlist_dir):
        if not self.backend:
            return None, None
        path = self.resolve(src, playlist_dir)
        if not path:
            return None, None
        try:
            if self.backend == "mutagen":
                import mutagen
                f = mutagen.File(path, easy=True)
                tags = (f.tags or {}) if f else {}
                artist = (tags.get("artist") or tags.get("albumartist") or [None])[0]
                title = (tags.get("title") or [None])[0]
            else:
                out = subprocess.run(
                    ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", path],
                    capture_output=True, text=True, timeout=15,
                ).stdout
                tags = {k.lower(): v for k, v in json.loads(out or "{}").get("format", {}).get("tags", {}).items()}
                artist = tags.get("artist") or tags.get("album_artist")
                title = tags.get("title")
        except Exception:
            return None, None
        self.files_read += 1
        return (artist or "").strip() or None, (title or "").strip() or None


# --------------------------------------------------------------------------- normalizing

# Unambiguous track numbers: "01 - X", "1. X", "02_X", "03 X", "2-03 X". Not "99 Problems" or "7 Rings".
_TRACK_NO_RE = re.compile(r"^(?:\d{1,2}-\d{2}\s+|\d{1,3}\s*[-.)]+\s+|\d{1,3}\s+-\s*|0\d+[\s._-]+)(?=\S)")
# File names also use a bare "12 X"; only believe plausible track numbers.
_FILE_TRACK_NO_RE = re.compile(r"^[1-4]\d[\s._-]+(?=\S)")
# "Artist - Album - 02 Title"
_FILE_PREFIX_RE = re.compile(r"^.*?-\s*[0-4]\d[\s.-]+(?=\S)")
_MUSIC_ROOTS = {"music", "my music", "musik", "meine musik", "eigene musik", "itunes media", "itunes music"}


def clean_title_text(title):
    """Removes leading track numbers and fixes duplicated words in titles."""
    title = _TRACK_NO_RE.sub("", title.strip()).strip()
    words = title.split()
    half = len(words) // 2
    if len(words) >= 4 and len(words) % 2 == 0 and words[:half] == words[half:]:
        title = " ".join(words[:half])
    return title


def guess_from_path(src):
    """..\\Artist\\Album\\01 - Title.mp3 -> ('Artist', 'Title')."""
    parts = [p for p in _src_to_path(src).replace("\\", "/").split("/")
             if p and p not in ("..", ".") and not re.fullmatch(r"[A-Za-z]:", p)]
    # Everything up to the music library folder says nothing about the artist
    roots = [i for i, p in enumerate(parts[:-1]) if p.lower() in _MUSIC_ROOTS]
    if roots:
        parts = parts[roots[-1] + 1:]
    if len(parts) >= 3:
        artist = parts[-3]
    else:
        artist = parts[0] if roots and len(parts) == 2 else None  # Music/Artist/song.mp3
    title = None
    if parts:
        raw_file, _ = os.path.splitext(parts[-1])
        title = _FILE_TRACK_NO_RE.sub("", _FILE_PREFIX_RE.sub("", raw_file))
    return artist, title


_STREAM_RE = re.compile(r"^(https?|mms|mmsh|rtsp|rtmp|udp|rtp)://", re.I)


def finalize(raw_entries, playlist_dir, tag_reader):
    """Fill gaps (playlist metadata > file tags > path), clean titles, de-duplicate."""
    seen, out = set(), []
    for e in raw_entries:
        artist, title, src = e.get("artist"), e.get("title"), e.get("src") or ""
        if _STREAM_RE.match(src):
            continue  # internet radio / video streams, not songs
        if (not artist or not title) and tag_reader:
            t_artist, t_title = tag_reader.read(src, playlist_dir)
            artist, title = artist or t_artist, title or t_title
        if not artist or not title:
            p_artist, p_title = guess_from_path(src)
            artist, title = artist or p_artist, title or p_title
        if not title:
            continue
        title = clean_title_text(title)
        artist = (artist or "").strip()
        key = (artist.lower(), title.lower())
        if key not in seen:
            seen.add(key)
            out.append({"artist": artist, "title": title, "src": src})
    return out


def load_playlists(path, tag_reader=None):
    """Returns [(title, entries)] for any supported file; title falls back to the file name."""
    fmt = detect_format(path)
    fallback, _ = os.path.splitext(os.path.basename(path))
    playlist_dir = os.path.dirname(os.path.abspath(path))
    result = []
    try:
        playlists = READERS[fmt](path)
    except (configparser.Error, ExpatError, plistlib.InvalidFileException) as e:
        raise PlaylistFormatError(f"malformed {fmt} file: {e}") from e
    for title, raw in playlists:
        result.append((title or fallback, finalize(raw, playlist_dir, tag_reader)))
    return result


def find_playlist_files(folder):
    files = []
    for f in sorted(os.listdir(folder)):
        p = os.path.join(folder, f)
        if not os.path.isfile(p) or not f.lower().endswith(SUPPORTED_EXTENSIONS):
            continue
        if f.lower().endswith(".xml"):
            try:
                if detect_format(p) != "itunes":
                    continue  # random XML files in the folder
            except (PlaylistFormatError, OSError):
                continue
        files.append(p)
    return files


# --------------------------------------------------------------------------- writing (for merging)

def write_playlist(path, title, entries):
    """Writes .wpl, .xspf or .m3u/.m3u8 depending on the extension."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".m3u", ".m3u8"):
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"#EXTM3U\n#PLAYLIST:{title}\n")
            for e in entries:
                label = f"{e['artist']} - {e['title']}" if e["artist"] else e["title"]
                f.write(f"#EXTINF:-1,{label}\n{e['src'] or label}\n")
        return
    if ext == ".xspf":
        ns = "http://xspf.org/ns/0/"
        root = ET.Element("playlist", {"version": "1", "xmlns": ns})
        ET.SubElement(root, "title").text = title
        tl = ET.SubElement(root, "trackList")
        for e in entries:
            t = ET.SubElement(tl, "track")
            if e["src"]:
                ET.SubElement(t, "location").text = e["src"]
            if e["artist"]:
                ET.SubElement(t, "creator").text = e["artist"]
            ET.SubElement(t, "title").text = e["title"]
        ET.indent(root)
        with open(path, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n")
        return
    # default: WPL
    smil = ET.Element("smil")
    head = ET.SubElement(smil, "head")
    ET.SubElement(head, "title").text = title
    seq = ET.SubElement(ET.SubElement(smil, "body"), "seq")
    for e in entries:
        attrs = {"src": e["src"], "trackTitle": e["title"]}
        if e["artist"]:
            attrs["trackArtist"] = e["artist"]
        ET.SubElement(seq, "media", attrs)
    ET.indent(smil)
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?wpl version="1.0"?>\n' + ET.tostring(smil, encoding="unicode") + "\n")
