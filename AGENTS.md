# Pi Browser Harness

Read README.md, docs/referencia.md and skills/pi-browser-harness/SKILL.md before browser work.
Use native project_checks; .pi/checks.json declares offline gates (including `lint-comments` and `typecheck`, matching the static gates of `npm run verify`) and real local smoke. Run `npm run hooks:install` to enable the `.githooks/pre-commit` comment lint and TypeScript typecheck hook locally.
Keep browser profiles, captures, IPC state and logs outside Git. Cloud, logins, recordings and personal tabs are not test fixtures.
When Dependabot bumps `browser-harness`, also bring `browser_use/ax.py` of the newest browser-use release into `python/ax.py`, byte for byte, and move the hash in `test/vendor_test.py`: Dependabot does not see that file.
