#!/usr/bin/env python3
import argparse
from xml.etree.ElementTree import ParseError as ET_ParseError
import csv
import json
import logging
import math
import os
import re
import sys
import time
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
import requests
import spotipy

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))  # playlist_formats.py lives next to this file
from playlist_formats import (  # noqa: E402
    SUPPORTED_EXTENSIONS, PlaylistFormatError, TagReader, find_playlist_files, load_playlists,
)
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from spotipy.oauth2 import SpotifyOAuth, SpotifyClientCredentials


class RateLimited(Exception):
    """Spotify said stop (quota/long rate limit), or we're still inside a recorded cooldown."""

    def __init__(self, until, reason=""):
        self.until = until
        self.reason = reason
        super().__init__(f"{reason or 'rate limited'} until {fmt_time(until)}")


class BudgetExhausted(RateLimited):
    """Our own rolling 24h request budget is used up (stops *before* Spotify locks us out)."""


def fmt_time(ts):
    return datetime.fromtimestamp(ts).strftime("%a %d.%m. %H:%M")


class SpotifyRateLimiter(HTTPAdapter):
    """Transport adapter that every api.spotify.com request goes through.

    - spaces requests at least `min_interval` seconds apart
    - enforces a rolling 24h request budget, persisted across runs
    - 429 with a short Retry-After: waits and retries
    - 429 with QUOTA_EXCEEDED or a long Retry-After: records the cooldown and raises RateLimited;
      later runs refuse to send anything until the cooldown has passed
    - timeouts / connection errors / 5xx: retried with backoff, GET only (adds never duplicate);
      every retry is counted against the budget
    """

    WINDOW = 24 * 3600

    def __init__(self, state_path, min_interval, daily_budget, max_wait):
        # No retries below us: every attempt (incl. retries after timeouts/5xx) goes through send(),
        # so it is spaced and counted against the budget.
        super().__init__(max_retries=Retry(total=0, connect=0, read=0, status=0, redirect=0, raise_on_status=False))
        self.state_path = state_path
        self.min_interval = min_interval
        self.daily_budget = daily_budget
        self.max_wait = max_wait
        self._last = 0.0
        self.sent_this_run = 0
        try:
            with open(state_path, encoding="utf-8") as f:
                self.state = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            self.state = {}
        self.state.setdefault("requests", [])
        self.state.setdefault("locked_until", 0)
        self._prune()

    def _prune(self):
        cutoff = time.time() - self.WINDOW
        self.state["requests"] = [t for t in self.state["requests"] if t > cutoff]

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    def used(self):
        self._prune()
        return len(self.state["requests"])

    def remaining(self):
        return max(0, self.daily_budget - self.used())

    def check(self):
        """Raises if no request may be sent right now. Sends nothing itself."""
        now = time.time()
        if self.state["locked_until"] > now:
            raise RateLimited(self.state["locked_until"], "Spotify cooldown")
        if self.remaining() <= 0:
            raise BudgetExhausted(self.state["requests"][0] + self.WINDOW, "daily request budget used up")

    def send(self, request, **kwargs):
        for attempt in range(4):
            self.check()
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.state["requests"].append(time.time())
            self.sent_this_run += 1
            self._save()

            retryable = request.method == "GET" and attempt < 3
            try:
                response = super().send(request, **kwargs)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                if not retryable:
                    raise
                print(f"  (Spotify didn't answer: {type(e).__name__}, retrying in {5 * (attempt + 1)}s)")
                time.sleep(5 * (attempt + 1))
                continue
            if response.status_code in (500, 502, 503, 504) and retryable:
                print(f"  (Spotify server error {response.status_code}, retrying in {5 * (attempt + 1)}s)")
                time.sleep(5 * (attempt + 1))
                continue
            if response.status_code != 429:
                return response

            try:
                reason = response.json().get("error", {}).get("reason", "")
            except ValueError:
                reason = ""
            try:
                retry_after = int(float(response.headers.get("Retry-After", "")))
            except ValueError:
                retry_after = None

            if reason != "QUOTA_EXCEEDED" and attempt < 3:
                delay = retry_after if retry_after is not None else 30 * (attempt + 1)
                if delay <= self.max_wait:
                    print(f"  (short Spotify rate limit, waiting {delay}s)")
                    time.sleep(delay + 1)
                    continue

            if retry_after is None:
                retry_after = self.WINDOW if reason == "QUOTA_EXCEEDED" else 3600
            self.state["locked_until"] = time.time() + retry_after
            self._save()
            raise RateLimited(self.state["locked_until"], reason or "rate limited")
        return response


def make_session(limiter):
    session = requests.Session()
    session.mount("https://api.spotify.com/", limiter)
    return session


def create_spotify_client(client_id, client_secret, redirect_uri, limiter, open_browser=True, cache_path=None):
    """Initializes the Spotipy client with OAuth and automatic 429 retry handling."""
    if not client_id or not client_secret:
        print(
            "Error: Spotify credentials missing. Provide --client-id and --client-secret "
            "or set SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET environment variables.",
            file=sys.stderr,
        )
        sys.exit(1)

    return spotipy.Spotify(
        auth_manager=SpotifyOAuth(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scope="playlist-modify-public playlist-modify-private playlist-read-private",
            open_browser=open_browser,
            cache_path=cache_path,
        ),
        requests_session=make_session(limiter),  # all throttling/retry/429 logic lives in the limiter
        requests_timeout=30,
    )


def create_search_only_client(client_id, client_secret, limiter):
    """App-only client (no user login, no browser). Enough for searching tracks."""
    if not client_id or not client_secret:
        print(
            "Error: Spotify credentials missing. Provide --client-id and --client-secret "
            "or set SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET environment variables.",
            file=sys.stderr,
        )
        sys.exit(1)
    return spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(client_id=client_id, client_secret=client_secret),
        requests_session=make_session(limiter),  # all throttling/retry/429 logic lives in the limiter
        requests_timeout=30,
    )


def get_playlist_id_by_name(sp, playlist_name, create_if_missing, dry_run):
    """Finds a user's playlist ID by name (case-insensitive)."""
    if dry_run:
        # Dry run uses an app-only client that can't see your playlists: treat target as new/empty.
        return "DRY_RUN_NEW_PLAYLIST"
    results = sp.current_user_playlists(limit=50)
    while results:
        for playlist in results["items"]:
            if playlist["name"].strip().lower() == playlist_name.strip().lower():
                return playlist["id"]
        if results["next"]:
            results = sp.next(results)
        else:
            results = None

    if create_if_missing:
        if dry_run:
            print(f"[DRY RUN] Playlist '{playlist_name}' not found (would be created).")
            return "DRY_RUN_NEW_PLAYLIST"
        # POST /users/{id}/playlists was removed by Spotify in Feb 2026 -> use /me/playlists
        new_playlist = sp._post("me/playlists", payload={"name": playlist_name, "public": False})
        print(f"Created new private playlist: '{playlist_name}'")
        return new_playlist["id"]

    return None


_PAREN_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_SUFFIX_RE = re.compile(r"\s+-\s+.*$")  # " - Remastered 2011", " - Live", " - Radio Edit"
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:;|,|/|&|\+|\bfeat\.?|\bft\.?|\bfeaturing\b|\bvs\.?|\bx\b|\band\b|\bwith\b)\s*")


def _norm(text):
    """Lowercase, strip accents and punctuation, collapse spaces."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"[\W_]+", " ", text)  # keeps letters of every script, not just a-z
    return " ".join(text.split())


def norm_title(title):
    short = _SUFFIX_RE.sub("", _PAREN_RE.sub(" ", title or ""))
    return _norm(short) or _norm(title)  # "(Intro)" must not become ""


def norm_artists(artist):
    """'A feat. B & C' -> {'a', 'b', 'c'} (plus the full string)."""
    parts = {_norm(p) for p in _ARTIST_SPLIT_RE.split((artist or "").lower())}
    parts.add(_norm(artist))
    parts.discard("")
    parts.discard("the")
    return parts


def get_existing_tracks(sp, playlist_id):
    """Fetches the playlist's current tracks.

    Returns (uris, by_title) where by_title maps normalized title -> set of normalized artist names,
    so songs already in the playlist can be recognized by name without a Spotify search.
    """
    if playlist_id == "DRY_RUN_NEW_PLAYLIST":
        return set(), {}

    existing_uris = set()
    by_title = {}
    # GET /playlists/{id}/tracks was removed by Spotify in Feb 2026 -> use /playlists/{id}/items
    results = sp._get(f"playlists/{playlist_id}/items", limit=50)
    while results:
        for entry in results.get("items", []):
            obj = entry.get("item") or entry.get("track")  # field renamed track -> item
            if obj and obj.get("uri"):
                existing_uris.add(obj["uri"])
                artists = set()
                for a in obj.get("artists") or []:
                    artists |= norm_artists(a.get("name"))
                if obj.get("name") and artists:
                    by_title.setdefault(norm_title(obj["name"]), set()).update(artists)
        if results["next"]:
            results = sp.next(results)
        else:
            results = None
    return existing_uris, by_title


def already_in_playlist(artist, title, by_title):
    """True if a playlist track has the same (normalized) title and shares an artist."""
    if not artist:
        return False  # title alone is too ambiguous
    playlist_artists = by_title.get(norm_title(title))
    return bool(playlist_artists and norm_artists(artist) & playlist_artists)


def load_search_cache(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_search_cache(path, cache):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=0)
    os.replace(tmp, path)


MATCH_THRESHOLD = 0.8
RETRY_AFTER = 30 * 24 * 3600  # search again for songs without a good match after 30 days
_NO_ARTIST = {"unknown artist", "unknown", "various artists", "various", "va", "compilations",
              "unbekannter kunstler", "unbekannt", "verschiedene interpreten", "diverse"}


def real_artist(artist):
    """'' for placeholders like 'Unknown Artist'."""
    return "" if _norm(artist) in _NO_ARTIST else (artist or "")


def _similarity(a, b):
    """0..1 for two normalized strings; tolerates spelling, spacing and extra words."""
    if not a or not b:
        return 0.0
    ratio = SequenceMatcher(None, a.replace(" ", ""), b.replace(" ", "")).ratio()
    short, long = sorted((set(a.split()), set(b.split())), key=len)
    if len(short) >= 2 and short <= long and len(short) * 2 >= len(long):
        ratio = max(ratio, 0.85)
    return ratio


def _short_name_of(a, b):
    """True for 'benjahmin' / 'benjahmin steele' or 'gurudass' / 'guru dass singh'."""
    short, long = sorted((a, b), key=len)
    return len(short) >= 3 and (long.startswith(short + " ")
                                or len(short) >= 6 and long.replace(" ", "").startswith(short.replace(" ", "")))


def match_scores(artist, title, track):
    """(artist score, title score, full title score incl. version info), each 0..1."""
    names = track.get("artists") or [track.get("artist")]
    candidates = set().union(*(norm_artists(n) for n in names))
    artist_score = max((_similarity(x, y) for x in norm_artists(real_artist(artist)) for y in candidates),
                       default=0.0)
    x, y = norm_title(title), norm_title(track["name"])
    title_score = _similarity(x, y)
    digits_x, digits_y = set(re.findall(r"\d+", x)), set(re.findall(r"\d+", y))
    if digits_x and digits_y and digits_x != digits_y:
        title_score = 0.0  # "Part 1" is not "Part 2"
    if title_score >= 0.95 and artist_score < MATCH_THRESHOLD and any(
            _short_name_of(p, q) for p in norm_artists(real_artist(artist)) for q in candidates):
        artist_score = MATCH_THRESHOLD  # shortened artist name, but the title is the same
    return artist_score, title_score, _similarity(_norm(title), _norm(track["name"]))


def classify_match(artist, title, track):
    """'ok' (add it), 'doubtful' (report for review, don't add) or 'none'."""
    if not track or not track.get("uri"):
        return "none"
    artist_score, title_score, _ = match_scores(artist, title, track)
    if not real_artist(artist):
        # Many artists record the same title (mantras, covers), so a title alone is never proof
        return "doubtful" if title_score >= MATCH_THRESHOLD else "none"
    if title_score >= MATCH_THRESHOLD:
        return "ok" if artist_score >= MATCH_THRESHOLD else "doubtful"
    return "doubtful" if artist_score >= MATCH_THRESHOLD and title_score >= 0.5 else "none"


def cache_usable(entry, artist, title):
    """Good matches stay valid; anything else is only trusted for RETRY_AFTER.

    Entries from older versions (None, or no 'checked' time) are re-searched unless they are good.
    """
    if classify_match(artist, title, entry) == "ok":
        return True
    return bool(entry) and time.time() - entry.get("checked", 0) < RETRY_AFTER


def search_track(sp, artist, title):
    """Best candidate as {'uri','name','artist','artists','checked'}; uri is None if nothing is similar.

    Strict field search first, then a looser one if that gave no good match (max. 2 requests).
    """
    artist = real_artist(artist)
    queries = [f"track:{title} artist:{artist}", f"{artist} {title}"] if artist else [f"track:{title}"]
    rank = {"ok": 2, "doubtful": 1, "none": 0}
    best, best_key = None, (0,)
    for query in queries:
        for t in sp.search(q=query, type="track", limit=10)["tracks"]["items"]:
            if not t:
                continue
            names = [a["name"] for a in t["artists"]]
            track = {"uri": t["uri"], "name": t["name"], "artist": names[0] if names else "", "artists": names}
            verdict = rank[classify_match(artist, title, track)]
            key = (verdict, sum(match_scores(artist, title, track)))
            if verdict and key > best_key:  # ties keep Spotify's own order
                best, best_key = track, key
        if best_key[0] == 2:
            break
    return {**(best or {"uri": None, "name": "", "artist": "", "artists": []}), "checked": time.time()}


def file_key(src):
    """Comparable form of a source path, or None if it doesn't identify one file."""
    parts = [p for p in re.split(r"[\\/]+", (src or "").lower()) if p not in ("", ".", "..")]
    return "/".join(parts) if len(parts) >= 2 else None  # a bare "01.mp3" could be from any folder


def group_by_file(tracks):
    """Groups entries of the same audio file, e.g. listed as both 'Aykana' and 'AYKANNA'.

    Returns lists of entries in source order; within a list, entries with a real artist come first.
    """
    groups = {}
    for i, t in enumerate(tracks):
        groups.setdefault(file_key(t["src"]) or i, []).append(t)
    return [sorted(g, key=lambda t: not real_artist(t["artist"])) for g in groups.values()]


def cache_key(item):
    return f"{item['artist'].lower()}|{item['title'].lower()}"


def best_match(variants, cache):
    """(verdict, entry, track) of the variant with the best cached search result."""
    rank = {"ok": 2, "doubtful": 1, "none": 0}
    best, best_key = ("none", variants[0], None), (0,)
    for item in variants:
        track = cache.get(cache_key(item))
        verdict = classify_match(item["artist"], item["title"], track)
        if verdict == "none":
            continue
        key = (rank[verdict], sum(match_scores(item["artist"], item["title"], track)))
        if key > best_key:
            best, best_key = (verdict, item, track), key
    return best


def upload_tracks(sp, playlist_id, uris, args):
    """Adds uris to the playlist in batches. Returns False if Spotify's rate limit was hit."""
    total_batches = math.ceil(len(uris) / args.batch_size)
    for batch_num, i in enumerate(range(0, len(uris), args.batch_size), start=1):
        batch = uris[i : i + args.batch_size]
        # POST /playlists/{id}/tracks was removed by Spotify in Feb 2026 -> use /playlists/{id}/items
        try:
            sp._post(f"playlists/{playlist_id}/items", payload={"uris": batch})
        except RateLimited as e:
            args.stopped_early = True
            print(f"  !! {e} while adding. Nothing lost: re-run later, already-added songs are skipped.")
            return False
        print(f"  Uploaded batch {batch_num}/{total_batches} ({len(batch)} tracks)")
        if batch_num < total_batches:
            time.sleep(args.batch_delay)
    return True


_TRACK_LINK_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[\w-]+/)?track/|spotify:track:)([A-Za-z0-9]{22})(?:[/?#].*)?")
_YES = {"x", "y", "yes", "j", "ja", "1", "true"}


def read_accepted(csv_path, playlist=None):
    """{target playlist: [(uri, label)]} for the rows marked in the 'accept' column of a review CSV."""
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        header = f.readline()
        f.seek(0)
        # Excel saves CSVs with semicolons in some languages
        reader = csv.DictReader(f, delimiter=";" if header.count(";") > header.count(",") else ",")
        rows = list(reader)
        missing = {"accept", "candidate_url"} - set(reader.fieldnames or [])
    if missing:
        raise ValueError(f"{csv_path} has no column {' or '.join(sorted(missing))}. Mark the rows to add "
                         "with 'x' in a column named 'accept'.")
    accepted = {}
    for n, row in enumerate(rows, start=1):
        if (row["accept"] or "").strip().lower() not in _YES:
            continue
        link = _TRACK_LINK_RE.fullmatch((row["candidate_url"] or "").strip())
        if not link:
            raise ValueError(f"{csv_path}, row {n}: '{row['candidate_url']}' is not a Spotify track link")
        target = playlist or (row.get("target_playlist") or "").strip()
        if not target:
            raise ValueError(f"{csv_path}, row {n}: no target_playlist; use --playlist")
        label = f"{row.get('artist') or '?'} - {row.get('title') or '?'}"
        accepted.setdefault(target, []).append(("spotify:track:" + link.group(1), label))
    return accepted


def add_accepted(sp, target_name, accepted, args):
    """Adds approved (uri, label) pairs to a playlist. Returns False if the rate limit was hit."""
    print(f"--- Approved matches -> Spotify Playlist: '{target_name}' ---")
    playlist_id = get_playlist_id_by_name(sp, target_name, create_if_missing=not args.no_create, dry_run=False)
    if not playlist_id:
        print(f"Skipping: Playlist '{target_name}' not found.")
        return True
    existing_uris, by_title = get_existing_tracks(sp, playlist_id)
    new_uris, skipped = [], 0
    for uri, label in accepted:
        if uri in existing_uris or uri in new_uris:
            skipped += 1
            print(f"  [IN PLAYLIST] '{label}'")
            continue
        # Ask Spotify for the name: the CSV's candidate columns are outdated if the link was replaced
        track = sp.track(uri)
        names = [a["name"] for a in track["artists"]]
        found = f"{', '.join(names)} - {track['name']}"
        if any(already_in_playlist(name, track["name"], by_title) for name in names):
            skipped += 1
            print(f"  [IN PLAYLIST] '{label}'  ==>  '{found}' (same artist and title)")
            continue
        new_uris.append(uri)
        print(f"  [ADD] '{label}'  ==>  '{found}'")
    if not upload_tracks(sp, playlist_id, new_uris, args):
        return False
    print(f"Result: Added {len(new_uris)} new | Skipped {skipped} already present")
    return True


def merge_playlist(sp, source_file, source_title, tracks, unmatched_log, review_log, args):
    """Imports one source playlist. Returns False if Spotify's rate limit was hit (caller should stop)."""
    wpl_filename = os.path.basename(source_file)
    if source_title and source_title != os.path.splitext(wpl_filename)[0]:
        wpl_filename = f"{wpl_filename} [{source_title}]"
    target_name = args.playlist if args.playlist else source_title

    mode_tag = "[DRY RUN] " if args.dry_run else ""
    playlist_id = get_playlist_id_by_name(
        sp,
        target_name,
        create_if_missing=not args.no_create,
        dry_run=args.dry_run,
    )
    if not playlist_id:
        print(f"{mode_tag}Skipping '{wpl_filename}': Playlist '{target_name}' not found.")
        return True  # not a rate limit: carry on with the next playlist

    existing_uris, existing_by_title = get_existing_tracks(sp, playlist_id)
    print(f"\n--- {mode_tag}Processing '{wpl_filename}' -> Spotify Playlist: '{target_name}' ---")
    songs = group_by_file(tracks)
    dupes = len(tracks) - len(songs)
    print(f"Found {len(songs)} unique songs in source"
          + (f" ({dupes} duplicate entries for the same file)" if dupes else "")
          + f"; the Spotify playlist has {len(existing_uris)} tracks.")

    new_uris = []
    skipped = 0
    file_unmatched_count = 0
    review_count = 0

    rate_limited = False
    cached_hits = 0
    name_matched = 0

    def progress(done):
        print(f"  Checked {done}/{len(songs)} songs ({name_matched} already in playlist by name, "
              f"{cached_hits} from cache)...")

    done = 0
    for idx, variants in enumerate(songs, start=1):
        if not args.dry_run and done and done % 25 == 0:
            progress(done)
        done = idx - 1

        present = next((v for v in variants if already_in_playlist(v["artist"], v["title"], existing_by_title)), None)
        if present:
            # Already in the playlist under the same artist/title: no search needed
            name_matched += 1
            skipped += 1
            if args.dry_run or args.verbose:
                print(f"  [IN PLAYLIST] '{present['artist']} - {present['title']}'")
            done = idx
            continue

        # Search one spelling after the other until one gives a good match
        searched = False
        for v in variants:
            if best_match(variants, args.search_cache)[0] == "ok":
                break
            key = cache_key(v)
            if key in args.search_cache and cache_usable(args.search_cache[key], v["artist"], v["title"]):
                continue
            # Keep enough budget to still upload what we've matched (2 searches max per spelling)
            reserve = 0 if args.dry_run else math.ceil((len(new_uris) + 1) / args.batch_size) + 1
            if args.limiter.remaining() < reserve + 2:
                rate_limited = True
                print(f"\n  !! Daily request budget ({args.daily_budget}) reached after {idx - 1}/{len(songs)} songs. "
                      "Stopping searches.")
                break
            try:
                args.search_cache[key] = search_track(sp, v["artist"], v["title"])
            except RateLimited as e:
                rate_limited = True
                print(f"\n  !! Spotify: {e}. Stopped after {idx - 1}/{len(songs)} songs.")
                break
            searched = True
            save_search_cache(args.search_cache_path, args.search_cache)
        if rate_limited:
            break
        if not searched:
            cached_hits += 1

        verdict, item, track = best_match(variants, args.search_cache)
        artist, title = item["artist"], item["title"]
        if verdict == "ok":
            uri = track["uri"]
            if uri in existing_uris or uri in new_uris:
                skipped += 1
            else:
                new_uris.append(uri)
                if args.dry_run:
                    print(f"  [MATCH] '{artist} - {title}'  ==>  '{track['artist']} - {track['name']}'")
        elif verdict == "doubtful":
            review_count += 1
            review_log.append({
                "source_file": wpl_filename,
                "target_playlist": target_name,
                "artist": artist,
                "title": title,
                "candidate_artist": ", ".join(track.get("artists") or [track["artist"]]),
                "candidate_title": track["name"],
                "candidate_url": track_url(track["uri"]),
                "original_src": item["src"],
                "accept": "",  # filled in by the user, see --accept-csv
            })
            if args.dry_run:
                print(f"  [REVIEW] '{artist} - {title}'  =?=  '{track['artist']} - {track['name']}'")
        else:
            file_unmatched_count += 1
            unmatched_log.append({
                "source_file": wpl_filename,
                "target_playlist": target_name,
                "artist": artist,
                "title": title,
                "original_src": item["src"],
            })
            if args.dry_run:
                print(f"  [MISS]  '{artist} - {title}'")
        done = idx

    if not args.dry_run:
        progress(done)

    total_batches = (len(new_uris) + args.batch_size - 1) // args.batch_size

    if args.dry_run:
        print(
            f"[DRY RUN] Summary: Would add {len(new_uris)} tracks (in {total_batches} batches) | "
            f"Would skip {skipped} duplicates | To review {review_count} | Unmatched {file_unmatched_count}"
        )
    else:
        if not upload_tracks(sp, playlist_id, new_uris, args):
            return False
        print(f"Result: Added {len(new_uris)} new | Skipped {skipped} already present "
              f"({name_matched} recognized by name, no search) | To review {review_count} (not added) | "
              f"Unmatched {file_unmatched_count}")

    if rate_limited:
        args.stopped_early = True
        print("  Progress is saved. Re-run the same command later; songs already searched come from the cache\n"
              "  and cost no requests.")
        return False
    return True


def track_url(uri):
    return "https://open.spotify.com/track/" + uri.rsplit(":", 1)[-1]


def export_review_csv(review_log, output_dir, dry_run):
    """Writes doubtful matches (not added to Spotify) to a CSV for manual checking."""
    if not review_log:
        return
    os.makedirs(output_dir, exist_ok=True)
    prefix = "dry_run_review_matches" if dry_run else "review_matches"
    path = os.path.join(output_dir, f"{prefix}_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.csv")
    with open(path, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(review_log[0]))
        writer.writeheader()
        writer.writerows(review_log)
    print(f"\nSaved {len(review_log)} doubtful matches (not added) to: {os.path.abspath(path)}")


def export_unmatched_csv(unmatched_log, output_dir, dry_run, stopped_early=False):
    """Writes all unmatched tracks across processed playlists to a CSV report."""
    if not unmatched_log:
        print("\nNo unmatched songs so far." if stopped_early else "\nNo unmatched songs.")
        return

    os.makedirs(output_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    prefix = "dry_run_unmatched_songs" if dry_run else "unmatched_songs"
    log_path = os.path.join(output_dir, f"{prefix}_{timestamp}.csv")

    fieldnames = ["source_file", "target_playlist", "artist", "title", "original_src"]
    with open(log_path, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(unmatched_log)

    print(f"\nSaved {len(unmatched_log)} unmatched songs to: {os.path.abspath(log_path)}")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Import and merge media-player playlists (WPL/ZPL, XSPF, M3U/M3U8, PLS, ASX, "
                    "iTunes/Apple Music Library.xml) into Spotify."
    )

    # Source & Playlist Options
    parser.add_argument(
        "source",
        nargs="?",
        help="A playlist file or a folder of playlist files (" + " ".join(SUPPORTED_EXTENSIONS) + ").",
    )
    parser.add_argument(
        "-p", "--playlist",
        default=None,
        help="Target Spotify playlist name. If omitted, uses each source playlist's own title.",
    )
    parser.add_argument(
        "--only",
        action="append",
        metavar="NAME",
        help="Only import source playlists with this title (repeatable). "
             "Needed for files with many playlists, like an iTunes Library.xml.",
    )
    parser.add_argument(
        "--accept-csv",
        metavar="FILE",
        help="Instead of importing, add the matches you approved in a review CSV: put 'x' in the "
             "'accept' column. To use another track, replace the link in 'candidate_url'.",
    )
    parser.add_argument(
        "--music-root",
        default=None,
        help="Folder with your music files on this machine. Used to find files referenced by "
             "playlists from another computer (e.g. Windows paths) so their tags can be read.",
    )
    parser.add_argument(
        "--no-tags",
        action="store_true",
        help="Don't read artist/title from the audio files' tags; guess from paths only.",
    )
    parser.add_argument(
        "--no-create",
        action="store_true",
        help="Do not create a new Spotify playlist if the target playlist does not exist.",
    )
    parser.add_argument(
        "-d", "--dry-run",
        action="store_true",
        help="Simulate the import and generate the unmatched CSV without modifying Spotify.",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="List every song that is skipped because it's already in the playlist.",
    )
    parser.add_argument(
        "-l", "--log-dir",
        default=None,
        help="Directory to save the unmatched songs CSV log (defaults to the source folder).",
    )

    # Rate Limiting & Batching Options
    parser.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="Number of tracks per Spotify upload request (1-100, default: 50).",
    )
    parser.add_argument(
        "--request-interval", "--search-delay",
        dest="request_interval",
        type=float,
        default=1.0,
        help="Minimum seconds between any two Spotify API requests (default: 1.0).",
    )
    parser.add_argument(
        "--daily-budget",
        type=int,
        default=300,
        help="Max Spotify API requests per rolling 24h, counted across runs (default: 300). "
             "Spotify doesn't publish its quota for personal apps; going over it locks the app for ~24h.",
    )
    parser.add_argument(
        "--max-wait",
        type=int,
        default=120,
        help="Longest Retry-After (seconds) to wait out in place; longer ones stop the run (default: 120).",
    )
    parser.add_argument(
        "--state-path",
        default=os.path.join(os.path.expanduser("~"), ".wpl_to_spotify_state.json"),
        help="File that tracks request counts and Spotify cooldowns across runs.",
    )
    parser.add_argument(
        "--batch-delay",
        type=float,
        default=1.0,
        help="Seconds to wait between uploading track batches (default: 1.0).",
    )

    # Authentication
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Don't try to open a browser for login. Prints the login URL; you paste back the URL you were redirected to.",
    )
    parser.add_argument(
        "--cache-path",
        default=os.path.join(os.path.expanduser("~"), ".wpl_to_spotify_token"),
        help="File where the Spotify login token is cached (default: ~/.wpl_to_spotify_token).",
    )

    # Spotify API Credentials
    parser.add_argument(
        "--client-id",
        default=os.getenv("SPOTIPY_CLIENT_ID"),
        help="Spotify App Client ID (or set SPOTIPY_CLIENT_ID env var).",
    )
    parser.add_argument(
        "--client-secret",
        default=os.getenv("SPOTIPY_CLIENT_SECRET"),
        help="Spotify App Client Secret (or set SPOTIPY_CLIENT_SECRET env var).",
    )
    parser.add_argument(
        "--redirect-uri",
        default=os.getenv("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
        help="Spotify App Redirect URI (default: http://127.0.0.1:8888/callback).",
    )

    args = parser.parse_args()

    if not (1 <= args.batch_size <= 100):
        parser.error("--batch-size must be between 1 and 100.")
    if bool(args.source) == bool(args.accept_csv):
        parser.error("give either a source playlist or --accept-csv.")

    return args


def connect(args):
    """Checks the request budget, then returns a logged-in client (search-only for a dry run)."""
    # Make spotipy's own messages (e.g. "Please navigate here: <url>") visible
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    logging.getLogger("spotipy").setLevel(logging.INFO)

    args.limiter = SpotifyRateLimiter(
        args.state_path, args.request_interval, args.daily_budget, args.max_wait,
    )
    try:
        if args.limiter.state["locked_until"] > time.time():
            args.limiter.check()  # raises with the cooldown end time
        min_needed = min(15, args.daily_budget)  # login + playlist lookup + a few searches + upload
        if args.limiter.remaining() < min_needed:
            # time at which enough of the oldest requests have aged out of the 24h window
            n_to_expire = min_needed - args.limiter.remaining()
            until = args.limiter.state["requests"][n_to_expire - 1] + args.limiter.WINDOW
            raise BudgetExhausted(until, f"only {args.limiter.remaining()} requests left in the daily budget")
    except RateLimited as e:
        print(f"Not contacting Spotify: {e}.", file=sys.stderr)
        print("Re-run after that time (sending requests during a cooldown can extend it).", file=sys.stderr)
        sys.exit(2)
    print(f"Request budget: {args.limiter.remaining()}/{args.daily_budget} left in the last 24h "
          f"(1 request every {args.request_interval:g}s).")

    if args.dry_run:
        sp = create_search_only_client(args.client_id, args.client_secret, args.limiter)
        print("=== DRY RUN: no login needed, nothing on Spotify is modified ===")
        print("Note: existing playlist contents aren't checked in a dry run.\n")
    else:
        sp = create_spotify_client(
            args.client_id, args.client_secret, args.redirect_uri, args.limiter,
            open_browser=not args.no_browser, cache_path=args.cache_path,
        )
        # Authenticate up front so a stuck login is obvious instead of looking like a hang mid-run
        if not os.path.exists(args.cache_path):
            if args.no_browser:
                print("Spotify login required: open the URL below, approve, then paste the URL you land on "
                      "(the page itself may fail to load - that's fine).")
            else:
                print(f"Spotify login required: waiting for browser callback on {args.redirect_uri} ...\n"
                      "If no browser window opens, press Ctrl+C and re-run with --no-browser.")
        user = sp.current_user()
        print(f"Logged in to Spotify as: {user.get('display_name') or user['id']}\n")
    return sp


def run_accept_csv(args):
    try:
        accepted = read_accepted(args.accept_csv, args.playlist)
    except (OSError, ValueError, csv.Error) as e:
        sys.exit(f"Error: {e}")
    if not accepted:
        print("No rows are marked in the 'accept' column, nothing to add.")
        return
    if args.dry_run:
        for target, tracks in accepted.items():
            print(f"[DRY RUN] Approved for '{target}' (playlist contents not checked):")
            for uri, label in tracks:
                print(f"  '{label}'  ==>  {track_url(uri)}")
        return
    sp = connect(args)
    try:
        for target, tracks in accepted.items():
            if not add_accepted(sp, target, tracks, args):
                break
    except spotipy.SpotifyException as e:
        sys.exit(f"Error: {e}")
    print(f"\nSpotify requests this run: {args.limiter.sent_this_run} | "
          f"budget left (rolling 24h): {args.limiter.remaining()}/{args.daily_budget}")


def main():
    args = parse_args()
    if args.accept_csv:
        run_accept_csv(args)
        return

    if not os.path.exists(args.source):
        print(f"Error: Source path '{args.source}' does not exist.", file=sys.stderr)
        sys.exit(1)

    # Default log directory to the source folder (or parent folder if source is a single file)
    if args.log_dir is None:
        args.log_dir = args.source if os.path.isdir(args.source) else os.path.dirname(os.path.abspath(args.source))

    # ---- Read all source playlists first (no Spotify requests needed for that)
    tag_reader = TagReader(enabled=not args.no_tags, music_root=args.music_root)
    files = find_playlist_files(args.source) if os.path.isdir(args.source) else [args.source]
    if not files:
        print(f"No playlist files ({' '.join(SUPPORTED_EXTENSIONS)}) found in '{args.source}'.")
        sys.exit(0)
    sources = []  # (file, title, tracks)
    for f in files:
        try:
            for title, tracks in load_playlists(f, tag_reader):
                sources.append((f, title, tracks))
        except (PlaylistFormatError, ET_ParseError, OSError, ValueError) as e:
            print(f"Skipping '{os.path.basename(f)}': can't read it ({e}).", file=sys.stderr)

    if args.only:
        wanted = {o.strip().lower() for o in args.only}
        found = [s for s in sources if (s[1] or "").strip().lower() in wanted]
        missing = wanted - {(s[1] or "").strip().lower() for s in found}
        if missing:
            print("Not found among source playlists: " + ", ".join(sorted(missing)), file=sys.stderr)
            print("Available: " + ", ".join(sorted({s[1] for s in sources})), file=sys.stderr)
            sys.exit(1)
        sources = found
    else:
        per_file = {}
        for f, _, _ in sources:
            per_file[f] = per_file.get(f, 0) + 1
        multi = [f for f, n in per_file.items() if n > 1]
        if multi:
            print(f"'{os.path.basename(multi[0])}' contains {per_file[multi[0]]} playlists. "
                  "Pick the ones to import with --only (repeatable):", file=sys.stderr)
            for f, title, tracks in sources:
                if f == multi[0]:
                    print(f"  --only \"{title}\"   ({len(tracks)} songs)", file=sys.stderr)
            sys.exit(1)

    sources = [s for s in sources if s[2]]
    if not sources:
        print("No songs found in the source playlists.")
        sys.exit(0)
    total = sum(len(s[2]) for s in sources)
    print(f"Read {len(sources)} playlist(s) from {len(files)} file(s): {total} songs."
          + (f" Read tags from {tag_reader.files_read} audio files ({tag_reader.backend})."
             if tag_reader.files_read else ""))
    if not args.no_tags and not tag_reader.backend:
        print("Note: neither mutagen nor ffprobe found, so tags aren't read "
              "(pip install mutagen, or install ffmpeg).")

    sp = connect(args)

    unmatched_log = []
    review_log = []
    args.search_cache_path = os.path.join(os.path.expanduser("~"), ".wpl_to_spotify_search_cache.json")
    args.search_cache = load_search_cache(args.search_cache_path)
    if args.search_cache:
        print(f"Loaded {len(args.search_cache)} cached search results from {args.search_cache_path}\n")

    for f, title, tracks in sources:
        if not merge_playlist(sp, f, title, tracks, unmatched_log, review_log, args):
            print("Stopping: remaining playlists skipped because of the rate limit.")
            break

    print(f"\nSpotify requests this run: {args.limiter.sent_this_run} | "
          f"budget left (rolling 24h): {args.limiter.remaining()}/{args.daily_budget}")
    export_review_csv(review_log, output_dir=args.log_dir, dry_run=args.dry_run)
    export_unmatched_csv(unmatched_log, output_dir=args.log_dir, dry_run=args.dry_run,
                         stopped_early=getattr(args, "stopped_early", False))


if __name__ == "__main__":
    try:
        main()
    except RateLimited as e:
        print(f"\nStopped: {e}. Re-run after that; searched songs are cached.", file=sys.stderr)
        sys.exit(2)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        print(f"\nStopped: Spotify not reachable after several retries ({type(e).__name__}). "
              "Re-run later; searched songs are cached.", file=sys.stderr)
        sys.exit(3)
    except KeyboardInterrupt:
        print("\nInterrupted. Searched songs so far are cached.", file=sys.stderr)
        sys.exit(130)
