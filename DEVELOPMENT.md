# Development

To install in development mode with all required development and testing
dependencies:

    python3 -m venv venv
    source venv/bin/activate
    pip install -e '.[dev]'

To run the tests:

    ./test


## Packaging

Install the `[dev]` extras to build and check a wheel and source distribution
locally:

    python3 -m build
    python3 -m twine check --strict dist/*

## Publishing to PyPI

For each release, update `VERSION` in `miniircd` and the release notes in
`CHANGES`. In [GitHub Releases][releases], publish a release whose tag is `v`
followed by `VERSION`, such as `v2.4` for version `2.4`. Check that **Publish to
PyPI** succeeds in the repository's **Actions** tab.

[releases]: https://github.com/jrosdahl/miniircd/releases
