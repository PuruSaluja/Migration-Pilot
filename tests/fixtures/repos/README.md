# Offline fixture repositories (P2-16, FR-4)

Small projects that MigrationPilot's tests run in the sandbox. Their labels (how many tests,
which fail, which are flaky) are in `tests/unit/fixture_repos.py`, and
`tests/unit/test_fixture_repos_docker.py` checks that each behaves as labelled.

| Fixture | Stack | Behaviour |
|---|---|---|
| `py-green` | pip + pytest + pytest-cov, pyright | 6 tests, all pass; one function untested |
| `py-flaky` | pip + pytest | 24 tests; one fails in the second run only (4%, under FR-4's 5%) |
| `py-red` | pip + pytest | 6 tests; one fails every run (a real bug in `shop/cart.py`) |
| `node-green` | npm + jest, a build script | 5 tests, all pass; one function untested |
| `node-red` | npm + jest | 5 tests; one fails every run |

## Dependencies

Nothing is installed from a registry. Run once after cloning (needs the network):

```sh
python3 scripts/fetch-fixture-deps.py
```

It fills `.deps/` (git-ignored) with the npm tarballs and Python wheels, each checked against
the hash committed here. A test copies what a fixture needs into its `vendor/` directory.

## Changing a dependency

- **Node:** edit `package.json`, run `npm install --package-lock-only` in the fixture (in the
  `mpilot/node:22` image), then `python3 scripts/fetch-fixture-deps.py --vendor-lock
  <fixture>/package-lock.json`, which points each entry at `file:vendor/...`.
- **Python:** edit the pins and `--hash` lines in `requirements.txt`.

Then run the fetch script again.
