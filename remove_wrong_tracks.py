#!/usr/bin/env python3
"""Remove wrongly matched tracks (listed in suspicious_matches.csv) from a Spotify playlist.

Without --apply this only shows what would be removed. Tracks that match a song in the source
playlist are always kept, even if they were also a wrong match for a different song.

Usage:
    ./remove_wrong_tracks.py -p "My Playlist"                    # preview
    ./remove_wrong_tracks.py -p "My Playlist" --apply            # remove "likely wrong" rows
    ./remove_wrong_tracks.py -p "My Playlist" --include-check    # preview, also "check" rows

To keep a track, delete its row from the CSV first.
Needs SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET in the environment.
"""
import argparse
import csv
import os
import sys
from datetime import datetime

import requests
from spotipy.exceptions import SpotifyException

from playlist_formats import TagReader, load_playlists
from wpl_to_spotify import (
    RateLimited, SpotifyRateLimiter, classify_match, create_spotify_client, get_playlist_id_by_name, track_url,
)

HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.realpath(__file__))


def read_wrong_uris(csv_path, ratings):
    """Track URIs of the CSV rows with one of the given ratings."""
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        sample = f.readline()
        f.seek(0)
        rows = list(csv.DictReader(f, delimiter=";" if sample.count(";") > sample.count(",") else ","))
    if rows and not {"rating", "spotify_url"} <= set(rows[0]):
        raise ValueError(f"{csv_path} has no 'rating' and 'spotify_url' columns")
    return {"spotify:track:" + r["spotify_url"].split("?")[0].rstrip("/").rsplit("/", 1)[-1]
            for r in rows if r["rating"] in ratings and r["spotify_url"]}


def get_playlist_tracks(sp, playlist_id):
    """[{'position','uri','name','artist','artists','added_at'}] in playlist order."""
    tracks, position = [], 0
    page = sp._get(f"playlists/{playlist_id}/items", limit=50)
    while page:
        for entry in page["items"]:
            obj = entry.get("item") or entry.get("track")
            if obj and obj.get("uri"):
                names = [a.get("name") or "" for a in obj.get("artists") or []]
                tracks.append({"position": position, "uri": obj["uri"], "name": obj.get("name") or "",
                               "artist": names[0] if names else "", "artists": names,
                               "added_at": entry.get("added_at") or ""})
            position += 1
        page = sp.next(page) if page.get("next") else None
    return tracks


def remove_wrong_tracks(sp, playlist_id, wrong_uris, source_songs, apply=False, backup_dir="."):
    """Removes wrong_uris from the playlist, except tracks that match one of source_songs.

    Only previews unless apply=True. Saves the removed tracks to a CSV before deleting anything.
    Returns the list of tracks removed (or that would be removed).
    """
    found = [t for t in get_playlist_tracks(sp, playlist_id) if t["uri"] in wrong_uris]
    remove = []
    for t in found:
        wanted = next((s for s in source_songs if classify_match(s["artist"], s["title"], t) == "ok"), None)
        label = f"{', '.join(t['artists'])} - {t['name']}"
        if wanted:
            print(f"  [KEEP]   {label}   (is your '{wanted['artist']} - {wanted['title']}')")
        else:
            remove.append(t)
            print(f"  [REMOVE] {label}   (added {t['added_at'][:10] or '?'})")
    print(f"\n{len(remove)} to remove, {len(found) - len(remove)} kept, "
          f"{len(wrong_uris - {t['uri'] for t in found})} listed tracks not in the playlist.")
    if not remove or not apply:
        return remove

    os.makedirs(backup_dir, exist_ok=True)
    backup = os.path.join(backup_dir, f"removed_tracks_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.csv")
    with open(backup, "x", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["position", "artist", "title", "added_at", "uri", "spotify_url"])
        writer.writerows([t["position"], ", ".join(t["artists"]), t["name"], t["added_at"], t["uri"],
                          track_url(t["uri"])] for t in remove)
    print(f"Saved the list of tracks to remove to: {os.path.abspath(backup)}")

    uris = list(dict.fromkeys(t["uri"] for t in remove))
    for i in range(0, len(uris), 100):  # API limit: 100 per request
        # spotipy's own method still uses /tracks, which Spotify removed in Feb 2026
        sp._delete(f"playlists/{playlist_id}/items", payload={"items": [{"uri": u} for u in uris[i:i + 100]]})

    left = {t["uri"] for t in get_playlist_tracks(sp, playlist_id)} & set(uris)
    print(f"Removed {len(uris) - len(left)} of {len(uris)} tracks.")
    if left:
        print(f"Still in the playlist: {', '.join(sorted(left))}. Run the command again.", file=sys.stderr)
    return [t for t in remove if t["uri"] not in left]


def main():
    ap = argparse.ArgumentParser(description="Remove wrongly matched tracks from a Spotify playlist.")
    ap.add_argument("-p", "--playlist", required=True, help="Name of the Spotify playlist")
    ap.add_argument("--csv", default=os.path.join(HERE, "suspicious_matches.csv"), help="List of suspicious matches")
    ap.add_argument("--source", default=os.path.join(HERE, "merged.wpl"),
                    help="Source playlist; tracks matching its songs are kept (default: merged.wpl)")
    ap.add_argument("--include-check", action="store_true", help="Also remove rows rated 'check'")
    ap.add_argument("--apply", action="store_true", help="Really remove the tracks (default: preview only)")
    ap.add_argument("--browser", action="store_true", help="Open a browser if a login is needed")
    args = ap.parse_args()

    wrong = read_wrong_uris(args.csv, {"likely wrong", "check"} if args.include_check else {"likely wrong"})
    songs = [s for _, tracks in load_playlists(args.source, TagReader()) for s in tracks]
    if not wrong or not songs:
        sys.exit("Nothing to do: no matching CSV rows, or no songs in the source playlist.")

    limiter = SpotifyRateLimiter(os.path.join(HOME, ".wpl_to_spotify_state.json"), 1.0, 300, 120)
    limiter.check()
    sp = create_spotify_client(
        os.getenv("SPOTIPY_CLIENT_ID"), os.getenv("SPOTIPY_CLIENT_SECRET"),
        os.getenv("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:8888/callback"), limiter,
        open_browser=args.browser, cache_path=os.path.join(HOME, ".wpl_to_spotify_token"),
    )
    playlist_id = get_playlist_id_by_name(sp, args.playlist, create_if_missing=False, dry_run=False)
    if not playlist_id:
        sys.exit(f"Playlist '{args.playlist}' not found.")
    remove = remove_wrong_tracks(sp, playlist_id, wrong, songs, apply=args.apply, backup_dir=HERE)
    if remove and not args.apply:
        print("Preview only, nothing was removed. Add --apply to remove these tracks.")


if __name__ == "__main__":
    try:
        main()
    except RateLimited as e:
        sys.exit(f"Stopped: {e}. Run the command again after that.")
    except (SpotifyException, requests.exceptions.RequestException, OSError, ValueError) as e:
        sys.exit(f"Error: {e}")
