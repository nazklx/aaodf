This is made for hosting on your seedbox/server that's already seeding torrents from other trackers, upload them as new torrents to 0df, and start cross-seeding.

    ./run_web.sh [--host 127.0.0.1] [--port 8765] [--root /] [--jobs 1]

Open the URL it prints out at first that includes the token.

#### Description:
- WebUI
- Filesystem traversal
- Batch Jobs
- Grab screenshots, review, and upload
- Generate .nfo
- Generate .torrent
- Duplicate scanning
- Automatically send tracker's .torrent to download client
- Music/TV support (TMDB api: Description, url)
- Audiobook/ebook support (openlibrary api: covers, description, etc.) *WIP
- Music support (musicbrainz api: covers, description, etc.) *WIP


#### Notes:
- This is made for a single, specific tracker
- Running as the same user as qbittorrent may help with permissions. You can also create a new user that's in the same group as qbittorrent as well. Most settings can be changed in webui, best practice to set your default settings here.

#### First time startup
1. Download the whole repo
2. Copy config_example.json and rename to config.json
2. Populate announce_url, tmdb_api_key, tracker_api_token, upload_endpoint, and info for your download client.
4. Run
```
./run_web.sh --host (host ip) --root (download directory)
```
5. Open the link with `?token=` it prints out in your browser
5. Have fun!

#### Roadmap
- Make better descriptions
- Better release group detection
- Support for movie packs
- Manual information input when automatic searches fail
- Add Windows launcher
