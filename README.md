This is made for hosting on your seedbox/server that's already seeding torrents from other trackers, upload them as new torrents to [a tracker], and start cross-seeding.

#### Features:
- WebUI
- Filesystem traversal
- Batch Jobs
- Grab screenshots, review, and upload
- Generate .nfo
- Generate .torrent
- Duplicate scanning
- Automatically send tracker's .torrent to download client
- Music/TV support (TMDB API)
- Audiobook/ebook support (OpenLibrary API) WIP
- Music support (MusicBrainz API) WIP


#### Notes:
- This is made for a single, specific UNIT3D-based tracker
- Running as the same user as qbittorrent may help with permissions. You can also create a new user that's in the same group as qbittorrent.

#### First time startup
1. Download the codebase on your seedbox:
```
git clone https://github.com/nazklx/aaodf.git
cd aaodf
```
2. Make sure file is executable and run:
```
./run_web.sh [--host 127.0.0.1] [--port 8765] [--root /] [--jobs 1]
```
3. Open the link that prints out with `?token=` in your browser
4. Proceed through setup wizard
5. Look over settings tab for extra customization
6. Have fun!

#### Roadmap
- Proper support for movie packs
- Add Windows launcher
- Add description builder
- Add support for non-seedbox uploading (send tracker torrent to output folder/open, drag/drop, etc.)
- Add support for combining releases
- Fix webdl v bluray v 264/265
- Job queue backfilling too much
- DD/AC3, pull from mediainfo to ensure
- Modularize [tracker]'s IDs for better editing.
  
duplicate scanning:

- South.Park.Bigger.Longer.and.Uncut.1999.1080p.BluRay.x264-nikt0 - exact match, couldn't find due to commas in tracker torrent's name. break up name into parts
- Iron.Man.1.2008.NORDIC.1080p.BluRay.REMUX.AVC.TrueHD.7.1.and.DTS-Danishbits - couldn't find due to the '1', again break up name into parts and add more parameters
