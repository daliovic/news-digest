# Music

The radio episodes are mixed with one of two music tracks from Pixabay. The music is **not** under the MIT License
of this project: each track is under the Pixabay Content License. The files are in this repo only so the radio
works out of the box.

| File | Title | Author | Pixabay page | License |
|---|---|---|---|---|
| `nastelbom-breaking-news-news-629327.mp3` | TODO: title from Daly before release (the file name says "Breaking News") | nastelbom | TODO: link from Daly before release | Pixabay Content License |
| `krasnoshchok-news-breaking-news-607255.mp3` | TODO: title from Daly before release (the file name says "News, Breaking News") | krasnoshchok | TODO: link from Daly before release | Pixabay Content License |

When the titles and links are added here, add them in `news_digest/radio/music.py` (`BUNDLED`) too.

## The Pixabay Content License, in short

This is a summary, not the license. The full text is at <https://pixabay.com/service/license-summary/>.

- You may use the music for free, also in commercial work, and change it. Credit is not required, but this app
  gives it anyway.
- You may not sell or share the music files on their own, without changing them (for example as a download, in a
  music collection, or on another stock site).
- You may not claim the music as your own, register it with a content ID system, or use it in a way that suggests
  the author supports you or your product.

So keep the files inside this app. Do not copy them out to share them.

## Where the files are

- In the repo: the `music/` folder at the top level.
- In an installed copy: `news_digest/music/` inside the installed package, with a copy of this file. With
  `uv tool install`, that is under `~/.local/share/uv/tools/news-digest/` (in `lib/python3.*/site-packages/`).

The credit (title, author, link and license) is shown on the about page and the radio player page, and is saved in
`episode.json` (`music`) and in the ID3 comment of every `episode.mp3`.

## Your own music

Set `[radio] music` in the config to an absolute path (or one that starts with `~`), for example:

```toml
[radio]
music = "~/Music/my-theme.mp3"
```

The preferences form then offers it next to the bundled tracks. Any file ffmpeg can read works. You are
responsible for the right to use it. The app credits it only by its file name.
