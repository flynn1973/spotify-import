#!/usr/bin/env bash
# Copy to start_import.sh (ignored by git), fill in your values and run: chmod 700 start_import.sh

export SPOTIPY_CLIENT_ID="your-client-id"
export SPOTIPY_CLIENT_SECRET="your-client-secret"

./wpl_to_spotify.py -p "My Playlist" --no-create --no-browser merged.wpl
