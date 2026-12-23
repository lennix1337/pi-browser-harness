# Pi Browser Harness

Read README.md and skills/pi-browser-harness/SKILL.md before browser work.
Use native project_checks; .pi/checks.json declares offline gates (including `lint-comments`, `typecheck`, `python-lint`, and `python-format`, matching the static gates of `npm run verify` and CI) and real local smoke. Run `npm run hooks:install` to enable the `.githooks/pre-commit` hook locally (JS/TS comment lint and offline Ruff lint/format checks).
Keep browser profiles, captures, IPC state and logs outside Git. Cloud, logins, recordings and personal tabs are not test fixtures.
