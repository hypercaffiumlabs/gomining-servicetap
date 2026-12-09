---
name: capture-cookies
description: Capture a fresh GoMining session (cookies plus its device key) and save it as this repo's GitHub secret. Use when a scheduled run fails with "session expired" (or the older "redirected to login"), when setting up a new account for the first time, or when the user asks to "recapture cookies" / "refresh the session" / "re-login" for a GoMining account.
disable-model-invocation: true
---

# Capture GoMining Session Cookies

This repo's automation authenticates via saved session cookies, not passwords (see `CLAUDE.md`). When a session dies (a "session expired" line in a run log — or the page showing GoMining's signup screen instead of the dashboard), get a fresh one and update the corresponding GitHub secret. This must be done live, with the actual account owner present — only they can complete the Google login step; you never see or ask for their password or 2FA code.

## The device key (required since about 2026-12-03)

GoMining binds every session to an ECDSA key that its web app keeps in the browser's IndexedDB (`gmt-device-key`). Token refreshes must be signed with it; an unsigned refresh revokes the whole session. So a capture is **cookies + device key**, saved together as
`{"cookies": [...], "device": {"userId", "deviceId", "privateJwk", "publicJwk"}}`. A cookies-only capture works for about an hour and then dies (see "Device-bound sessions" in `gomining_maintenance.py`).

The app creates the key as non-extractable, so it has to be planted **before** the login: the app reuses whatever key is already in IndexedDB.

## Procedure

Google blocks scripted logins ("This browser or app may not be secure"), so the account owner logs in themselves and Claude does the rest in a visible browser it can drive: the Playwright MCP (`browser_navigate`, `browser_run_code_unsafe`) or Claude in Chrome (`navigate`, `javascript_tool`). Every step below is plain page JavaScript, so it works in either.

1. Confirm which account (`GOMINING_ACCOUNT_LABELS` in `.github/workflows/maintenance.yml`, e.g. `MAIN` → secret `GOMINING_COOKIES_MAIN`).
2. Open `https://app.gomining.com/login` in a Claude tab. Check with `cookieStore.getAll()` (names only) that there is no `access_token`/`refresh_token`; if there is, stop and ask (a live session in that browser would compete with the bot's).
3. Plant an extractable key: `crypto.subtle.generateKey({name:'ECDSA',namedCurve:'P-256'}, true, ['sign','verify'])`, export the public half as JWK, open IndexedDB `gmt-device-key` at version 2 (create stores `key` and `deviceIds` if missing), put `{privateKey, publicJwk}` at key `current`, clear `deviceIds`, and remove every `localStorage` entry starting with `gmt-device-key:`. Reload the page (the app caches the key in memory), then check the record in IndexedDB is still yours (`privateKey.extractable === true`).
4. Ask the user to log in ("Continue with Google") and say when the dashboard shows. Do not look at Google's pages.
5. Check: the maintenance button renders (`button icon-broom`, no `.nft-page-stub__guest-title`), the IndexedDB key is still the extractable one, and `deviceIds` has exactly one entry (user id → device id).
6. Build the login in the page and copy it with `navigator.clipboard.writeText(...)` (Claude in Chrome blocks token values in tool output; with the Playwright MCP you can return the JSON and write it to a scratch file outside the repo instead): cookies `access_token`, `refresh_token` from `cookieStore.getAll()` as `{name, value, domain: '.gomining.com', path: '/', expires: <seconds>, secure: true, sameSite: 'Lax'}`, plus `device = {userId, deviceId, privateJwk: await crypto.subtle.exportKey('jwk', privateKey), publicJwk}`. Then pipe it into `gh secret set GOMINING_COOKIES_<LABEL>` from inside the repo (`Get-Clipboard -Raw | gh secret set ...` on Windows, `pbpaste | gh secret set ...` on macOS) and clear the clipboard or delete the scratch file.
7. Take the session out of the browser **without logging out** (logging out revokes the bot's copy too): delete the `access_token` and `refresh_token` cookies, `indexedDB.deleteDatabase('gmt-device-key')`, remove the `gmt-device-key:*` localStorage entries, close the tab or browser, and ask the user to close any other GoMining tab in that browser.
8. Verify: `gh workflow run "Daily Service Button Tap"`; the log must show `device key loaded into the browser` and the account OK. The real test is the next run more than an hour later (the first one that needs a signed refresh).

## Notes

- Never echo the raw cookie values in a chat message — they're live bearer credentials for gomining.com. Tool call results aren't shown to the user directly (only your text responses are), so working with them via tool calls is fine; just don't paste them into your own reply.
- If `gh` push/API calls fail with "Repository not found" on a repo that clearly exists, see the GitHub CLI multi-account note in `CLAUDE.md` before proceeding further.
