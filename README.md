This is made for hosting on your seedbox/server that's already seeding torrents from other trackers, upload them as new torrents to (a tracker), and start cross-seeding.

#### Features:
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
- This is made for a single, specific UNIT3D-based tracker
- Running as the same user as qbittorrent may help with permissions. You can also create a new user that's in the same group as qbittorrent as well. Most settings can be changed in webui, best practice to set your default settings here.

#### First time startup
1. Download the whole repo
2. Run
```
./run_web.sh [--host 127.0.0.1] [--port 8765] [--root /] [--jobs 1]
```
3. Open the link with `?token=` it prints out in your browser
4. Input api keys in setup wizard
5. Double check settings tab for customizations
6. Have fun!

#### Roadmap
- Better release group detection
- Proper support for movie packs
- Add Windows launcher
- Add description builder
