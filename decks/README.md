# decks

Unlisted explainer slide decks, published to GitHub Pages at
`https://daatan.github.io/retro/decks/<slug>/` by `.github/workflows/deploy-atlas.yml`.

- **Unlisted, not secret.** Nothing on the site links to a deck. Each page carries
  `<meta name="robots" content="noindex, nofollow">`. Anyone with the URL can open it, and
  this repo is public, so do not put anything here that could not be public.
- **Self-contained.** Each `<slug>/index.html` inlines its CSS, its slides and a small viewer
  (← → keys, click, swipe, `#<n>` links to a slide, Ctrl+P prints one slide per page). Only the
  web fonts load from Google Fonts.
- **Phones.** On a portrait screen up to 760 px wide the viewer switches to reading mode: the
  slides run one under another at the screen's width, their rows stacked as columns, the small
  text lifted, and you scroll instead of paging. A row that must stay a row (a bar chart) carries
  `class="keep-row"`. Landscape phones and desktops get the 16:9 slides.
- **Source.** `<slug>/src/project/` holds the slide files of the claude.ai Slides artifact the
  deck was made from (`deck.json`, `deck.css`, `slides/<id>.html`). Edit those, then rebuild:
  `python3 decks/build_pages.py decks/<slug>/src decks/<slug>/index.html`.
  The workflow publishes only `index.html`; `src/` and the builder stay in the repo.
- **Copies elsewhere.** `ai-estimate` is also served at `https://daatan.com/docs/ai-estimate.html`
  (noindex, under daatan's `Disallow: /docs/`), from a copy in `Daatan/daatan`
  `public/docs/ai-estimate.html` (daatan#2506). That copy does not follow this one. After a
  rebuild here, copy the new `index.html` there by PR and update the provenance comment on its
  second line to the new commit. It reaches daatan.com with daatan's next `v*` release.

| Deck | About | Source of the facts | Built |
|---|---|---|---|
| [`ai-estimate/`](ai-estimate/) | The AI estimate (Oracul), in plain words: path, extraction, pooling, glide, scoring people, known gaps | `Daatan/docs` `ai-estimate.md`, rechecked against the code on 2026-12-08 | 2026-12-08 |
