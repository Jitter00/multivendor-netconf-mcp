# Contributing

- Branches and pull requests only; nothing goes straight to `main`.
- The pull request title is a [Conventional Commit](https://www.conventionalcommits.org)
  (`feat: ...`, `fix: ...`, `docs: ...`, `feat!: ...` for a breaking change). It becomes
  the commit on `main` and decides the next version and the changelog.
- Merging a `feat` or a `fix` releases it: the Release workflow raises the version, tags it
  and publishes to PyPI by itself. Other types (`docs`, `ci`, `chore`, `test`,
  `refactor`) wait for the next one.
- `uv sync`, then `uv run ruff check` and `uv run pytest` before pushing. The tests need
  no router.
- Say in the pull request what was tried against a real or virtual router, on which
  platform and release, and what was not.
- Never commit a `devices.json`, a password or a key.
