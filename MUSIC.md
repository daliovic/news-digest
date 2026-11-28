# Music

The radio episodes are mixed with one of two music tracks from Pixabay, bundled in `music/`. The music is **not**
under the MIT License of this project. Each track is under the Pixabay Content License
(https://pixabay.com/service/license-summary/). Do not share the music files on their own (for example as a
download or in another music collection). They are in this repo only so the radio feature works out of the box.

| File | Title | Author | Pixabay page | License |
|---|---|---|---|---|
| `music/nastelbom-breaking-news-news-629327.mp3` | Breaking News | nastelbom | TODO: link from Daly before release | Pixabay Content License |
| `music/krasnoshchok-news-breaking-news-607255.mp3` | News, Breaking News | krasnoshchok | TODO: link from Daly before release | Pixabay Content License |

Titles and authors are taken from the Pixabay file names. Check them against the Pixabay pages when the links are
added (also in `news_digest/radio/music.py`, `BUNDLED`).

Where the credit is shown: the about page, the radio player page, `episode.json` (`music`) and the ID3 comment of
every `episode.mp3`.

## Your own music

Set `[radio] music` in config to an absolute path (for example `music = "~/Music/my-theme.mp3"`). The preferences
form then offers it next to the bundled tracks. Any file ffmpeg can read works. You are responsible for the right
to use it; the app credits it only by its file name.
