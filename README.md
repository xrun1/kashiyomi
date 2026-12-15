# <ruby>歌詞<rp>（</rp><rt>かし</rt><rp>）</rp></ruby>よみ

A simple automatic lyrics player on Windows, optimized for Japanese learners. 

![Screenshot](./screenshot.png)

It reads the current song from any media player that publishes SMTC metadata
and searches for lyrics.

Supported lyric sources and the audio tags they require:

- [LRCLib](https://lrclib.net/): title, artist, album 

- [lyrics.ovh](https://lyrics.ovh/): title, artist 
  (proxies [many sources](https://github.com/NTag/lyrics.ovh#lyrics-sources))

- [LyricsTouHou](https://lyrics.thwiki.cc/):
  title, album artist (circle, optional but recommended)

Fetched lyrics are cached to disk. The synced lyrics follow mode scrolls
page-per-page instead of constantly moving, to facilitate lookups with 
an extension like [Yomitan](https://yomitan.wiki/).


## Installation

Your media player may need an SMTC addon, e.g.
[foo_smtc](https://github.com/titakk/foo_smtc) (x64 only) or 
[foo_mediacontrol](https://github.com/ungive/foo_mediacontrol) for foobar2000.
If you see your current song in the Win+A flyout, you're probably good to go.

Your system needs [git](https://git-scm.com/install/) and 
[uv](https://docs.astral.sh/uv/getting-started/installation/).

In a terminal:
```sh
git clone https://github.com/xrun1/kashiyomi
cd kashiyomi
```

Then start with `uv run kashiyomi`.

Check `uv run kashiyomi --help` for supported options.

To update the program later, do `git pull` in the cloned repository folder
before running.

On Windows, the program can also be started with `.venv\Scripts\kashiyomi.exe`,
which gets created the first time you use the run command above.
Creating a shortcut to that executable in
`%appdata%\Microsoft\Windows\Start Menu\Programs\Startup`
will start the program on login automatically.


## Usage

Open the URL shown in the terminal when you start the program,
by default <http://localhost:2424>.
