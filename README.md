# The World Today — Saturday 5 December 2026

[![make.fun · news-image-20261205](https://make.fun/badge/news-image-20261205.svg)](https://make.fun/bounty/news-image-20261205?utm_source=github&utm_medium=readme&utm_campaign=news-image-20261205)
[![rank](https://make.fun/badge/news-image-20261205/sata333/news-image-20261205/rank.svg)](https://make.fun/bounty/news-image-20261205/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=news-image-20261205)
[![reward](https://make.fun/badge/news-image-20261205/sata333/news-image-20261205/reward.svg)](https://make.fun/bounty/news-image-20261205?utm_source=github&utm_medium=readme&utm_campaign=news-image-20261205)

A one-page newspaper front page summing up Saturday 5 December 2026's world
news in a single 1024×1024 image: 38 stories across 10 region sections, with
three hero stories (the F-16 crash near the Strait of Hormuz, the Fort Hood
firing-squad execution, the Fujian tunnel fire), 12 illustrated cards, a world
map of the day's flashpoints, and a UTC timeline of key moments. Figures that
differ between reports are tagged [CLAIMED].

## How it is built

`main.py` draws the whole page with Python's standard library only — no
third-party packages, no network, no system fonts. It parses the bundled
DejaVu TrueType fonts in `fonts/` itself and rasterises every glyph, encodes
the PNG by hand with `zlib`, and renders the world map from the land bitmap
in `worldmap.txt`. Output is deterministic: two runs produce byte-identical
files.

```sh
python3 main.py            # writes output/entry.png (or $MAKEFUN_OUTPUT_DIR)
python3 main.py --test empty    # robustness: zero stories
python3 main.py --test single   # robustness: one region, one story
```

## Sources

AP, Reuters, Bloomberg, CNBC, ESPN, Japan Times, Kyiv Independent, Horizon,
Open Chronicle, News Observatory, Rediff, TRT World, GaiaDB, sumi.news. All
38 stories were first reported on 5 December 2026 (UTC) and checked against
live sources on 6 December 2026 (JST).

## Fonts

DejaVu Sans / DejaVu Serif (bundled in `fonts/`) are freely redistributable
under the Bitstream Vera licence; see `fonts/` for the font files.
