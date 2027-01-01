# spotify-import

Import playlists from desktop media players into Spotify.

Reads WPL/ZPL (Windows Media Player, Zune), XSPF, M3U/M3U8, PLS, ASX and iTunes `Library.xml`.

## Setup

Needs Python 3.9 or later and an app from the
[Spotify developer dashboard](https://developer.spotify.com/dashboard) with the redirect URI
`http://127.0.0.1:8888/callback`.

```bash
pip install -r requirements.txt
pip install mutagen   # optional: read artist/title from the audio files (ffprobe also works)
export SPOTIPY_CLIENT_ID="your-client-id"
export SPOTIPY_CLIENT_SECRET="your-client-secret"
```

Or copy `start_import.example.sh` to `start_import.sh`, which git ignores, and put your values there.

## Usage

```bash
./wpl_to_spotify.py --dry-run playlist.wpl          # preview, no login needed
./wpl_to_spotify.py -p "My Playlist" playlist.wpl   # import
./merge_playlists.py a.wpl b.xspf -o merged.wpl     # merge and deduplicate offline
```

Run any script with `--help` for all options.

- Only results with a similar artist and title are added. Doubtful ones go to `review_matches_*.csv`,
  songs without a match to `unmatched_songs_*.csv`.
- Requests are spaced out and limited to 300 per 24 hours by default (`--daily-budget`). Searches are
  cached, so an interrupted import can be continued by running the same command again.
- The login token, search cache and request counter are stored in your home directory as
  `.wpl_to_spotify_*`.

### Adding reviewed matches

Put `x` in the `accept` column of a `review_matches_*.csv` for each match to add. If the suggested
track is wrong, replace the link in `candidate_url` first. Only marked rows are added, and tracks
already in the playlist are skipped.

```bash
./wpl_to_spotify.py --accept-csv review_matches_2027-01-01_12-00-00.csv --dry-run   # preview
./wpl_to_spotify.py --accept-csv review_matches_2027-01-01_12-00-00.csv
```

### Removing tracks

`remove_wrong_tracks.py` removes the tracks listed in a CSV with the columns `rating`
(`likely wrong` or `check`) and `spotify_url`. It keeps tracks that match a song in the source
playlist, and only shows a preview unless you add `--apply`.

```bash
./remove_wrong_tracks.py -p "My Playlist" --csv tracks.csv --source playlist.wpl
```

## License

[MIT](LICENSE)
