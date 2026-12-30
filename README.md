# pi-browser-harness: a real browser for Pi

[![npm](https://img.shields.io/npm/v/@lennix1337/pi-browser-harness)](https://www.npmjs.com/package/@lennix1337/pi-browser-harness)
[![check](https://github.com/lennix1337/pi-browser-harness/actions/workflows/check.yml/badge.svg)](https://github.com/lennix1337/pi-browser-harness/actions/workflows/check.yml)
[![license](https://img.shields.io/npm/l/@lennix1337/pi-browser-harness)](LICENSE)

Tell the [Pi coding agent](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) what you want done on a website. It opens the page, clicks, types, reads the result and answers you, in its own tabs and never in yours.

![Pi buys the cheapest item in a test shop and reports the order total, in five tool calls](https://raw.githubusercontent.com/lennix1337/pi-browser-harness/main/docs/demo.gif)

*A real run on a clean install, at its real speed: 5 tool calls, 19 seconds. The code shown is shortened.*

## Install

```sh
pi install npm:@lennix1337/pi-browser-harness
npm --prefix "$HOME/.pi/agent/npm/node_modules/@lennix1337/pi-browser-harness" run setup
```

The second line creates a private Python environment inside the package. Nothing is installed globally. Run it again after an update.

You need [Node.js](https://nodejs.org) 24.2+, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Chrome, Chromium or Edge.

## Try it

Open `pi` and paste:

> On saucedemo.com (public test shop, user standard_user, password secret_sauce), put the cheapest item in the cart, go through checkout with made-up data, and tell me the order total.

On Linux the browser starts by itself. On Windows and macOS it opens a window, so it has to be started first. Pi's skill knows the command, or run it yourself:

```sh
npm --prefix "$HOME/.pi/agent/npm/node_modules/@lennix1337/pi-browser-harness" run browser -- start
```

## What you can ask

- "Open my local app at 390 px wide, click through the signup and show me what breaks."
- "Make the checkout API answer 500 and check that the page shows an error."
- "Which requests does this page make when I press Save? Show me the one that fails."
- "Record a performance trace of this page and give me LCP, CLS and the long tasks."
- "Fill in this form, but stop before you send it."

## Why this one

- **Few tokens.** Pi reads a page as short lines such as `[8] textbox "Password"`, not as HTML or screenshots. It takes a picture only when it needs one.
- **Few round trips.** One call runs a Python cell with several steps, and variables stay between cells.
- **Your tabs are safe.** The browser has its own profile. The tool acts only on tabs it opened, even when you connect it to a browser you already use.
- **No blind retries.** If a click may have gone through, Pi is told `outcome_uncertain` and to look at the page before it acts again.
- **Local.** No cloud browser, no telemetry and no API key of its own.

This is protection against mistakes, not a sandbox: Pi can still press "Buy" on a real site if you ask it to.

## Settings

All optional, as environment variables:

| Variable | Does |
|---|---|
| `PI_BROWSER_HARNESS_EXECUTABLE` | Uses this browser instead of the one found |
| `PI_BROWSER_HARNESS_PROFILE` | Keeps one profile folder, so logins survive a restart |
| `PI_BROWSER_HARNESS_CDP_URL` | Connects to a browser that is already open, such as `http://127.0.0.1:9222` |
| `PI_BROWSER_HARNESS_PROXY` | Sends the traffic through a proxy, such as `socks5://127.0.0.1:1080` |
| `PI_BROWSER_HARNESS_IDLE_MINUTES` | Closes the browser after this idle time (default 30, `0` never) |

Pi can also drive the browser of another computer over SSH: ask it to open the page with `host: "<ssh name>"`.

## More

- [The skill](skills/pi-browser-harness/SKILL.md): every helper, with examples. Pi reads it by itself.
- [Full reference](docs/referencia.md) (in Portuguese): remote browser, request editing, limits, tests.
- [Issues](https://github.com/lennix1337/pi-browser-harness/issues): tell us what broke.

To work on the code: `git clone`, `npm ci --ignore-scripts`, `npm run setup`, `npm run verify`.

Built on [browser-use/browser-harness](https://github.com/browser-use/browser-harness). MIT license.
