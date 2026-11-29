# Repository Rules

- **Automatic Add-on Versioning**: Whenever you make or have uncommitted changes under `watchalert/`:
  1. Check `git diff HEAD -- watchalert/config.yaml watchalert/app/__init__.py` first.
  2. If there is **no** uncommitted version bump yet, increment the patch `version` in **both** `watchalert/config.yaml` and `watchalert/app/__init__.py` (keeping them identical).
  3. If an uncommitted version change already exists in both files, do **not** bump the version again.
- **Docker & Runtime Sync**: Keep `mcr.microsoft.com/playwright/python:vX.Y.Z-noble` in `watchalert/Dockerfile` aligned with `playwright==X.Y.Z` in `watchalert/requirements.txt`, and keep `--loop asyncio` in `watchalert/run.sh`.
- **Git Policy**: Do not auto-push commits; let the user review `git diff` and push manually.
