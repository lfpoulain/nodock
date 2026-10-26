# Contributing

Thanks for your interest in NoDock! Issues and pull requests are welcome.

## Bugs and ideas

- **Bug**: open an issue with your NoDock version, your OS, what you did, what you
  expected, and the relevant lines of `nodock.err.log` or of the task log.
- **Idea**: check [ROADMAP.md](ROADMAP.md) first, and open an issue to discuss a large change
  before writing it.
- **Security problem**: see [SECURITY.md](SECURITY.md), not a public issue.

## Pull requests

- Keep them focused, and add or update the tests.
- Run the checks on Linux or WSL (see [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)):

  ```bash
  python -m pip install -c requirements.lock -e '.[dev]'
  ruff check nodock tests
  python -m unittest discover -s tests
  ```

- Update [CHANGELOG.md](CHANGELOG.md) and the docs when the behaviour changes.

## Conventions

- The interface is in French without accents (the tests check it); the docs are in French.
- Plain JavaScript: no framework, no build step, no CDN.
- Saving never changes what runs: only a deploy applies the next deploy.
- External commands go through `jobs.run_command` or `jobs.capture_command`.

By contributing, you agree that your contributions are released under the
[MIT License](LICENSE).
