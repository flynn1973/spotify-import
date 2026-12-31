#!/usr/bin/env python3
"""Merge playlists of any supported format into one file, removing duplicates (no Spotify needed).

Duplicates are matched exactly like wpl_to_spotify.py does it (artist + cleaned title,
case-insensitive), so the merged file imports with the same results.
Output format follows the -o extension: .wpl (default), .xspf, .m3u8 / .m3u.

Usage:
    ./merge_playlists.py a.wpl b.xspf c.m3u8 -o merged.wpl
    ./merge_playlists.py ~/playlists/ -o merged.wpl --title "My Playlist"
    ./merge_playlists.py Library.xml --only "Yoga" --only "Chill" -o merged.xspf
"""
import argparse
import os
import sys
from xml.etree.ElementTree import ParseError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from playlist_formats import (  # noqa: E402
    SUPPORTED_EXTENSIONS, PlaylistFormatError, TagReader, find_playlist_files, load_playlists, write_playlist,
)


def main():
    ap = argparse.ArgumentParser(description="Merge and deduplicate playlists (" + " ".join(SUPPORTED_EXTENSIONS) + ").")
    ap.add_argument("inputs", nargs="+", help="playlist files and/or folders containing them")
    ap.add_argument("-o", "--output", default="merged.wpl", help="Output file: .wpl, .xspf or .m3u8 (default: merged.wpl)")
    ap.add_argument("-t", "--title", default="Merged", help="Playlist title stored in the file (default: Merged)")
    ap.add_argument("--only", action="append", metavar="NAME",
                    help="Only use source playlists with this title (repeatable; e.g. for iTunes Library.xml)")
    ap.add_argument("--music-root", help="Folder with your music files, to read tags for files from another machine")
    ap.add_argument("--no-tags", action="store_true", help="Don't read tags from audio files")
    args = ap.parse_args()

    files = []
    for p in args.inputs:
        files += find_playlist_files(p) if os.path.isdir(p) else [p]
    out_abs = os.path.abspath(args.output)
    files = [f for f in files if os.path.abspath(f) != out_abs]
    if not files:
        sys.exit("No playlist files found.")

    tags = TagReader(enabled=not args.no_tags, music_root=args.music_root)
    wanted = {o.strip().lower() for o in args.only} if args.only else None

    seen, merged, used = set(), [], set()
    print(f"{'playlist':48} {'songs':>6} {'new':>6} {'dupes':>6}")
    for path in files:
        try:
            playlists = load_playlists(path, tags)
        except (PlaylistFormatError, ParseError, OSError, ValueError) as e:
            print(f"{os.path.basename(path)[:48]:48}  skipped: {e}")
            continue
        if wanted is None and len(playlists) > 1:
            print(f"\n'{os.path.basename(path)}' contains {len(playlists)} playlists; choose with --only:")
            for title, tracks in playlists:
                print(f'  --only "{title}"   ({len(tracks)} songs)')
            sys.exit(1)
        for title, tracks in playlists:
            if wanted is not None and title.strip().lower() not in wanted:
                continue
            used.add(title.strip().lower())
            new = 0
            for t in tracks:
                key = (t["artist"].lower(), t["title"].lower())
                if key not in seen:
                    seen.add(key)
                    merged.append(t)
                    new += 1
            label = os.path.basename(path) + (f" [{title}]" if len(playlists) > 1 else "")
            print(f"{label[:48]:48} {len(tracks):6} {new:6} {len(tracks) - new:6}")

    if wanted and wanted - used:
        sys.exit("\nNot found: " + ", ".join(sorted(wanted - used)) + f"\nNothing written; {out_abs} is unchanged.")
    if not merged:
        sys.exit(f"\nNo songs found. Nothing written; {out_abs} is unchanged.")
    print(f"{'-' * 70}\n{'merged':48} {len(merged):6}")
    if tags.files_read:
        print(f"(read tags from {tags.files_read} audio files via {tags.backend})")

    write_playlist(args.output, args.title, merged)
    print(f"\nWrote {len(merged)} unique songs to {out_abs}")


if __name__ == "__main__":
    main()
