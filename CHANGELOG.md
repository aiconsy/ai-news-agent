# Changelog

## Unreleased

- `uv.lock` is committed and CI installs with `--locked`, so a fresh clone gets the versions that were tested.
- Python floor is 3.11 (3.10 is end of life). CI covers 3.11 and 3.15.
- The feed list and the saved briefing are read and written as UTF-8. The locale encoding (cp1252 on Windows) could not decode a non-ASCII feed name, and could not save a briefing that contained an arrow or CJK text.
- An HTML page that declares no charset is decoded as UTF-8 instead of ISO-8859-1, which turned accented and non-Latin text in article leads into mojibake.
- TTS scratch files are created next to the output with a unique name. A caller that passed an output path without `.ogg` made the intermediate name equal to the final name, so ffmpeg was asked to read and write one file; a failed run also left the files behind.
- `run_pipeline()` creates the runtime directories itself instead of relying on the CLI entry point.
- `fetch_all_feeds()` no longer advertises a `delay` argument that it never used.
- Removed a dead `ssl` assignment that disabled hostname checking for one statement.
- `scripts/run_hourly.sh` is LF-only in the worktree (`.gitattributes`) and passes `shellcheck`.

## 1.3.0

- Shipped as an agent addon. `SKILL.md` is at the repository root for OpenClaw and Hermes installs, including Hostinger managed agents.
- Added `ai-news doctor`, which checks the install and reports which settings are present without printing secrets.

## 1.2.0

- Headlines are remembered only after a briefing is saved. A failed model call no longer drops those stories.
- Speech keeps the space after initials (`U.S. officials`). Broad words such as `default` are no longer treated as crises.
- RSS decks that are already long enough are not fetched again. Tracking parameters no longer split one story into two.
- Feed redirects onto private or metadata hosts are refused, and feeds over 2 MB are skipped.
- The feed list ships inside the package. `FEEDS_PATH` or an existing `config/feeds.json` overrides it.
- Unused `pydub` and `piper-tts` installs were removed. Piper remains an optional external binary.

## 1.1.0

- Ranking uses word boundaries, and only a capped set of ambiguous headlines reaches a model.
- Synthesis receives short leads for new high-value stories, under a character budget.
- Seen headlines refresh their timestamp, so the dedup window actually slides.

## 1.0.0

- First public release of the hourly RSS briefing pipeline.
