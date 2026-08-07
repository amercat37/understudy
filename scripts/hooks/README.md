# Git hooks

## pre-push — run the tests before every push

`.git/hooks/` isn't part of the repo, so after a fresh clone install it once:

```bash
cp scripts/hooks/pre-push .git/hooks/pre-push && chmod +x .git/hooks/pre-push
```

It runs `pytest` and blocks the push if anything fails. Bypass in a pinch with
`git push --no-verify`. Uses `.venv/bin/python` if present, else `python3`.
