# arXiv keyword tracker

Checks arXiv once a day for new astro-ph papers whose title or abstract contains the configured keywords (currently **J-PAS**) and adds them to a running list:

- [`PAPERS.md`](PAPERS.md): the list, grouped by month, readable on GitHub
- `docs/index.html`: searchable page served by GitHub Pages
- `docs/feed.xml`: RSS feed (subscribe to get updates)
- `data/papers.json`: the stored records (metadata and abstracts)

## Configuration (`config.toml`)

| key | meaning |
|---|---|
| `keywords` | literal phrases, matched case-insensitively (`"J-PAS"` does **not** match `JPAS` or `miniJPAS`, so add those if you want them) |
| `fields` | `title`, `abstract`, `comment` |
| `category_prefixes` | the paper counts if any of its categories (primary or cross-list) starts with one of these |
| `lookback_days` | how far back each daily run looks. Overlaps are deduplicated, so missed runs are covered |

If you change the keywords, run the workflow by hand with **backfill** ticked to fill in older matches.

## How matching works

The arXiv API is queried with `ti:"<kw>" OR abs:"<kw>"`. arXiv tokenises phrases, so that query is loose (`J-PAS` also returns `J PAS`). The script then checks each result again for the literal keyword and the category, so only exact matches are kept.

## Local test

```
python scripts/track.py --fixture tests/fixture.xml   # offline parse/render test
python scripts/track.py                               # real run
python scripts/track.py --render-only                 # rebuild outputs from data/papers.json
```
