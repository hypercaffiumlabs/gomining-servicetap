import base64
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import sentry_sdk
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright
from sentry_sdk.crons import capture_checkin
from sentry_sdk.crons.consts import MonitorStatus

DASHBOARD_URL = "https://app.gomining.com/nft-miners"
BUTTON_SELECTOR = "button:has(icon-broom)"
DEBUG_DIR = "debug-artifacts"
MONITOR_SLUG = "gomining-daily-maintenance"

# A single scheduled run may hit a one-off page-load hiccup unrelated to
# whether the saved session is actually valid. Retrying a couple of times
# in-process catches those without waiting for the next scheduled run,
# which can be many hours away.
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 10

# Set by maintenance.yml: "true" when a failure this run doesn't matter yet
# (a later run today will retry, or today's tap already succeeded). Quiet
# failures go to Sentry as warnings, which don't email, and skip the cron
# check-in. Unset (e.g. lock_extend.yml, local runs) means loud, as before.
TAP_QUIET = os.environ.get("TAP_QUIET", "").strip().lower() == "true"

# GitHub Actions sets this automatically for every run -- no need to
# hardcode a repo path, which keeps this script portable to any fork.
REPO = os.environ.get("GITHUB_REPOSITORY")

SENTRY_DSN = os.environ.get("SENTRY_DSN")
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment="production",
        traces_sample_rate=1.0,
        # Local variables in this script include live session cookies
        # (bearer credentials). Sentry's default captures local variable
        # *values* in stack traces -- leaving that on would leak them into
        # Sentry on any exception. Deliberately off, not an oversight.
        include_local_variables=False,
    )

# Session cookies to persist when saving a session; everything else
# (marketing/analytics -- utm_*, _ga, ajs_*, intercom-*, posthog, etc.)
# is auth-irrelevant noise. As of 2026-09-06 GoMining's login sets just
# these three. The older set (brwsr, irtps, sa-user-id*, viewport) was
# dropped on their side, and that change invalidated every existing
# session at once -- forcing a full re-capture (see the capture-cookies
# skill). Note
# access_token is a ~1h JWT; refresh_token is long-lived but rotates on
# use, which is why every successful run re-saves the live cookies (see
# persist_refreshed_cookies).
KEEP_COOKIE_NAMES = ["access_token", "refresh_token", "cf_clearance"]

# ---- Device-bound sessions (GoMining, since about 2026-12-03) ----------------------------------
#
# At login GoMining's web app creates an ECDSA P-256 key pair in the browser (IndexedDB database
# "gmt-device-key", store "key", record "current"), sends the public half with the login and gets
# back a device id (store "deviceIds", keyed by user id). Every token refresh after that must carry
# X-Device-Id and X-Device-Proof, a signature over "<refresh_token>.<unix time>" made with that key.
# A refresh without it is refused and the whole session is revoked ("device_mismatch").
#
# The access token lasts about an hour, so cookies alone only work for an hour after capture; the
# first run that needs a refresh kills the session. The fix: capture the key together with the
# cookies (the capture-cookies skill makes it exportable before the login) and put it back into
# the bot's IndexedDB before GoMining's app loads. The app then signs its own refreshes.
#
# The saved login is therefore either a plain cookie array (old format, no key) or
#   {"cookies": [...], "device": {"userId", "deviceId", "privateJwk", "publicJwk"}}.
DEVICE_DB = "gmt-device-key"
# A same-origin URL the browser never really fetches: run_for_account answers it with an empty
# page, so the key can be written into GoMining's IndexedDB before any of GoMining's code runs.
SEED_PAGE_URL = "https://app.gomining.com/__servicetap_seed"

_SEED_DEVICE_JS = """async (device) => {
  const priv = await crypto.subtle.importKey('jwk', device.privateJwk,
    {name: 'ECDSA', namedCurve: 'P-256'}, false, ['sign']);
  const db = await new Promise((resolve, reject) => {
    const req = indexedDB.open('gmt-device-key', 2);
    req.onupgradeneeded = () => {
      const d = req.result;
      if (!d.objectStoreNames.contains('key')) d.createObjectStore('key');
      if (!d.objectStoreNames.contains('deviceIds')) d.createObjectStore('deviceIds');
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
  await new Promise((resolve, reject) => {
    const tx = db.transaction(['key', 'deviceIds'], 'readwrite');
    tx.objectStore('key').put({privateKey: priv, publicJwk: device.publicJwk}, 'current');
    const ids = tx.objectStore('deviceIds');
    ids.clear();
    ids.put(device.deviceId, device.userId);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
  db.close();
  localStorage.setItem('gmt-device-key:last-user-id', device.userId);
  return true;
}"""

_READ_DEVICE_IDS_JS = """async () => {
  const db = await new Promise((resolve, reject) => {
    const req = indexedDB.open('gmt-device-key', 2);
    req.onupgradeneeded = () => {
      const d = req.result;
      if (!d.objectStoreNames.contains('key')) d.createObjectStore('key');
      if (!d.objectStoreNames.contains('deviceIds')) d.createObjectStore('deviceIds');
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
  const store = db.transaction('deviceIds', 'readonly').objectStore('deviceIds');
  const [keys, values] = await Promise.all([store.getAllKeys(), store.getAll()].map(
    (req) => new Promise((resolve, reject) => {
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    })));
  db.close();
  return keys.map((k, i) => [String(k), values[i]]);
}"""


def _valid_device(device):
    if not isinstance(device, dict):
        return False
    priv, pub = device.get("privateJwk"), device.get("publicJwk")
    return (all(isinstance(device.get(k), str) and device.get(k) for k in ("userId", "deviceId"))
            and isinstance(priv, dict) and priv.get("kty") == "EC" and isinstance(priv.get("d"), str)
            and isinstance(pub, dict) and pub.get("kty") == "EC")


def parse_login(login_json):
    """(cookies, device) from a saved login in either format; device is None if there is no key."""
    data = json.loads(login_json)
    if isinstance(data, list):
        return data, None
    if not isinstance(data, dict) or not isinstance(data.get("cookies"), list):
        raise ValueError("a saved login must be a cookie array or an object with a 'cookies' array")
    device = data.get("device")
    return data["cookies"], (device if _valid_device(device) else None)


def dump_login(cookies, device):
    return json.dumps(cookies if device is None else {"cookies": cookies, "device": device})


def _open_seed_page(context):
    page = context.new_page()
    page.goto(SEED_PAGE_URL, wait_until="domcontentloaded", timeout=15000)
    return page


def seed_device_key(context, label, device):
    """Write the captured device key into this browser before GoMining's app loads."""
    page = _open_seed_page(context)
    try:
        page.evaluate(_SEED_DEVICE_JS, device)
    finally:
        page.close()
    print(f"[{label}] device key loaded into the browser (device id ...{device['deviceId'][-4:]}).")


def current_device(context, label, device):
    """The device record to save after this run. GoMining may hand out a new device id on a
    refresh, and the app stores it in IndexedDB, so read it back. Never raises."""
    if device is None:
        return None
    try:
        page = _open_seed_page(context)
        try:
            ids = dict(page.evaluate(_READ_DEVICE_IDS_JS))
        finally:
            page.close()
        new_id = ids.get(device["userId"])
        if isinstance(new_id, str) and new_id and new_id != device["deviceId"]:
            print(f"[{label}] GoMining issued a new device id; saving it.")
            return {**device, "deviceId": new_id}
    except Exception as exc:  # noqa: BLE001 -- keep the old id rather than lose the save
        print(f"[{label}] WARNING: could not read the device id back ({type(exc).__name__}); "
              "keeping the one this run started with.")
    return device

# Which accounts to run, driven by GOMINING_ACCOUNT_LABELS (comma-separated,
# e.g. "PRIMARY,SECONDARY") so forks can run 1 or N accounts without touching this
# file -- just set that variable and add a matching GOMINING_COOKIES_<LABEL>
# secret for each label in .github/workflows/maintenance.yml.
ACCOUNT_LABELS = [
    label.strip() for label in os.environ.get("GOMINING_ACCOUNT_LABELS", "").split(",")
    if label.strip()
]
ACCOUNTS = [
    {"label": label, "env_var": f"GOMINING_COOKIES_{label.upper()}"}
    for label in ACCOUNT_LABELS
]

# ---- Optional: publish the Mining mode discount to a public calculator ----
#
# The dashboard fetches /api/user/get-my-nft-discount on every load. Its
# `rewardDistributionDiscount` field is the platform-wide Mining mode discount
# (set weekly by the veGOMINING vote), sent as a FRACTION: 0.0135 == 1.35%.
# We read it from that response instead of scraping the page, then keep
# mining-mode.json in CALC_REPO up to date. Entirely optional and fork-safe:
# with CALC_REPO / CALC_REPO_TOKEN unset (as in any fork) none of it runs.
#
# CALC_REPO_TOKEN is a separate fine-grained PAT (Contents: read/write on the
# calculator repo only). It is passed to `gh` per call and never touches the
# GH_TOKEN used for the cookie secrets.
CALC_REPO = os.environ.get("CALC_REPO")
CALC_REPO_TOKEN = os.environ.get("CALC_REPO_TOKEN")
CALC_FILE = "mining-mode.json"
DISCOUNT_API_PATH = "/api/user/get-my-nft-discount"
DISCOUNT_FIELD = "rewardDistributionDiscount"
MAX_DISCOUNT_FRACTION = 0.10  # sanity ceiling (10%); anything above is treated as unreadable
# Re-stamp checked_at at least this often even when the value is unchanged, so
# the calculator's "verified within 7 days" warning means "the job stopped",
# not "the vote hasn't changed". Well under the calculator's 7-day threshold.
HEARTBEAT_DAYS = 2
_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# label -> discount percent read during this run (filled by run_for_account).
mining_discounts = {}


def persist_refreshed_cookies(label, env_var, context, device=None):
    """Save this account's current cookies back to its GitHub secret.

    The site appears to rotate its refresh token on use — the first
    time a saved session is used to silently renew, the old refresh
    token stops working. Called whenever the session was confirmed
    authenticated during this run, not only on a fully successful
    tap: the rotation happens on page load (see `authenticated` in
    run_for_account), so a run that authenticates fine but then fails
    for an unrelated reason (the click never registers, a later retry
    hits a load error) would otherwise strand the newly-rotated
    cookies in memory and leave the stored secret one rotation behind
    — dead the next time it's used.
    """
    if not os.environ.get("GH_TOKEN"):
        print(f"[{label}] skipping secret refresh — no GH_TOKEN available (expected when testing locally).")
        return

    if not REPO:
        print(f"[{label}] skipping secret refresh — GITHUB_REPOSITORY not set (expected when testing locally).")
        return

    cookies = context.cookies()
    relevant = [c for c in cookies if c["domain"].endswith("gomining.com") and c["name"] in KEEP_COOKIE_NAMES]
    cookies_json = dump_login(relevant, device)

    try:
        subprocess.run(
            ["gh", "secret", "set", env_var, "--repo", REPO, "--body", cookies_json],
            check=True, capture_output=True, text=True, timeout=30,
        )
        print(f"[{label}] refreshed {env_var} with the current session cookies.")
    except subprocess.CalledProcessError as exc:
        print(f"[{label}] WARNING: could not refresh {env_var} — {exc.stderr.strip()}")
    except Exception as exc:
        print(f"[{label}] WARNING: could not refresh {env_var} — {exc}")


# ---- Where the refreshed login is kept between runs ------------------------------------------
#
# GoMining rotates the refresh token every time it is used, so each run has to save the NEW login
# for the next one. Two ways to do that:
#
#   COOKIE_STORE=secret (default): write it back to the repo's GitHub Secret with `gh secret set`
#       (persist_refreshed_cookies above). Needs GH_TOKEN: a fine-grained personal access token the
#       user has to create by hand.
#   COOKIE_STORE=cache (opt-in): keep it in the GitHub Actions cache instead, ENCRYPTED with a key
#       held in the COOKIE_CACHE_KEY repo secret. No personal access token at all. The workflow
#       restores the cache directory before this script runs and saves it afterwards; this code only
#       reads and writes one encrypted file per account. A plain cache would be weaker than a secret
#       (a workflow from an approved fork PR can restore caches from the base branch), so the file is
#       useless without the key, and the key lives in a secret.
#
# In cache mode the GitHub Secret GOMINING_COOKIES_<LABEL> is only the SEED: the first run (and the
# first run after the user re-captures a login) starts from it, every later run starts from the
# newest saved login. A fingerprint of the seed is stored inside the saved login, so a freshly
# re-captured seed always wins over an older saved one.
COOKIE_STORE = os.environ.get("COOKIE_STORE", "secret").strip().lower()
COOKIE_CACHE_DIR = os.environ.get("COOKIE_CACHE_DIR", "cookie-cache")
COOKIE_CACHE_KEY = os.environ.get("COOKIE_CACHE_KEY", "").strip()
COOKIE_CACHE_VERSION = 1

# label -> fingerprint of the seed secret this run started from, and which store the login came from
seed_fingerprints = {}
cookie_sources = {}


def _fernet():
    # Imported lazily so the default (secret) mode never needs this package.
    from cryptography.fernet import Fernet
    return Fernet(COOKIE_CACHE_KEY.encode())


def cookie_store_config_error():
    """Why the configured cookie store can't work, or None if it's fine."""
    if COOKIE_STORE not in ("secret", "cache"):
        return f"COOKIE_STORE must be 'secret' or 'cache', not {COOKIE_STORE!r}."
    if COOKIE_STORE != "cache":
        return None
    if not COOKIE_CACHE_KEY:
        return "COOKIE_STORE is 'cache' but the COOKIE_CACHE_KEY secret is empty or missing."
    try:
        _fernet()
    except Exception as exc:  # noqa: BLE001
        return f"COOKIE_CACHE_KEY is not a valid key ({type(exc).__name__})."
    return None


def _seed_fingerprint(seed_json):
    return hashlib.sha256(seed_json.encode("utf-8")).hexdigest()[:16]


def _cache_file(label):
    return os.path.join(COOKIE_CACHE_DIR, f"{label}.enc")


def _has_login(cookies):
    names = {c.get("name") for c in cookies if isinstance(c, dict) and c.get("value")}
    return {"access_token", "refresh_token"} <= names


def load_cookies_for_run(label, seed_json):
    """The cookies (as JSON) this account's run should start from. Never raises.

    Cache mode: the newest saved login, if it was saved from the CURRENT seed secret and still
    decrypts; otherwise the seed. Secret mode: the seed, untouched.
    """
    seed_fingerprints[label] = _seed_fingerprint(seed_json)
    cookie_sources[label] = "secret"
    if COOKIE_STORE != "cache":
        return seed_json
    path = _cache_file(label)
    if not os.path.exists(path):
        print(f"[{label}] cookie store: no saved login yet -- starting from the repo secret.")
        return seed_json
    try:
        with open(path, "rb") as f:
            payload = json.loads(_fernet().decrypt(f.read()))
        if payload.get("v") != COOKIE_CACHE_VERSION:
            raise ValueError("unknown format version")
        if payload.get("seed") != seed_fingerprints[label]:
            print(f"[{label}] cookie store: the repo secret was replaced since the last save -- "
                  "using the new secret and ignoring the older saved login.")
            return seed_json
        cookies = payload.get("cookies")
        if not isinstance(cookies, list) or not _has_login(cookies):
            raise ValueError("saved login is incomplete")
        device = payload.get("device")
        cookie_sources[label] = "cache"
        print(f"[{label}] cookie store: using the saved login from {payload.get('saved_at', 'an earlier run')}.")
        return dump_login(cookies, device if _valid_device(device) else None)
    except Exception as exc:  # noqa: BLE001 -- a bad, old or foreign cache must never break the run
        print(f"[{label}] cookie store: the saved login could not be used ({type(exc).__name__}) -- "
              "falling back to the repo secret.")
        return seed_json


def persist_cookies_to_cache(label, context, device=None):
    """Save this account's current login, encrypted, for the next run's restore step. Never raises.

    Like persist_refreshed_cookies, called whenever the session was confirmed authenticated, so a
    run that logs in fine but fails later still leaves the newest login behind.
    """
    if not COOKIE_CACHE_KEY:
        print(f"[{label}] WARNING: not saving the login -- COOKIE_CACHE_KEY is missing.")
        return
    try:
        cookies = [c for c in context.cookies()
                   if c["domain"].endswith("gomining.com") and c["name"] in KEEP_COOKIE_NAMES]
        if not _has_login(cookies):
            print(f"[{label}] WARNING: not saving the login -- this run's browser has no complete login.")
            return
        payload = {
            "v": COOKIE_CACHE_VERSION,
            "seed": seed_fingerprints.get(label),
            "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cookies": cookies,
        }
        if device is not None:
            payload["device"] = device
        os.makedirs(COOKIE_CACHE_DIR, exist_ok=True)
        path = _cache_file(label)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(_fernet().encrypt(json.dumps(payload).encode("utf-8")))
        os.replace(tmp, path)
        print(f"[{label}] cookie store: saved this run's login (encrypted) for the next run.")
        # tells the workflow's "save cache" step there is something new to save
        set_github_output("cookies_updated", "true")
    except Exception as exc:  # noqa: BLE001
        print(f"[{label}] WARNING: could not save the login ({type(exc).__name__}) -- "
              "the NEXT run may report a dead session.")


def set_github_output(name, value):
    """Expose a step output to the workflow (no-op outside GitHub Actions)."""
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        with open(output_file, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def _find_field(node, name, depth=0):
    """First value stored under key `name`, searching nested dicts/lists (bounded).

    The API wraps its data (the field is not at the top level of the JSON), so a
    top-level lookup finds nothing.
    """
    if depth > 6:
        return None
    if isinstance(node, dict):
        if name in node:
            return node[name]
        children = node.values()
    elif isinstance(node, list):
        children = node[:50]
    else:
        return None
    for child in children:
        found = _find_field(child, name, depth + 1)
        if found is not None:
            return found
    return None


def parse_mining_discount(payload):
    """Mining mode discount as a percent (1.35) from the discount API payload.

    Returns None unless the field is a real number within [0, MAX_DISCOUNT_FRACTION].
    Strict on purpose: a bool, string or null must never be coerced into a
    discount (float(None)/float("") style coercions would publish a wrong 0%).
    """
    value = _find_field(payload, DISCOUNT_FIELD)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= MAX_DISCOUNT_FRACTION:
        return None
    return round(value * 100, 4)


def read_mining_discount(captured, label):
    """Read the discount from the response(s) the dashboard already fetched. Never raises."""
    for response in reversed(captured):
        try:
            payload = response.json()
            percent = parse_mining_discount(payload)
        except Exception as exc:
            print(f"[{label}] mining discount: couldn't read a response ({type(exc).__name__}).")
            continue
        if percent is not None:
            return percent
        # Key NAMES only (never values): shows whether the shape changed, and stays
        # safe in a public Actions log.
        shape = sorted(payload)[:20] if isinstance(payload, dict) else type(payload).__name__
        print(f"[{label}] mining discount: response had no usable '{DISCOUNT_FIELD}' "
              f"(top-level keys: {shape}).")
    return None


def read_discount_on_fresh_page(context, label):
    """Load the dashboard once more on a fresh page and read the discount it fetches.

    This is the method the discovery probe proved live. (Reading it off the tap's
    own first page load was tried and found nothing: that load doesn't reliably
    request this data, while a second load in the same session does.) Records the
    result in mining_discounts. Best-effort: never raises, never touches the tap.

    If nothing is found it logs the /api/ URL *paths* seen (no queries, bodies or
    cookies; Actions logs on a public repo are world-readable) so the next look
    doesn't need another probe.
    """
    page = None
    try:
        page = context.new_page()
        captured, api_paths = [], []

        # A real function: Playwright can't wrap a builtin such as list.append
        # as an event listener (AttributeError: ... '_pw_impl_instance_').
        def on_response(response):
            path = urlsplit(response.url).path
            if path == DISCOUNT_API_PATH:
                captured.append(response)
            elif path.startswith("/api/") and path not in api_paths and len(api_paths) < 25:
                api_paths.append(path)

        page.on("response", on_response)
        page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=30000)
        for _ in range(10):  # up to ~10s for the app to make its data requests
            if captured:
                break
            page.wait_for_timeout(1000)

        percent = read_mining_discount(captured, label)
        if percent is None:
            print(f"[{label}] mining discount: not found ({len(captured)} matching response(s); "
                  f"/api/ paths seen: {api_paths}).")
        else:
            mining_discounts[label] = percent
            print(f"[{label}] Mining mode discount read: {percent}%")
    except Exception as exc:
        print(f"[{label}] mining discount read failed ({type(exc).__name__}); tap unaffected.")
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def plan_mining_mode_file(current, percent, now):
    """Return (new_contents, value_changed) for mining-mode.json, or None if nothing needs writing.

    Writes when the value changed (stamping changed_at), or when the last
    check is older than HEARTBEAT_DAYS (stamping only checked_at).
    """
    stamp = now.strftime(_ISO_FORMAT)
    current = current if isinstance(current, dict) else {}
    old = current.get("value")
    unchanged = (
        isinstance(old, (int, float)) and not isinstance(old, bool)
        and abs(old - percent) < 1e-9
    )
    source = "GoMining app (nightly ServiceTap run)"

    if not unchanged:
        return {"value": percent, "changed_at": stamp, "checked_at": stamp, "source": source}, True

    try:
        checked = datetime.strptime(current.get("checked_at", ""), _ISO_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        checked = None
    if checked is None or now - checked >= timedelta(days=HEARTBEAT_DAYS):
        return {
            "value": percent,
            "changed_at": current.get("changed_at") or stamp,
            "checked_at": stamp,
            "source": source,
        }, False
    return None


def _calc_gh(*args):
    """`gh api ...` against the calculator repo, authenticated with CALC_REPO_TOKEN only."""
    return subprocess.run(
        ["gh", "api", *args],
        check=True, capture_output=True, text=True, timeout=30,
        env={**os.environ, "GH_TOKEN": CALC_REPO_TOKEN},
    )


def _publish_calc_json(filename, make_plan, commit_message):
    """Read `filename` from CALC_REPO, let `make_plan(current, now)` decide, write if needed.

    `make_plan` returns (new_contents, value_changed) or None for "nothing to write";
    `commit_message(new_contents, value_changed)` builds the commit message. Returns
    that (new_contents, value_changed) pair, or None if nothing was written. Retries once
    if the file changed under us (409/422); anything else raises (callers catch).
    """
    path = f"repos/{CALC_REPO}/contents/{filename}"
    for attempt in (1, 2):
        sha, current = None, None
        try:
            meta = json.loads(_calc_gh(path).stdout)
            sha = meta["sha"]
            current = json.loads(base64.b64decode(meta["content"]))
        except subprocess.CalledProcessError as exc:
            if "404" not in (exc.stderr or ""):
                raise  # not simply "file doesn't exist yet"
        plan = make_plan(current, datetime.now(timezone.utc))
        if plan is None:
            return None
        new, changed = plan
        args = [
            "-X", "PUT", path,
            "-f", f"message={commit_message(new, changed)}",
            "-f", "content=" + base64.b64encode((json.dumps(new, indent=2) + "\n").encode()).decode(),
        ]
        if sha:
            args += ["-f", f"sha={sha}"]
        try:
            _calc_gh(*args)
        except subprocess.CalledProcessError as exc:
            if attempt == 1 and any(code in (exc.stderr or "") for code in ("409", "422")):
                continue
            raise
        return new, changed
    return None


def publish_mining_discount(discounts):
    """Keep CALC_FILE in CALC_REPO in step with the discount read this run.

    Best-effort by design: it never raises and never affects the run's result.
    The daily tap is what matters; if this fails, the calculator's own
    "not verified in 7 days" warning is the backstop.
    """
    if not (CALC_REPO and CALC_REPO_TOKEN):
        return  # optional feature, not configured (e.g. a fork)
    label = "mining-discount"
    try:
        if not discounts:
            report(label, "couldn't read the Mining mode discount from any account; "
                          f"leaving {CALC_FILE} unchanged.", level="warning")
            return
        percent = max(discounts.values())  # platform-wide; an account in another mode could read lower
        if len(set(discounts.values())) > 1:
            print(f"[{label}] accounts read different values ({discounts}); using the highest.")
        result = _publish_calc_json(
            CALC_FILE,
            lambda current, now: plan_mining_mode_file(current, percent, now),
            lambda new, changed: f"Mining mode discount: {'now' if changed else 'still'} {percent}% (nightly check)",
        )
        if result is None:
            print(f"[{label}] {CALC_FILE} already current ({percent}%, checked recently) — nothing to write.")
        else:
            print(f"[{label}] wrote {CALC_FILE}: {percent}% ({'changed' if result[1] else 'heartbeat'}).")
    except Exception as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        report(label, f"couldn't update {CALC_FILE} — {detail.strip()[:300]}", level="warning")


# ---- Lock rewards model -> the calculator's lock-model.json ----
#
# The lock page (Governance > My lock) loads two platform-wide datasets that fully
# determine GoMining's veGOMINING reward model (verified against GoMining's own Lock
# Calculator: weekly reward within 0.001% for 10K-10M GMT, every lock period):
#   * POST /api/ve-gomining-lock/statistics: totalVotes per network (sum = all lockers' votes)
#   * POST /api/mint-and-burn/index: weekly mint cycles; the `mintReward` receiver of the
#     latest cycle is the weekly reward pool shared among all votes.
# Amounts arrive as wei-style numbers (1e18 = 1 GMT).
LOCK_FILE = "lock-model.json"
LOCK_PAGE_URL = "https://app.gomining.com/lock/ve-my-lock"
STATS_PATH = "/api/ve-gomining-lock/statistics"
MINT_BURN_PATH = "/api/mint-and-burn/index"
POOL_LABEL = "mintReward"
CYCLE_WINDOW = timedelta(days=3)      # records this close to the newest one are the same weekly cycle
VOTES_RANGE = (1e6, 1e11)
POOL_RANGE = (1e3, 1e8)
YIELD_RANGE = (0.05, 1.0)             # implied yearly income per vote (0.23 today)
YIELD_TOLERANCE = 0.02                # vs the statistics' own yearlyIncomePerVote (rounded to 2 decimals)
# Rewrite only when something moved materially (votes drift a little every day; the pool
# steps at each Tuesday cycle) or when the heartbeat is due (HEARTBEAT_DAYS).
VOTES_CHANGE = 0.0025
POOL_CHANGE = 0.0005

# label -> {"total_votes", "weekly_pool_gmt", "cycle"} read during this run.
lock_models = {}


def _wei_to_gmt(value):
    """Wei-style number or numeric string -> GMT (float), or None. Rejects bool/NaN/inf/negative."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number / 1e18


def _api_rows(payload, what):
    rows = payload.get("data", {}).get("array") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{what}: no data.array rows")
    return rows


def parse_lock_model(stats_payload, mint_payload):
    """{"total_votes", "weekly_pool_gmt", "cycle"} from the two lock-page responses.

    Raises ValueError (with a public-log-safe reason) when anything is missing or implausible.
    Strict on purpose: a wrong pool or vote count silently changes every result on the calculator.
    """
    stats = _api_rows(stats_payload, "statistics")
    votes, reported = 0.0, []
    for item in stats:
        part = _wei_to_gmt(item.get("totalVotes") if isinstance(item, dict) else None)
        if part is None:
            raise ValueError("statistics: a totalVotes value is missing or not a number")
        votes += part
        rate = item.get("yearlyIncomePerVote")
        if isinstance(rate, (int, float)) and not isinstance(rate, bool):
            reported.append(rate)

    latest, cycle_rows = None, []
    for row in _api_rows(mint_payload, "mint-and-burn"):
        try:
            created = datetime.fromisoformat(str(row.get("createdAt")).replace("Z", "+00:00"))
        except ValueError:
            continue
        receivers = [r for r in (row.get("mintReceivers") or []) if isinstance(r, dict) and r.get("label") == POOL_LABEL]
        if not receivers:
            continue
        cycle_rows.append((created, receivers))
        latest = created if latest is None or created > latest else latest
    if latest is None:
        raise ValueError(f"mint-and-burn: no cycle with a '{POOL_LABEL}' receiver")
    pool = 0.0
    for created, receivers in cycle_rows:
        if latest - created > CYCLE_WINDOW:
            continue
        for receiver in receivers:
            part = _wei_to_gmt(receiver.get("value"))
            if part is None:
                raise ValueError(f"mint-and-burn: a {POOL_LABEL} value is missing or not a number")
            pool += part

    if not VOTES_RANGE[0] <= votes <= VOTES_RANGE[1]:
        raise ValueError(f"total votes {votes:.0f} outside the sane range")
    if not POOL_RANGE[0] <= pool <= POOL_RANGE[1]:
        raise ValueError(f"weekly pool {pool:.0f} outside the sane range")
    implied = 365 / 7 * pool / votes
    if not YIELD_RANGE[0] <= implied <= YIELD_RANGE[1]:
        raise ValueError(f"implied yearly income per vote {implied:.3f} outside the sane range")
    for rate in reported:
        if abs(implied - rate) > YIELD_TOLERANCE:
            raise ValueError(f"implied yearly income per vote {implied:.3f} disagrees with GoMining's own {rate}")
    return {
        "total_votes": round(votes, 2),
        "weekly_pool_gmt": round(pool, 2),
        "cycle": latest.date().isoformat(),
    }


def read_lock_model_on_fresh_page(context, label):
    """Load the lock page once and read the two datasets it fetches. Never raises.

    Records the result in lock_models. If it can't be read, logs why (a reason string, the
    response counts and /api/ URL paths; never bodies, queries or cookies).
    """
    page = None
    try:
        page = context.new_page()
        captured, api_paths = {}, []

        # A real function: Playwright can't wrap a builtin such as dict.__setitem__ as a listener.
        def on_response(response):
            path = urlsplit(response.url).path
            if path in (STATS_PATH, MINT_BURN_PATH):
                captured[path] = response
            elif path.startswith("/api/") and path not in api_paths and len(api_paths) < 25:
                api_paths.append(path)

        page.on("response", on_response)
        page.goto(LOCK_PAGE_URL, wait_until="domcontentloaded", timeout=30000)
        for _ in range(20):  # up to ~20s for the app to make its data requests
            if len(captured) == 2:
                break
            page.wait_for_timeout(1000)

        if len(captured) < 2:
            print(f"[{label}] lock model: not found (captured {sorted(captured)}; /api/ paths seen: {api_paths}).")
            return
        model = parse_lock_model(captured[STATS_PATH].json(), captured[MINT_BURN_PATH].json())
        lock_models[label] = model
        print(f"[{label}] Lock model read: votes={model['total_votes']:.0f} pool={model['weekly_pool_gmt']:.2f} GMT/wk "
              f"(cycle {model['cycle']}).")
    except ValueError as exc:
        print(f"[{label}] lock model: rejected — {exc}")
    except Exception as exc:
        print(f"[{label}] lock model read failed ({type(exc).__name__}); tap unaffected.")
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def plan_lock_model_file(current, model, now):
    """Return (new_contents, value_changed) for lock-model.json, or None if nothing needs writing."""
    stamp = now.strftime(_ISO_FORMAT)
    current = current if isinstance(current, dict) else {}

    def num(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0

    old_votes, old_pool = current.get("total_votes"), current.get("weekly_pool_gmt")
    moved = (
        not (num(old_votes) and num(old_pool))
        or abs(model["total_votes"] - old_votes) / old_votes > VOTES_CHANGE
        or abs(model["weekly_pool_gmt"] - old_pool) / old_pool > POOL_CHANGE
    )
    fresh = {
        "total_votes": model["total_votes"],
        "weekly_pool_gmt": model["weekly_pool_gmt"],
        "cycle": model["cycle"],
    }
    source = "GoMining app: lock statistics + latest mint cycle (nightly ServiceTap run)"
    if moved:
        return {**fresh, "changed_at": stamp, "checked_at": stamp, "source": source}, True

    try:
        checked = datetime.strptime(current.get("checked_at", ""), _ISO_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        checked = None
    if checked is None or now - checked >= timedelta(days=HEARTBEAT_DAYS):
        return {**fresh, "changed_at": current.get("changed_at") or stamp, "checked_at": stamp, "source": source}, False
    return None


def publish_lock_model(models):
    """Keep LOCK_FILE in CALC_REPO in step with the lock model read this run. Never raises."""
    if not (CALC_REPO and CALC_REPO_TOKEN):
        return  # optional feature, not configured (e.g. a fork)
    label = "lock-model"
    try:
        if not models:
            report(label, f"couldn't read the lock model from any account; leaving {LOCK_FILE} unchanged.", level="warning")
            return
        model = next(iter(models.values()))
        result = _publish_calc_json(
            LOCK_FILE,
            lambda current, now: plan_lock_model_file(current, model, now),
            lambda new, changed: (f"Lock model: {'updated' if changed else 'still'} pool "
                                  f"{new['weekly_pool_gmt']:.0f} GMT/wk, votes {new['total_votes'] / 1e6:.1f}M (nightly check)"),
        )
        if result is None:
            print(f"[{label}] {LOCK_FILE} already current — nothing to write.")
        else:
            print(f"[{label}] wrote {LOCK_FILE}: pool {model['weekly_pool_gmt']:.2f}, votes {model['total_votes']:.0f} "
                  f"({'changed' if result[1] else 'heartbeat'}).")
    except Exception as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        report(label, f"couldn't update {LOCK_FILE} — {detail.strip()[:300]}", level="warning")


# ---- Weekly veGOMINING lock re-extension ----
#
# A lock's votes and discount decay unless its end date is pushed back out to the
# platform's max period roughly weekly ("re-maxing"). This reuses the account's
# already-authenticated session to do that for every position GoMining's own
# find-by-user call reports, skipping any position under that account's configured
# GMT threshold (so a small/dust position is left alone). Off by default: only the
# weekly lock_extend.yml workflow sets RUN_LOCK_EXTEND, so the nightly maintenance
# run never touches locks.
RUN_LOCK_EXTEND = os.environ.get("RUN_LOCK_EXTEND", "").strip().lower() in ("1", "true", "yes")
POSITIONS_PATH = "/api/ve-gomining-lock/find-by-user"
LOCK_VIEW_URL = "https://app.gomining.com/lock/ve-my-lock/{network}/view/{id}/edit?mode=date"

# Failures during this run's lock re-extension (label, short position id or None, detail) --
# folded into the run's overall pass/fail alongside the daily tap: a missed re-extension is
# a real problem (decaying votes/discount), not the purely cosmetic case the CALC_REPO
# features above are.
lock_extend_failures = []


def lock_skip_threshold_gmt(label):
    """GMT amount below which a position is left untouched for this account, or None (no skip).

    From LOCK_SKIP_THRESHOLD_<LABEL> (e.g. LOCK_SKIP_THRESHOLD_SECONDARY=50). Unset for an
    account means every position on it is re-extended.
    """
    raw = os.environ.get(f"LOCK_SKIP_THRESHOLD_{label.upper()}")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def read_positions_on_fresh_page(context, label):
    """This account's veGOMINING lock positions: [{"id","network","amount_gmt","days_to_expire"}].

    Reads the same POSITIONS_PATH call the Governance > My Lock page itself makes on load,
    rather than scraping that page's own position-list markup (unversioned Angular output,
    and not something to click blindly on a page that locks real funds). Never raises;
    returns [] if the call isn't seen or the shape is unexpected.
    """
    page = None
    try:
        page = context.new_page()
        captured = []

        def on_response(response):
            if urlsplit(response.url).path == POSITIONS_PATH:
                captured.append(response)

        page.on("response", on_response)
        page.goto(LOCK_PAGE_URL, wait_until="domcontentloaded", timeout=30000)
        for _ in range(20):  # up to ~20s for the app to make its data requests
            if captured:
                break
            page.wait_for_timeout(1000)

        if not captured:
            print(f"[{label}] lock positions: not found (no {POSITIONS_PATH} response).")
            return []

        rows = captured[-1].json().get("data", {}).get("array")
        if not isinstance(rows, list):
            print(f"[{label}] lock positions: unexpected response shape.")
            return []

        positions = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            pid, network = row.get("id"), row.get("network")
            amount = _wei_to_gmt(row.get("amountNumeric"))
            days = row.get("daysToExpire")
            valid_days = isinstance(days, (int, float)) and not isinstance(days, bool)
            if not (isinstance(pid, str) and isinstance(network, str) and amount is not None and valid_days):
                continue
            positions.append({"id": pid, "network": network, "amount_gmt": amount, "days_to_expire": days})

        summary = ", ".join(f"{p['amount_gmt']:.2f} GMT" for p in positions)
        print(f"[{label}] lock positions read: {len(positions)} ({summary}).")
        return positions
    except Exception as exc:
        print(f"[{label}] lock positions read failed ({type(exc).__name__}); lock-extend skipped this run.")
        return []
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def extend_lock_position(context, label, position):
    """Re-extend one lock position to the platform's Max period. Never raises.

    Verifies against the account's own data afterward (days_to_expire must have grown),
    not just whether the clicks completed -- a click sequence that "succeeds" but doesn't
    actually move the account's lock is exactly the silent-failure case this is meant to catch.
    """
    pid, network, before_days = position["id"], position["network"], position["days_to_expire"]
    url = LOCK_VIEW_URL.format(network=network, id=pid)
    page = None
    try:
        page = context.new_page()
        # The flow ends in a confirmation prompt; GoMining's own version of it is an
        # in-page modal (Cancel/Confirm), but accept any native dialog too (e.g. a stray
        # beforeunload) since the only action ever taken on this page is the intended one.
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(url, wait_until="domcontentloaded", timeout=30000)

        max_btn = page.get_by_role("button", name="Max", exact=True)
        try:
            max_btn.wait_for(state="visible", timeout=8000)
        except PlaywrightTimeoutError:
            # GoMining only offers the "Max" quick-pick when there's room to extend
            # further than the lock's current end date. A lock already at (or within
            # about a week of) the platform's max period instead shows only a "Custom"
            # date picker, pre-filled with an arbitrary +1-week date -- there's nothing
            # worth re-extending to today. Same treatment as the daily tap's
            # already-on-cooldown case: nothing to do, not a failure.
            if page.get_by_role("button", name="Custom", exact=True).is_visible():
                print(f"[{label}] lock {pid[:8]} ({position['amount_gmt']:.2f} GMT): "
                      f"already at (or within about a week of) the max period -- nothing to extend today.")
                return True
            raise  # neither button present -- an unrecognized page state; let the except below report it

        max_btn.click()
        page.wait_for_timeout(500)
        page.get_by_role("button", name="Next", exact=True).click(timeout=10000)
        page.wait_for_timeout(500)
        page.get_by_role("button", name="Lock", exact=True).click(timeout=10000)
        page.get_by_role("button", name="Confirm", exact=True).click(timeout=10000)
        page.wait_for_timeout(2000)

        fresh = read_positions_on_fresh_page(context, label)
        after = next((p for p in fresh if p["id"] == pid), None)
        if after is None:
            print(f"[{label}] lock {pid[:8]}: could not verify after extending (position not found on re-read).")
            return False
        if after["days_to_expire"] <= before_days + 0.1:
            print(f"[{label}] lock {pid[:8]}: days-to-expire did not increase "
                  f"({before_days:.1f} -> {after['days_to_expire']:.1f}) -- treating as failed.")
            return False

        print(f"[{label}] lock {pid[:8]} ({position['amount_gmt']:.2f} GMT): re-extended "
              f"({before_days:.1f} -> {after['days_to_expire']:.1f} days to expire).")
        return True
    except Exception as exc:
        print(f"[{label}] lock {pid[:8]} ({position['amount_gmt']:.2f} GMT): FAILED to extend "
              f"({type(exc).__name__}: {exc}).")
        if page is not None:
            os.makedirs(DEBUG_DIR, exist_ok=True)
            try:
                page.screenshot(path=f"{DEBUG_DIR}/{label}-lock-{pid[:8]}-failure.png", full_page=True)
            except Exception:
                pass
        return False
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def extend_locks_for_account(context, label):
    """Re-extend every qualifying lock position on this account to Max.

    Best-effort per position: one position failing is reported and counted in
    lock_extend_failures, but does not stop the others or the rest of the run.
    """
    positions = read_positions_on_fresh_page(context, label)
    if not positions:
        report(label, "could not read this account's lock positions -- lock re-extend skipped this run.")
        lock_extend_failures.append((label, None, "could not read lock positions"))
        return

    threshold = lock_skip_threshold_gmt(label)
    for position in positions:
        pid_short = position["id"][:8]
        if position["amount_gmt"] <= 0:
            # An empty/closed position (0 GMT still listed by the API) -- nothing to
            # lock or extend, regardless of the account's threshold.
            print(f"[{label}] lock {pid_short}: 0 GMT locked -- nothing to extend, left alone.")
            continue
        if threshold is not None and position["amount_gmt"] < threshold:
            print(f"[{label}] lock {pid_short} ({position['amount_gmt']:.2f} GMT): "
                  f"below the {threshold:g} GMT skip threshold -- left alone.")
            continue
        if not extend_lock_position(context, label, position):
            report(label, f"could not re-extend lock {pid_short} "
                          f"({position['amount_gmt']:.2f} GMT) -- check it by hand.")
            lock_extend_failures.append((label, pid_short, f"{position['amount_gmt']:.2f} GMT"))



# ---- Optional: reward plan (TH / GOMINING / BTC, alternating or fixed) and pool ----
#
# GoMining's reward setting (Settings pop-up on the miners page) sends each day's reward to one
# of three places: TH on one miner ("TH"), GOMINING tokens in the wallet ("GMT"), or plain BTC
# (Reinvestment switched off, "BTC"). The pop-up also chooses the mining pool. Per account, this
# keeps one choice indefinitely or alternates between up to three on a repeating schedule
# (e.g. 5 days TH, 5 days GOMINING, 3 days BTC), and can hold the pool at a chosen value. Off
# unless the account has repo Variables (written by the settings page and the setup wizard; the
# workflow passes all Variables in as GH_VARS):
#
#   REWARD_PLAN_<LABEL>       "GMT" (keep one) or "TH:5,GMT:5,BTC:3" (alternate, in that order)
#   REWARD_START_<LABEL>      YYYY-MM-DD, day 1 of the plan's first stretch; default 2026-01-01
#   REWARD_TH_MINER_<LABEL>   optional miner number, e.g. 123456; default = biggest listed miner
#   REWARD_POOL_<LABEL>       optional pool name as GoMining shows it, e.g. "Antpool"
#
# v15/v16's REWARD_TH_DAYS_<LABEL> / REWARD_GMT_DAYS_<LABEL> are still read when there's no plan.
#
# The day is counted from the start date, never from "the last switch", so a missed night can't
# shift the cycle. Payouts happen in the US morning, after the whole nightly window, so every
# run of the night (including the 23:xx UTC one) works for the NEXT payout: the date used is the
# UTC date one hour from now. Best-effort like the other extras: a problem is a Sentry warning,
# never a failed tap. The page itself is driven (not the API) so the account's other settings
# (maintenance in GOMINING, reward protection) are left exactly as they are.
REWARD_SETTINGS_URL = DASHBOARD_URL + "?modal=reward-settings"
REWARD_SAVE_PATH = "/api/user/change-incomes-settings"
REWARD_DEFAULT_START = "2026-01-01"
REWARD_MAX_DAYS = 365
REWARD_MODES = ("TH", "GMT", "BTC")
REWARD_MODE_NAMES = {"TH": "TH", "GMT": "GOMINING", "BTC": "BTC"}
REINVEST_SWITCH = "input[name=rewards-settings-reinvestment-nft-power]"
REINVEST_RADIO = "input[name=reinvestment][value={}]"  # "token" = GOMINING, "nft" = TH
MINER_PICKER = "rewards-settings-reinvestment-nft-power"


def _repo_vars():
    """The repo's Actions Variables (GH_VARS = toJSON(vars) in the workflow), or {}."""
    try:
        data = json.loads(os.environ.get("GH_VARS") or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def parse_reward_plan(raw, key="LABEL"):
    """[(mode, days), ...] from "GMT" or "TH:5,GMT:5,BTC:3"; ValueError with a plain reason.

    One entry = keep that choice (its days don't matter). Two or three entries alternate in the
    order given; each mode at most once.
    """
    parts = [p.strip().upper() for p in raw.split(",") if p.strip()]
    if not 1 <= len(parts) <= 3:
        raise ValueError(f"REWARD_PLAN_{key} needs one to three choices, like GMT or TH:5,GMT:5.")
    plan = []
    for part in parts:
        m = re.fullmatch(r"(TH|GMT|BTC)(?::(\d{1,3}))?", part)
        if not m:
            raise ValueError(f"REWARD_PLAN_{key}: {part!r} isn't TH, GMT or BTC with a number of days (like GMT:5).")
        days = int(m.group(2)) if m.group(2) else (1 if len(parts) == 1 else 0)
        if not 1 <= days <= REWARD_MAX_DAYS:
            raise ValueError(f"REWARD_PLAN_{key}: {part!r} needs a number of days from 1 to {REWARD_MAX_DAYS}.")
        plan.append((m.group(1), days))
    if len({mode for mode, _ in plan}) != len(plan):
        raise ValueError(f"REWARD_PLAN_{key} lists the same choice twice.")
    return plan


def reward_rotation_config(label, variables=None):
    """This account's reward settings, None when none are set, or ValueError with a plain reason.

    Returns {"plan": [(mode, days)...] (may be empty: pool only), "start" (date),
    "miner" (digits or None), "pool" (str or None)}. A plain environment variable of the same
    name wins over the repo Variable (handy for local runs).
    """
    variables = _repo_vars() if variables is None else variables
    key = label.upper()

    def get(name):
        value = os.environ.get(f"{name}_{key}")
        if value is None:
            value = variables.get(f"{name}_{key}")
        return str(value).strip() if value is not None else ""

    plan_raw, pool = get("REWARD_PLAN"), get("REWARD_POOL")
    th_raw, gmt_raw = get("REWARD_TH_DAYS"), get("REWARD_GMT_DAYS")
    if plan_raw:
        plan = parse_reward_plan(plan_raw, key)
    elif th_raw or gmt_raw:  # the v15/v16 format
        days = []
        for name, raw in (("REWARD_TH_DAYS", th_raw), ("REWARD_GMT_DAYS", gmt_raw)):
            raw = raw or "0"
            if not re.fullmatch(r"\d{1,3}", raw) or int(raw) > REWARD_MAX_DAYS:
                raise ValueError(f"{name}_{key} must be a whole number of days from 0 to {REWARD_MAX_DAYS}, not {raw!r}.")
            days.append(int(raw))
        if days == [0, 0]:
            raise ValueError(f"REWARD_TH_DAYS_{key} and REWARD_GMT_DAYS_{key} can't both be 0 "
                             "(clear both to turn the rotation off).")
        plan = [(mode, d) for mode, d in zip(("TH", "GMT"), days) if d]
    else:
        plan = []
    if not plan and not pool:
        return None
    if len(pool) > 40 or (pool and not re.fullmatch(r"[A-Za-z0-9 ()._-]+", pool)):
        raise ValueError(f"REWARD_POOL_{key} should be a pool name as GoMining shows it, like Antpool.")
    start_raw = get("REWARD_START") or REWARD_DEFAULT_START
    try:
        start = datetime.strptime(start_raw, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"REWARD_START_{key} must be a date like 2026-11-05, not {start_raw!r}.") from None
    miner_raw = get("REWARD_TH_MINER").lstrip("#").strip()
    if miner_raw and not re.fullmatch(r"\d{1,12}", miner_raw):
        raise ValueError(f"REWARD_TH_MINER_{key} must be a miner number like 123456, not {miner_raw!r}.")
    return {"plan": plan, "start": start, "miner": miner_raw or None, "pool": pool or None}


def reward_mode_for(day, plan, start):
    """(mode, day number within that stretch, length of that stretch) for `day`.

    A one-entry plan is that mode every day, reported as (mode, 1, 1).
    """
    if len(plan) == 1:
        return plan[0][0], 1, 1
    position = (day - start).days % sum(d for _, d in plan)  # Python's % is never negative
    for mode, days in plan:
        if position < days:
            return mode, position + 1, days
        position -= days
    raise AssertionError("unreachable")


def reward_day(now=None):
    """The date whose payout tonight's runs are setting up (see the section comment)."""
    now = now or datetime.now(timezone.utc)
    return (now + timedelta(hours=1)).date()


def choose_miner_option(option_texts, wanted=None):
    """(index, note) of the miner to send TH to, from the picker's option texts, or (None, why).

    `wanted` is a miner number ("123456"). Without one, or if it isn't offered, the option
    with the most TH wins (the first one on a tie or when no TH figure can be read).
    """
    if not option_texts:
        return None, "GoMining offered no miners to send TH to"
    numbers = [re.search(r"#\s*(\d+)", t or "") for t in option_texts]
    if wanted:
        for i, m in enumerate(numbers):
            if m and m.group(1) == wanted:
                return i, "the miner you chose"

    def th_of(text):
        m = re.search(r"(\d+(?:[.,]\d+)?)\s*TH\b", text or "")
        return float(m.group(1).replace(",", ".")) if m else -1.0

    sizes = [th_of(t) for t in option_texts]
    best = max(range(len(option_texts)), key=lambda i: (sizes[i], -i))
    if wanted:
        return best, f"the biggest listed miner (miner #{wanted} isn't in GoMining's list)"
    return best, "the biggest listed miner"


POOL_PICKER = "rewards-settings-pool ng-select#pools"
REWARD_PASSES = 3     # open -> read -> correct -> re-check; GoMining sometimes needs a second go
REWARD_SETTLE_MS = 2500


def reward_state_matches(state, want, miner=None, pool=None):
    """True when the pop-up's state (from _read_reward_state) already gives `want` (+ miner, pool)."""
    if pool and (state.get("pool") or "").lower() != pool.lower():
        return False
    if want is None:
        return True
    if want == "BTC":
        return state.get("reinvest") is False
    if not state.get("reinvest"):
        return False
    if want == "GMT":
        return state.get("choice") == "GMT"
    return state.get("choice") == "TH" and (not miner or state.get("miner") == miner)


def _read_reward_state(page):
    """{"reinvest": bool, "choice": "TH"/"GMT"/None, "miner": digits or "", "pool": name or ""}.

    While Reinvestment is off GoMining doesn't render the TH/GOMINING choices at all.
    """
    page.locator(REINVEST_SWITCH).wait_for(state="attached", timeout=30000)
    page.wait_for_timeout(REWARD_SETTLE_MS)  # let the saved settings load into the controls
    state = {"reinvest": page.locator(REINVEST_SWITCH).is_checked(), "choice": None, "miner": "", "pool": ""}
    try:
        state["pool"] = page.locator(f"{POOL_PICKER} .ng-value").first.inner_text(timeout=5000).strip()
    except PlaywrightTimeoutError:
        pass
    if state["reinvest"]:
        page.locator(REINVEST_RADIO.format("token")).wait_for(state="attached", timeout=10000)
        if page.locator(REINVEST_RADIO.format("nft")).is_checked():
            state["choice"] = "TH"
            state["miner"] = _selected_miner_number(page.locator(MINER_PICKER))
        elif page.locator(REINVEST_RADIO.format("token")).is_checked():
            state["choice"] = "GMT"
    return state


def _selected_miner_number(picker):
    """The number of the miner shown as getting TH ("" if none can be read in a few seconds).

    GoMining fills it in a moment after the pop-up opens; a live run once timed out reading
    it straight away.
    """
    try:
        chosen = picker.locator(".ng-value").first
        chosen.wait_for(state="visible", timeout=8000)
        m = re.search(r"#\s*(\d+)", chosen.inner_text(timeout=3000))
        return m.group(1) if m else ""
    except PlaywrightTimeoutError:
        return ""


def _pick_from_dropdown(page, picker_selector, choose):
    """Open an ng-select and click the option `choose(option_texts)` returns (index, note).

    Returns the note, or raises LookupError with the note when nothing suitable is offered.
    """
    options = page.locator(f"{picker_selector} .ng-option")
    for _ in range(2):  # a click can land while the list is still settling; try twice
        page.locator(f"{picker_selector} .ng-select-container").first.click(timeout=10000)
        try:
            options.first.wait_for(state="visible", timeout=5000)
            break
        except PlaywrightTimeoutError:
            continue
    options.first.wait_for(state="visible", timeout=5000)
    index, note = choose(options.all_inner_texts())
    if index is None:
        page.keyboard.press("Escape")
        raise LookupError(note)
    options.nth(index).click()
    page.wait_for_timeout(REWARD_SETTLE_MS)
    return note


def choose_pool_option(option_texts, wanted):
    """(index, note) of the pool named `wanted` (case-insensitive, by its leading name), or (None, why)."""
    for i, text in enumerate(option_texts):
        name = (text or "").strip().split()[0] if (text or "").strip() else ""
        if name.lower() == wanted.lower():
            return i, wanted
    offered = ", ".join((t or "").strip().split()[0] for t in option_texts if (t or "").strip())
    return None, f"GoMining doesn't offer a pool called {wanted!r} (it offers: {offered or 'none'})"


def _correct_reward_state(page, state, want, config):
    """Make one round of changes towards `want`. Returns plain notes on what was changed."""
    notes = []
    click = lambda selector: (page.locator(selector).first.click(timeout=10000), page.wait_for_timeout(REWARD_SETTLE_MS))
    switch = f"label:has({REINVEST_SWITCH})"
    th_label = f"label:has({REINVEST_RADIO.format('nft')})"
    gmt_label = f"label:has({REINVEST_RADIO.format('token')})"

    if config["pool"] and state["pool"].lower() != config["pool"].lower():
        _pick_from_dropdown(page, POOL_PICKER, lambda texts: choose_pool_option(texts, config["pool"]))
        notes.append(f"pool -> {config['pool']}")
    if want is None:
        return notes
    if want == "BTC":
        if state["reinvest"]:
            click(switch)
            notes.append("Reinvestment off (BTC)")
        return notes
    if not state["reinvest"]:
        # Turning Reinvestment back on can leave GoMining half-set (seen live: "no miner, not
        # GOMINING" while the page shows GOMINING), so always follow it with an explicit choice.
        click(switch)
        page.locator(REINVEST_RADIO.format("token")).wait_for(state="attached", timeout=10000)
        click(th_label)
        notes.append("Reinvestment on")
        state = {"reinvest": True, "choice": "TH" if page.locator(REINVEST_RADIO.format("nft")).is_checked() else "GMT",
                 "miner": "", "pool": state["pool"]}
    if want == "GMT":
        if state["choice"] != "GMT" or "Reinvestment on" in notes:
            click(gmt_label)
            notes.append("GOMINING")
        return notes
    if state["choice"] != "TH":
        click(th_label)
    if not page.locator(REINVEST_RADIO.format("nft")).is_checked():
        return notes + ["TH didn't stick yet"]
    current_miner = _selected_miner_number(page.locator(MINER_PICKER))
    if not current_miner or (config["miner"] and current_miner != config["miner"]):
        note = _pick_from_dropdown(page, MINER_PICKER, lambda texts: choose_miner_option(texts, config["miner"]))
        notes.append(f"TH on {note}")
    else:
        notes.append("TH")
    return notes


def apply_reward_rotation(context, label):
    """Make the account's reward destination and pool match its plan for today. Never raises.

    Each pass opens the Settings pop-up fresh, reads what GoMining actually has saved, and makes
    one round of corrections; the next pass checks the result. GoMining's own save requests
    weren't a reliable signal (some choices save twice, some show before they save), so a fresh
    read is the only thing trusted.
    """
    try:
        config = reward_rotation_config(label)
    except ValueError as exc:
        report(label, f"reward settings skipped -- {exc}", level="warning")
        return
    if not config:
        return
    want, where = None, "pool only"
    if config["plan"]:
        want, n, length = reward_mode_for(reward_day(), config["plan"], config["start"])
        name = REWARD_MODE_NAMES[want]
        where = f"always {name}" if len(config["plan"]) == 1 else f"day {n} of {length} on {name}"
    page = None
    step = "opening the Settings pop-up"
    changes = []
    try:
        page = context.new_page()
        for attempt in range(1, REWARD_PASSES + 1):
            step = "opening the Settings pop-up"
            page.goto(REWARD_SETTINGS_URL, wait_until="domcontentloaded", timeout=30000)
            step = "reading the current settings"
            state = _read_reward_state(page)
            if reward_state_matches(state, want, config["miner"], config["pool"]):
                done = f"changed: {', '.join(changes)}" if changes else "already set"
                print(f"[{label}] reward settings: {where} -- {done}.")
                return
            if attempt == REWARD_PASSES:
                break
            step = "changing the settings"
            changes += _correct_reward_state(page, state, want, config)
        report(label, f"reward settings: {where} -- GoMining still doesn't show the wanted setting after "
                      f"{REWARD_PASSES - 1} tries (changed: {', '.join(changes) or 'nothing'}).", level="warning")
    except LookupError as exc:
        report(label, f"reward settings: {where} -- {exc}.", level="warning")
    except Exception as exc:
        report(label, f"reward settings failed while {step} ({type(exc).__name__}); the tap is unaffected.",
               level="warning")
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def report(label, message, level="error", loud=False):
    """Print for the GitHub Actions log, and mirror to Sentry if configured.

    In a quiet run (TAP_QUIET) errors are sent as warnings unless `loud`.
    """
    if TAP_QUIET and level == "error" and not loud:
        level = "warning"
    print(f"[{label}] {'FAILED' if level == 'error' else 'WARNING'}: {message}")
    if SENTRY_DSN:
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("account", label)
            sentry_sdk.capture_message(f"[{label}] {message}", level=level)


def run_for_account(playwright, label, env_var, cookies_json):
    cookies, device = parse_login(cookies_json)

    browser = playwright.chromium.launch(headless=True)
    context = browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        ),
        # GoMining's service worker would answer SEED_PAGE_URL itself, past context.route.
        service_workers="block",
    )
    context.route(SEED_PAGE_URL, lambda route: route.fulfill(
        status=200, content_type="text/html", body="<!doctype html><title>seed</title>"))
    context.add_cookies(cookies)
    if device is None:
        # Without the key GoMining refuses the first token refresh and revokes the session, so
        # this login only works while its access token (about an hour) is still valid.
        print(f"[{label}] WARNING: this login has no device key; it will die at the first token "
              "refresh. Re-capture it with the capture-cookies skill.")
    else:
        try:
            seed_device_key(context, label, device)
        except Exception as exc:  # noqa: BLE001
            # Loading the app now would refresh unsigned and revoke the session; stop here.
            report(label, f"could not load the device key into the browser ({type(exc).__name__}: {exc}); "
                          "skipped the tap so the session is not revoked.")
            context.close()
            browser.close()
            return False
    success = False
    # True as soon as the dashboard renders for a real logged-in session
    # (not the guest stub) — the earliest point the cookie rotation from
    # persist_refreshed_cookies is safe to save, independent of whether
    # the button click itself goes on to succeed.
    authenticated = False

    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            page = context.new_page()
            try:
                # "domcontentloaded" (HTML parsed), NOT "networkidle": the
                # dashboard is a live app that keeps websockets/polling open
                # for mining stats, so the network never stays idle for the
                # 500ms "networkidle" wants and page.goto times out even
                # though the page loaded fine. Readiness is confirmed by the
                # explicit element waits below instead. (Playwright's own
                # docs discourage "networkidle" for exactly this reason.)
                page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=30000)

                # The cookie-consent modal's full-screen overlay can sit on
                # top of the maintenance button and swallow the click. Dismiss
                # it if present (a fresh browser context each run means it
                # usually shows). Best-effort -- never fail the run over it.
                try:
                    consent = page.get_by_role(
                        "button", name="Accept necessary"
                    ).or_(page.get_by_role("button", name="Accept all"))
                    consent.first.click(timeout=5000)
                    print(f"[{label}] dismissed the cookie-consent banner.")
                except Exception:
                    pass

                # Wait for the maintenance button. "visible" (not just
                # "attached") is the real "dashboard has rendered" signal,
                # since we don't wait on networkidle.
                #
                # If it never comes, work out *why* before deciding to
                # retry: GoMining no longer redirects a logged-out visitor
                # to /login -- it renders a "guest" stub of this page
                # (`.nft-page-stub__guest-title`, "Grow your mining farm")
                # at the same URL. That stub ALSO flashes briefly on a
                # normal logged-in load before the session validates, which
                # is why we only check for it *after* the button wait times
                # out -- by then a real dashboard would have rendered.
                button = page.locator(BUTTON_SELECTOR).first
                try:
                    button.wait_for(state="visible", timeout=30000)
                except PlaywrightTimeoutError:
                    guest_stub = page.locator(".nft-page-stub__guest-title")
                    if guest_stub.is_visible() or "/login" in page.url:
                        # Dead session -- fails identically on every retry,
                        # so return now instead of burning the rest.
                        # report() mirrors this to Sentry, where an alert
                        # rule turns it into an email.
                        # Always loud, even in a quiet run: retrying can't fix it.
                        report(label, "session expired -- GoMining served its guest / "
                                      "signup page instead of the dashboard. Re-capture "
                                      "cookies (capture-cookies skill).", loud=True)
                        set_github_output("session_expired", "true")
                        return False
                    raise  # genuine load failure -- let the retry loop handle it

                # Confirmed authenticated (real dashboard, not the guest
                # stub) -- safe to persist cookies in `finally` even if
                # everything past this point still ends up failing.
                authenticated = True

                # Brief settle so the button's cooldown/disabled state has
                # loaded from the API before we read it below (avoids a race
                # where it briefly renders enabled on stale/empty state).
                page.wait_for_timeout(1500)

                if button.get_attribute("disabled") is not None:
                    print(f"[{label}] OK: maintenance button already on cooldown — nothing to do.")
                    success = True
                    return True

                button.click()
                page.wait_for_timeout(2000)

                if button.get_attribute("disabled") is not None:
                    print(f"[{label}] OK: clicked maintenance button successfully.")
                    success = True
                    return True

                report(label, "clicked the button but it never went into cooldown — unclear if it worked.")
                return False

            except Exception as exc:
                if attempt < MAX_ATTEMPTS:
                    print(f"[{label}] attempt {attempt}/{MAX_ATTEMPTS} hit a transient error ({exc}), retrying in {RETRY_DELAY_SECONDS}s...")
                    page.close()
                    time.sleep(RETRY_DELAY_SECONDS)
                    continue

                print(f"[{label}] FAILED: unexpected error after {MAX_ATTEMPTS} attempts — {exc}")
                print(f"[{label}] page url at time of failure: {page.url}")
                if SENTRY_DSN:
                    with sentry_sdk.new_scope() as scope:
                        scope.set_tag("account", label)
                        sentry_sdk.capture_exception(exc)
                os.makedirs(DEBUG_DIR, exist_ok=True)
                try:
                    page.screenshot(path=f"{DEBUG_DIR}/{label}-failure.png", full_page=True)
                    with open(f"{DEBUG_DIR}/{label}-failure.html", "w", encoding="utf-8") as f:
                        f.write(page.content())
                    print(f"[{label}] saved debug screenshot + HTML to {DEBUG_DIR}/")
                except Exception as debug_exc:
                    print(f"[{label}] could not save debug artifacts: {debug_exc}")
                return False

    finally:
        if authenticated:
            # After the tap, before the cookie save (so the saved cookies are the
            # latest rotation). Best-effort and self-contained: it can't affect
            # the tap's result or skip the save.
            if CALC_REPO and CALC_REPO_TOKEN and not mining_discounts:
                read_discount_on_fresh_page(context, label)
            if CALC_REPO and CALC_REPO_TOKEN and not lock_models:
                read_lock_model_on_fresh_page(context, label)
            if RUN_LOCK_EXTEND:
                extend_locks_for_account(context, label)
            else:
                apply_reward_rotation(context, label)
            device = current_device(context, label, device)
            if COOKIE_STORE == "cache":
                persist_cookies_to_cache(label, context, device)
            else:
                persist_refreshed_cookies(label, env_var, context, device)
        context.close()
        browser.close()


# Sentry's cron monitor answers one question: did a tap succeed today?
# It expects ONE check-in per UTC day, any time between the 00:00 UTC reset
# and 21:00 UTC (4pm US Eastern in winter), which leaves the daytime catch-up
# runs time to rescue a bad night and still leaves a few hours to act by hand.
# No OK by then means a likely missed day, and Sentry opens an issue (which
# emails). This is also what catches GitHub never starting the final run.
#
# One check-in per run, sent at the end (no IN_PROGRESS first, so a quiet
# failure can simply send nothing). Runs at 23:xx UTC, before the reset,
# never check in: their tap counts for the previous day. Nor does the
# weekly lock job (RUN_LOCK_EXTEND), which isn't part of the nightly window.
MONITOR_CONFIG = {
    "schedule": {"type": "crontab", "value": "0 0 * * *"},
    "timezone": "UTC",
    "checkin_margin": 1260,
    "max_runtime": 10,
    "failure_issue_threshold": 1,
    "recovery_threshold": 1,
}


def monitor_checkin(ok, started):
    """Send this run's cron check-in to Sentry, if this run should send one."""
    if not SENTRY_DSN or RUN_LOCK_EXTEND or datetime.now(timezone.utc).hour == 23:
        return
    if not ok and TAP_QUIET:
        return  # a later run will retry; if none succeeds, Sentry flags the missed day
    capture_checkin(
        monitor_slug=MONITOR_SLUG,
        status=MonitorStatus.OK if ok else MonitorStatus.ERROR,
        duration=time.monotonic() - started,
        monitor_config=MONITOR_CONFIG,
    )


def main():
    started = time.monotonic()

    if not ACCOUNTS:
        msg = "no accounts configured. Set GOMINING_ACCOUNT_LABELS (comma-separated, e.g. \"PRIMARY,SECONDARY\") in the workflow env."
        print(f"FAILED: {msg}")
        if SENTRY_DSN:
            sentry_sdk.capture_message(msg, level="error")
            monitor_checkin(False, started)
            sentry_sdk.flush()
        sys.exit(1)

    store_error = cookie_store_config_error()
    if store_error:
        print(f"FAILED: {store_error}")
        if SENTRY_DSN:
            sentry_sdk.capture_message(store_error, level="error")
            monitor_checkin(False, started)
            sentry_sdk.flush()
        sys.exit(1)

    results = {}

    with sync_playwright() as playwright:
        for account in ACCOUNTS:
            cookies_json = os.environ.get(account["env_var"])
            if not cookies_json:
                report(account["label"], f"no cookies found in {account['env_var']}.")
                results[account["label"]] = False
                continue

            cookies_json = load_cookies_for_run(account["label"], cookies_json)
            results[account["label"]] = run_for_account(
                playwright, account["label"], account["env_var"], cookies_json
            )

    print("\n--- Summary ---")
    for label, ok in results.items():
        source = f" (login from the {cookie_sources[label]})" if COOKIE_STORE == "cache" and label in cookie_sources else ""
        print(f"{label}: {'OK' if ok else 'FAILED'}{source}")

    publish_mining_discount(mining_discounts)  # optional + best-effort; never raises
    publish_lock_model(lock_models)            # optional + best-effort; never raises

    if RUN_LOCK_EXTEND:
        if lock_extend_failures:
            print(f"\n--- Lock re-extend: {len(lock_extend_failures)} failure(s) ---")
            for fail_label, pid, detail in lock_extend_failures:
                print(f"{fail_label}: {detail}" + (f" (lock {pid})" if pid else ""))
        else:
            print("\nLock re-extend: OK")

    overall_ok = all(results.values()) and not lock_extend_failures

    if SENTRY_DSN:
        monitor_checkin(overall_ok, started)
        sentry_sdk.flush()

    if not overall_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
