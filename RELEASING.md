# Releasing opami-protect-litellm

Notes for maintainers. The publish workflow is `.github/workflows/publish.yml`. It publishes with PyPI trusted publishing: no token is stored. It stays switched off until the repository variable `PYPI_PUBLISH_ENABLED` is `true`.

## First release (maintainers only)

1. Make the GitHub repository `opamiai/opami-protect-litellm` public.
2. Create the environment `pypi`, restricted to tags `v*`, with a maintainer as required reviewer. Add a tag ruleset on `v*` that limits create, update and delete to the maintainers.
3. On PyPI, add a pending trusted publisher: project `opami-protect-litellm`, owner `opamiai`, repository `opami-protect-litellm`, workflow `publish.yml`, environment `pypi`. Keep the gap between this step and the first upload short.
4. Create the repository variable `PYPI_PUBLISH_ENABLED` with the value `true`.
5. Tag `v<version>` on `main` and push the tag. Approve the waiting `publish` job.
6. Check `https://pypi.org/project/opami-protect-litellm/`.

## Later releases

Change `__version__` in `opami_guardrail.py` and add a section to `CHANGELOG.md` in a pull request. Merge it, then tag `v<version>` on `main`, push the tag and approve the `publish` job. The build fails when the tag and `__version__` differ.
