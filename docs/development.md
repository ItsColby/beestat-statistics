# Developing Beestat Statistics

See [architecture](architecture.md) for behavior to preserve. Keep user
operations in the [user guide](usage.md).

## Run the checks

Match the [Validate workflow](../.github/workflows/validate.yaml). Run the
pinned [pre-commit hooks](../.pre-commit-config.yaml) before pushing.

```bash
python -m pip install --group dev
pre-commit install
pre-commit run --all-files
```

The Home Assistant suite needs Linux and Python 3.14. In a virtual environment,
run `python -m pip install --group ha-current`, `python -m mypy`, and
`python -m pytest tests`. Name individual test modules while iterating.
Maintain the Core, harness and mypy pins together.

[Upcoming Core](../.github/workflows/upcoming-core.yaml) is advisory.

## Keep source contracts verifiable

Gitleaks combines its defaults and [repository rules](../.gitleaks.toml).
Keep diagnostics, household configuration, databases, credentials and deployment
records outside public source. Use synthetic identities in tests and examples.

For documentation changes, verify claims against their implementation or schema,
check relative links and examples, and preserve translated placeholders and
stable labels. Avoid making prose layout or sentence wording a runtime
compatibility requirement.

Run `python scripts/check_beestat_api_surface.py` to check the
[saved inventory](beestat-api-surface.json) against a verified immutable upstream
revision. Review drift before using `--update`; it replaces the snapshot after
a complete acquisition. Keep integration-use decisions in the
[checker](../scripts/check_beestat_api_surface.py).

## Prepare a release

1. Set `version` in
   [`manifest.json`](../custom_components/beestat_statistics/manifest.json) in a
   "Prepare vX" change and merge it once the Validate workflow's Release gate
   passes on `main`.
2. If the supported Home Assistant Core moved, update `homeassistant` in
   [`hacs.json`](../hacs.json) with the `ha-current` pins.
3. Tag the merged commit `v` plus the manifest version and publish an immutable
   [GitHub Release](https://github.com/ItsColby/beestat-statistics/releases) from that tag.
