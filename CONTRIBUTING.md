# Contributing

Thanks for helping! Bug reports, docs fixes and pull requests are welcome.

## Development setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest --cov          # tests + coverage
.venv/bin/ruff check .          # lint
```

## Guidelines

- Keep it small. The server should stay a single dependency-light package.
- Every behaviour change comes with a test. Protocol changes should cite the
  [expo-updates spec](https://docs.expo.dev/technical-specs/expo-updates-1/) section they follow.
- Anything that becomes part of a file path must go through `validation.py`.
- State changes to a channel happen inside `storage.lock(...)` and re-check the expected state there.
- Do not log raw `eas-client-id` values or tokens.
- Use conventional commit messages (`feat:`, `fix:`, `docs:`, `test:`, `chore:`).

## Reporting security issues

Please do not open a public issue for security problems; contact the maintainers privately
(see the repository's security policy) with a description and reproduction steps.
