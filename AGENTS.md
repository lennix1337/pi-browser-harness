# Pi Browser Harness

Read README.md and skills/pi-browser-harness/SKILL.md before browser work.
Use native project_checks; .pi/checks.json declares offline gates (including `lint-comments` and `typecheck`, matching the static gates of `npm run verify`) and real local smoke (`browser-smoke`, `webmcp-smoke`). Run `npm run hooks:install` to enable the `.githooks/pre-commit` comment lint hook locally.
Keep browser profiles, captures, IPC state and logs outside Git. Cloud, logins, recordings and personal tabs are not test fixtures.
