# Contributing to SiteTailor

Thank you for helping. Code, drawings, translations, docs, testing and design ideas all count.

## Before you start

1. Follow "Try it" in the [README](README.md) and finish the demo once. It needs no AI model and no graphics card.
2. Pick an issue. `good first issue` and `Easy` are good places to begin.
3. For an `Easy` issue, comment `/assign` and it is yours if it is free. For the others, comment and wait until you are assigned. **At most three open issues at a time, counted across all four SWoC projects.**
4. For a `Hard` issue, post a short plan or sketch first, so that nobody builds the wrong thing.

An assigned issue with no news for seven days gets a reminder, then goes back to the pool.

## Make the change

```bash
git checkout -b short-name-of-the-change
npm ci --prefix templates/astro-onepage    # once, for the tests that build a site
pytest -n auto --dist loadfile             # or name one file: pytest tests/test_studio.py
ruff check src tests
```

`pytest -n` needs `pip install pytest-xdist`. The tests load Google Fonts, so they need an internet connection.

- Change only what the issue asks for. Mention other problems you find; do not fix them in the same pull request.
- Fixing a bug? Add a test that fails without your fix.
- Match the style around your code. No new dependency without asking first.

## Open the pull request

- Link the issue: `Closes #123`.
- Say what you changed and how you tested it.
- For anything people see: before and after screenshots, on a computer and on a phone.
- Wait for the checks to be green, then answer the review.

## Rules of the project

- **A person approves the design.** Never skip that step.
- **No invented facts.** A page may only state what the owner wrote.
- **Local first.** Nothing leaves the computer unless the owner starts it.
- **Accessible.** It works by keyboard and passes the accessibility check.
- **The studio is plain HTML, CSS and JavaScript**, with no build step.
- **The model chooses, tested code builds.** Prefer a new tested part over asking the model to write code.
- **No real businesses' details** in examples, tests or screenshots.

## Common contributions

| You want to | Look at |
|---|---|
| Change the studio | `src/sitetailor/studio/` (`index.html`, `app.js`, `style.css`), `tests/test_studio.py` |
| Add a drawing for a trade | `templates/astro-onepage/src/components/art/`; then the entries for an existing trade in `src/sitetailor/schemas/design_spec.py`; `tests/test_variety.py` |
| Add a language, left to right | `LANGUAGES` in `src/sitetailor/schemas/translation.py`. A fluent speaker must check the words |
| Add a change people can ask for | `src/sitetailor/graph/nodes/changes.py`, `tests/test_changes.py` |
| Change a prompt | `skills/` and `src/sitetailor/graph/nodes/`. The design prompt is almost at its limit: to add a line, remove one |

If you change prompts or schemas and `tests/test_demo.py` fails, the saved demo answers need recording again (`python -m sitetailor.demo`, with the real model). Say so in the pull request if you cannot run it.

## Using AI tools

They are allowed. If you use one, say so in your pull request: which tool, and for what. The template has a place for it. You must understand your change, have tested it, and be able to explain it. Pull requests that are clearly generated and unread will be closed. Rules for coding agents: [AGENTS.md](AGENTS.md).

## Licence

By contributing you agree that your work is published under the [MIT licence](LICENSE). Only add work that is yours or whose licence allows it, and credit it in [THIRD_PARTY.md](THIRD_PARTY.md).
