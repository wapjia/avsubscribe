# AVSubscribe

**English** · [切换到简体中文 →](./README.md)

AVSubscribe is an adult video library app for fnOS. Subscribe to performers to keep up with new releases, and fetch artwork and metadata for adult videos you already have.

[Download AVSubscribe.fpk](https://github.com/wapjia/avsubscribe/releases/latest) · [Visit M-Team](https://kp.m-team.cc/)

## Subscribe to performers

- **Follow new releases.** Set a download folder for each performer and add alternate stage names as separate search terms. The app checks M-Team on a schedule and sends matching releases to qBittorrent.
- **Choose what to download.** Each subscription can require 4K, Chinese subtitles, or uncensored releases. You can also block individual titles by code. Global options can exclude VR videos or limit downloads and upgrades to freeleech periods.
- **Upgrade automatically.** When enabled, the app prefers embedded Chinese over external Chinese subtitles, then uses resolution to break ties. It removes the older version after the replacement finishes downloading.

## Fetch metadata for adult videos

- **Fill in details and artwork.** Add titles, descriptions, cast, covers, posters, and screenshots to your existing library. The app can download Chinese subtitles when a match is available. Artwork and metadata files are saved alongside the video.
- **Browse your library.** Click a poster in the local video list to view the cover and screenshots. Posters can show language, resolution, and release year labels.
- **Organize existing videos.** Enable Local Metadata Only to run subscription checks on the videos already in a folder. Use Repair Data to request a refresh for an entire subscription or a single video.
- **Use Chinese translations.** Configure Azure Translator to translate details such as titles and descriptions. Add your preferred Chinese names on the Performers page for future metadata and translations.

## Getting started

1. Download `AVSubscribe.fpk` and install it manually in the fnOS App Center.
2. Enable the qBittorrent Web UI. In the app's Settings, enter your M-Team personal access token and qBittorrent connection details. Test both connections and save.
3. Create a subscription with a performer name and a folder on fnOS. To organize an existing library, use the folder that already contains your videos and enable Local Metadata Only.
4. Run a manual check and follow its progress in the task queue and logs. Adjust the automatic check interval to suit your schedule.
