## Version 1.2.13 - Movie/Packs support

Adding additional support for Movie/Packs

## Version 1.2.12 - Minor updates & fixes

Fix movie pack detection, add fallback prompt in case media type or tmdb info is not found automatically. Fix the broken links returned by the fallback image uploader. 

## Version 1.2.11 - UI Updates & Fixes

Cleaned up settings and got rid of some useless options that were being tested.

## Version 1.2.10 - Minor changes

Updated run script to make pip installs verbose, get rid of requirements.txt, and remove other unnecessary code.

## Version 1.2.9 - Minor changes to settings

Fixed some of the padding around headings and removed obsolete settings

## Version 1.2.8 - Bug Fixes

Trying another approach to get better duplicate scanning by splitting up the title. Fixed issue with job queue backfilling by the max concurrent jobs rather than 1 by 1. 

## Version 1.2.7 - Bug Fixes

Move user files to cfg folder, fix encode detection

## Version 1.2.6 - Major Bug Fixes

Fixed media/encode type parsing for categories. Added config directory, "cfg" for the growing amount of user files. Description builder fixes

## Version 1.2.5 - Description Builders

Add Description builder, create presets for each media type. Made example descriptions for each category and a scene/nfo style preset for Movies (to be extended to all categories). Variables pulled from various APIs at the moment which is pretty clean, but I'd like to bring in data from the mediainfo as well to be even more accurate and informative. 

## Version 1.2 — Updates & Improvements

Improved Duplicate Scanning: More detailed and reliable duplicate detection.

Setup Wizard: Simplified initial setup. No more manually editing configuration files to get started.

Description Customization: Expanded customization options for torrent descriptions, with more enhancements planned.
