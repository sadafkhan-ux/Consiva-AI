# _unused_quarantine

Files moved here are not dead/broken code — they're one-off manual ops scripts, confirmed to
have zero references anywhere in the repo (no imports, no CI, no Docker, no docs), moved out
of the way so `backend/` only shows actively-used entry points. Nothing is deleted; `git mv`
it back to `backend/` if one of these is needed again.

## reassess_all.py

Re-runs assessment on every RegWatch finding in `REVIEW_REQUIRED` status for one hardcoded
org UUID. Looks like it was written for a specific one-time fix/migration — nothing documents
it as a recurring tool, and nothing in the repo (docs, CI, Dockerfile) calls it.
