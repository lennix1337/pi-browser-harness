"""Origin-scoped cookie, web storage, and Playwright-compatible storage-state helpers for owned tabs."""
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlparse

REDACTED = "[redacted]"
MAX_COOKIES = 200
MAX_COOKIE_NAME_LEN = 512
MAX_COOKIE_VALUE_LEN = 4096
MAX_COOKIE_SET_VALUE_LEN = 16384
MAX_STORAGE_ITEMS = 200
MAX_STORAGE_KEY_LEN = 1024
MAX_STORAGE_VALUE_LEN = 4096
MAX_STORAGE_SET_VALUE_LEN = 65536
MAX_STORAGE_TOTAL_CHARS = 65536
MAX_STATE_FILE_BYTES = 5 * 1024 * 1024
_SAME_SITE_MAP = {"strict": "Strict", "lax": "Lax", "none": "None"}


def _is_valid_text(value, maximum=2048):
    return isinstance(value, str) and 0 < len(value) <= maximum and not any(c in value for c in "\r\n\0")


def _harness_home(home_dir=None):
    if home_dir is not None:
        return Path(home_dir).expanduser().resolve()
    env_home = os.environ.get("PI_BROWSER_HARNESS_HOME")
    base = Path(env_home) if env_home else Path.home() / ".cache" / "pi-browser-harness"
    return base.expanduser().resolve()


def _is_within(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_active_origin(url):
    """Validate that the active document URL is http(s) with a hostname and return (url, origin, parsed)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Storage helpers require an active http(s) document URL (current URL is empty)")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            f"Storage helpers require an active http(s) document URL (current URL: {url!r}); navigate to an http(s) page first"
        )
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return url, origin, parsed


def _domain_matches_host(domain, active_host):
    if not isinstance(domain, str) or not domain.strip():
        return False
    cand = domain.strip().lstrip(".").lower()
    host = active_host.lower()
    if not cand:
        return False
    if host == cand:
        return True
    if "." not in cand:
        return False
    return host.endswith("." + cand)


def _validate_cookie_name(name, helper_name):
    if not _is_valid_text(name, MAX_COOKIE_NAME_LEN) or any(ch in name for ch in ";="):
        raise ValueError(f"{helper_name}(name=...) must be a non-empty string (<= {MAX_COOKIE_NAME_LEN} chars, no control chars, ';', or '=')")
    return name


def _validate_cookie_domain(domain, active_host, helper_name):
    if domain is None:
        return None
    if not _is_valid_text(domain, 512):
        raise ValueError(f"{helper_name}(domain=...) must be a non-empty string")
    if not _domain_matches_host(domain, active_host):
        raise ValueError(f"{helper_name}(domain={domain!r}) is outside the active origin host {active_host!r}")
    return domain


def _validate_cookie_path(path, helper_name):
    if path is None:
        return None
    if not _is_valid_text(path, 2048) or not path.startswith("/"):
        raise ValueError(f"{helper_name}(path=...) must be a string starting with '/'")
    return path


def _validate_same_site(same_site, helper_name):
    if same_site is None:
        return None
    if not isinstance(same_site, str) or same_site.lower() not in _SAME_SITE_MAP:
        raise ValueError(f"{helper_name}(same_site=...) must be one of 'Strict', 'Lax', or 'None'")
    return _SAME_SITE_MAP[same_site.lower()]


def _validate_expires(expires, helper_name):
    if expires is None:
        return None
    if isinstance(expires, bool) or not isinstance(expires, (int, float)) or not math.isfinite(float(expires)):
        raise ValueError(f"{helper_name}(expires=...) must be a finite Unix timestamp (or -1 for session cookie)")
    return float(expires)


def _normalize_cookie(cookie, redact=True, value_limit=MAX_COOKIE_VALUE_LEN):
    raw_value = cookie.get("value", "")
    if not isinstance(raw_value, str):
        raw_value = str(raw_value)
    value_truncated = False
    if redact:
        value = REDACTED
    elif value_limit is not None and len(raw_value) > value_limit:
        value = raw_value[:value_limit]
        value_truncated = True
    else:
        value = raw_value
    raw_expires = cookie.get("expires", -1)
    if cookie.get("session") or raw_expires is None or (isinstance(raw_expires, (int, float)) and raw_expires <= 0):
        expires = -1
    else:
        expires = raw_expires
    entry = {
        "name": cookie.get("name", ""),
        "value": value,
        "domain": cookie.get("domain", ""),
        "path": cookie.get("path", "/"),
        "expires": expires,
        "httpOnly": bool(cookie.get("httpOnly", False)),
        "secure": bool(cookie.get("secure", False)),
    }
    same_site = cookie.get("sameSite")
    if isinstance(same_site, str) and same_site.lower() in _SAME_SITE_MAP:
        entry["sameSite"] = _SAME_SITE_MAP[same_site.lower()]
    else:
        entry["sameSite"] = "Lax"
    if value_truncated:
        entry["valueTruncated"] = True
        entry["totalLength"] = len(raw_value)
    return entry


def list_cookies(tab, name=None, redact=None, include_meta=False):
    """List active-origin cookies (values redacted by default) or get a single named cookie."""
    current_url, _, _ = validate_active_origin(tab._page_url())
    if name is not None:
        _validate_cookie_name(name, "cookies")
    if redact is not None and not isinstance(redact, bool):
        raise ValueError("cookies(redact=...) must be a boolean")
    if not isinstance(include_meta, bool):
        raise ValueError("cookies(include_meta=...) must be a boolean")
    should_redact = (name is None) if redact is None else redact
    result = tab._read("Network.getCookies", urls=[current_url])
    raw_cookies = result.get("cookies") if isinstance(result, dict) else []
    if not isinstance(raw_cookies, list):
        raw_cookies = []
    if name is not None:
        for item in raw_cookies:
            if isinstance(item, dict) and item.get("name") == name:
                normalized = _normalize_cookie(item, redact=should_redact, value_limit=MAX_COOKIE_SET_VALUE_LEN)
                clipped = 1 if normalized.get("valueTruncated") else 0
                truncated = clipped > 0
                if truncated:
                    print(
                        f"[cookies] warning: output truncated (returned=1, total=1, clipped=1; "
                        f"value clipped to {MAX_COOKIE_SET_VALUE_LEN}/{normalized['totalLength']} chars)"
                    )
                if include_meta:
                    return {
                        "items": normalized,
                        "truncated": truncated,
                        "totalCount": 1,
                        "clippedCount": clipped,
                    }
                return normalized
        if include_meta:
            return {"items": None, "truncated": False, "totalCount": 0, "clippedCount": 0}
        return None
    valid_cookies = [item for item in raw_cookies if isinstance(item, dict)]
    total_count = len(valid_cookies)
    items = [
        _normalize_cookie(item, redact=should_redact, value_limit=MAX_COOKIE_VALUE_LEN)
        for item in valid_cookies[:MAX_COOKIES]
    ]
    clipped_count = sum(1 for item in items if item.get("valueTruncated"))
    truncated = len(items) < total_count or clipped_count > 0
    if truncated:
        print(f"[cookies] warning: output truncated (returned={len(items)}, total={total_count}, clipped={clipped_count})")
    if include_meta:
        return {
            "items": items,
            "truncated": truncated,
            "totalCount": total_count,
            "clippedCount": clipped_count,
        }
    return items


def set_cookie(tab, name, value, path=None, domain=None, secure=None, http_only=None, same_site=None, expires=None):
    """Set a cookie scoped to the active origin."""
    current_url, _, parsed = validate_active_origin(tab._page_url())
    _validate_cookie_name(name, "cookie_set")
    if not isinstance(value, str) or len(value) > MAX_COOKIE_SET_VALUE_LEN or any(c in value for c in "\r\n\0"):
        raise ValueError(f"cookie_set(value=...) must be a string (<= {MAX_COOKIE_SET_VALUE_LEN} chars, no CR/LF/NUL)")
    checked_path = _validate_cookie_path(path, "cookie_set")
    checked_domain = _validate_cookie_domain(domain, parsed.hostname, "cookie_set")
    checked_same_site = _validate_same_site(same_site, "cookie_set")
    checked_expires = _validate_expires(expires, "cookie_set")
    if secure is not None and not isinstance(secure, bool):
        raise ValueError("cookie_set(secure=...) must be a boolean")
    if http_only is not None and not isinstance(http_only, bool):
        raise ValueError("cookie_set(http_only=...) must be a boolean")

    params = {"name": name, "value": value, "url": current_url}
    if checked_domain is not None:
        params["domain"] = checked_domain
    if checked_path is not None:
        params["path"] = checked_path
    if secure is not None:
        params["secure"] = secure
    if http_only is not None:
        params["httpOnly"] = http_only
    if checked_same_site is not None:
        params["sameSite"] = checked_same_site
    if checked_expires is not None and checked_expires > 0:
        params["expires"] = checked_expires

    tab.effect = True
    result = tab.cdp("Network.setCookie", **params)
    if isinstance(result, dict) and result.get("success") is False:
        raise RuntimeError(f"Network.setCookie rejected cookie {name!r}")
    return {
        "name": name,
        "domain": checked_domain or parsed.hostname,
        "path": checked_path or "/",
        "httpOnly": bool(http_only),
        "secure": bool(secure) if secure is not None else (parsed.scheme == "https"),
        "sameSite": checked_same_site or "Lax",
        "expires": checked_expires if (checked_expires is not None and checked_expires > 0) else -1,
    }


def delete_cookie(tab, name, path=None, domain=None):
    """Delete a cookie scoped to the active origin."""
    current_url, _, parsed = validate_active_origin(tab._page_url())
    _validate_cookie_name(name, "cookie_delete")
    checked_path = _validate_cookie_path(path, "cookie_delete")
    checked_domain = _validate_cookie_domain(domain, parsed.hostname, "cookie_delete")

    params = {"name": name, "url": current_url}
    if checked_domain is not None:
        params["domain"] = checked_domain
    if checked_path is not None:
        params["path"] = checked_path

    tab.effect = True
    tab.cdp("Network.deleteCookies", **params)
    return {"deleted": name, "url": current_url}


def _clear_cookies_for_origin(tab, current_url, origin):
    result = tab._read("Network.getCookies", urls=[current_url])
    raw_cookies = result.get("cookies") if isinstance(result, dict) else []
    if not isinstance(raw_cookies, list):
        raw_cookies = []
    delete_params = []
    for item in raw_cookies:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        params = {"name": item["name"], "url": current_url}
        if item.get("domain"):
            params["domain"] = item["domain"]
        if item.get("path"):
            params["path"] = item["path"]
        delete_params.append(params)
    tab.effect = True
    if len(delete_params) == 1:
        tab.cdp("Network.deleteCookies", **delete_params[0])
    elif len(delete_params) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(delete_params))) as pool:
            futures = [pool.submit(tab.cdp, "Network.deleteCookies", **params) for params in delete_params]
            for future in futures:
                future.result()
    return {"cleared": len(delete_params), "origin": origin}


def clear_cookies(tab):
    """Clear all cookies for the active origin."""
    current_url, origin, _ = validate_active_origin(tab._page_url())
    return _clear_cookies_for_origin(tab, current_url, origin)


def _eval_storage(tab, expression, mutating=False):
    if mutating:
        tab.effect = True
        result = tab.cdp("Runtime.evaluate", expression=expression, returnByValue=True)
    else:
        result = tab._read("Runtime.evaluate", expression=expression, returnByValue=True)
    if isinstance(result, dict) and result.get("exceptionDetails"):
        details = result["exceptionDetails"]
        msg = (details.get("exception") or {}).get("description") or details.get("text", "exception")
        raise RuntimeError(f"Web storage evaluation failed: {msg}")
    return (result.get("result") or {}).get("value") if isinstance(result, dict) else None


def _validate_storage_key(key, helper_name):
    if not isinstance(key, str) or len(key) > MAX_STORAGE_KEY_LEN or "\0" in key:
        raise ValueError(f"{helper_name}(key=...) must be a string (<= {MAX_STORAGE_KEY_LEN} chars, no NUL)")
    return key


def _read_raw_storage_entries_with_meta(
    tab,
    storage_name,
    max_items=MAX_STORAGE_ITEMS,
    value_limit=MAX_STORAGE_VALUE_LEN,
    total_limit=MAX_STORAGE_TOTAL_CHARS,
):
    js = (
        f"(() => {{"
        f"const s = window[{json.dumps(storage_name)}];"
        f"const keys = [];"
        f"for (let i = 0; i < s.length; i++) keys.push(s.key(i));"
        f"keys.sort();"
        f"const out = [];"
        f"let used = 0;"
        f"let totalCount = 0;"
        f"let clippedCount = 0;"
        f"let stopped = false;"
        f"for (const k of keys) {{"
        f"  const v = s.getItem(k);"
        f"  if (v === null) continue;"
        f"  totalCount++;"
        f"  if (stopped) continue;"
        f"  if (out.length >= {int(max_items)}) {{ stopped = true; continue; }}"
        f"  const wasClipped = {int(value_limit)} > 0 && v.length > {int(value_limit)};"
        f"  const clipped = wasClipped ? v.slice(0, {int(value_limit)}) : v;"
        f"  if ({int(total_limit)} > 0 && used + k.length + clipped.length > {int(total_limit)}) {{ stopped = true; continue; }}"
        f"  used += k.length + clipped.length;"
        f"  if (wasClipped) clippedCount++;"
        f"  out.push([k, clipped]);"
        f"}}"
        f"return {{ entries: out, totalCount, clippedCount }};"
        f"}})()"
    )
    raw = _eval_storage(tab, js, mutating=False)
    if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
        entries = [
            (k, v)
            for pair in raw["entries"]
            if isinstance(pair, list) and len(pair) == 2
            for k, v in [(pair[0], pair[1])]
            if isinstance(k, str) and isinstance(v, str)
        ]
        total_count = int(raw.get("totalCount", len(entries)))
        clipped_count = int(raw.get("clippedCount", 0))
        return entries, total_count, clipped_count
    if not isinstance(raw, list):
        return [], 0, 0
    entries = []
    used = 0
    total_count = 0
    clipped_count = 0
    stopped = False
    for pair in raw:
        if not (isinstance(pair, list) and len(pair) == 2):
            continue
        k, v = pair[0], pair[1]
        if not (isinstance(k, str) and isinstance(v, str)):
            continue
        total_count += 1
        if stopped:
            continue
        if len(entries) >= int(max_items):
            stopped = True
            continue
        was_clipped = int(value_limit) > 0 and len(v) > int(value_limit)
        clipped = v[: int(value_limit)] if was_clipped else v
        if int(total_limit) > 0 and used + len(k) + len(clipped) > int(total_limit):
            stopped = True
            continue
        used += len(k) + len(clipped)
        if was_clipped:
            clipped_count += 1
        entries.append((k, clipped))
    return entries, total_count, clipped_count


def _read_raw_storage_entries(tab, storage_name, max_items=MAX_STORAGE_ITEMS, value_limit=MAX_STORAGE_VALUE_LEN, total_limit=MAX_STORAGE_TOTAL_CHARS):
    entries, _, _ = _read_raw_storage_entries_with_meta(
        tab,
        storage_name,
        max_items=max_items,
        value_limit=value_limit,
        total_limit=total_limit,
    )
    return entries


def read_storage(tab, storage_name, key=None, redact=None, include_meta=False):
    """Read web storage (localStorage or sessionStorage) for the active origin."""
    helper_name = "local_storage" if storage_name == "localStorage" else "session_storage"
    validate_active_origin(tab._page_url())
    if redact is not None and not isinstance(redact, bool):
        raise ValueError(f"{helper_name}(redact=...) must be a boolean")
    if not isinstance(include_meta, bool):
        raise ValueError(f"{helper_name}(include_meta=...) must be a boolean")
    if key is not None:
        _validate_storage_key(key, helper_name)
        should_redact = False if redact is None else redact
        js = f"window[{json.dumps(storage_name)}].getItem({json.dumps(key)})"
        val = _eval_storage(tab, js, mutating=False)
        if val is None:
            if include_meta:
                return {"items": None, "truncated": False, "totalCount": 0, "clippedCount": 0}
            return None
        if should_redact:
            if include_meta:
                return {"items": REDACTED, "truncated": False, "totalCount": 1, "clippedCount": 0}
            return REDACTED
        text = str(val)
        was_clipped = len(text) > MAX_STORAGE_TOTAL_CHARS
        out_val = text[:MAX_STORAGE_TOTAL_CHARS]
        clipped_count = 1 if was_clipped else 0
        if was_clipped:
            print(
                f"[{helper_name}] warning: output truncated (returned=1, total=1, clipped=1; "
                f"value clipped to {MAX_STORAGE_TOTAL_CHARS}/{len(text)} chars)"
            )
        if include_meta:
            return {
                "items": out_val,
                "truncated": was_clipped,
                "totalCount": 1,
                "clippedCount": clipped_count,
            }
        return out_val
    should_redact = True if redact is None else redact
    entries, total_count, raw_clipped_count = _read_raw_storage_entries_with_meta(tab, storage_name)
    clipped_count = 0 if should_redact else raw_clipped_count
    truncated = len(entries) < total_count or clipped_count > 0
    if truncated:
        print(
            f"[{helper_name}] warning: output truncated "
            f"(returned={len(entries)}, total={total_count}, clipped={clipped_count})"
        )
    items = {k: REDACTED for k, _ in entries} if should_redact else {k: v for k, v in entries}
    if include_meta:
        return {
            "items": items,
            "truncated": truncated,
            "totalCount": total_count,
            "clippedCount": clipped_count,
        }
    return items


def set_storage_item(tab, storage_name, key, value):
    """Set a key/value entry in localStorage or sessionStorage for the active origin."""
    helper_name = "local_storage_set" if storage_name == "localStorage" else "session_storage_set"
    validate_active_origin(tab._page_url())
    _validate_storage_key(key, helper_name)
    if not isinstance(value, str) or len(value) > MAX_STORAGE_SET_VALUE_LEN:
        raise ValueError(f"{helper_name}(value=...) must be a string (<= {MAX_STORAGE_SET_VALUE_LEN} chars)")
    js = f"(() => {{ window[{json.dumps(storage_name)}].setItem({json.dumps(key)}, {json.dumps(value)}); return true; }})()"
    _eval_storage(tab, js, mutating=True)
    return {"storage": storage_name, "key": key, "length": len(value)}


def delete_storage_item(tab, storage_name, key):
    """Delete a key from localStorage or sessionStorage for the active origin without throwing if missing."""
    helper_name = "local_storage_delete" if storage_name == "localStorage" else "session_storage_delete"
    validate_active_origin(tab._page_url())
    _validate_storage_key(key, helper_name)
    js = (
        f"(() => {{"
        f"const s = window[{json.dumps(storage_name)}];"
        f"const existed = s.getItem({json.dumps(key)}) !== null;"
        f"s.removeItem({json.dumps(key)});"
        f"return existed;"
        f"}})()"
    )
    existed = bool(_eval_storage(tab, js, mutating=True))
    return {"storage": storage_name, "deleted": key, "existed": existed}


def _restore_storage_items(tab, storage_name, pairs, clear=False):
    if not clear and not pairs:
        return 0
    clear_stmt = "s.clear();" if clear else ""
    if pairs:
        js = (
            f"(() => {{"
            f"const s = window[{json.dumps(storage_name)}];"
            f"{clear_stmt}"
            f"const entries = {json.dumps(pairs)};"
            f"for (const [k, v] of entries) s.setItem(k, v);"
            f"return entries.length;"
            f"}})()"
        )
    else:
        js = (
            f"(() => {{"
            f"const s = window[{json.dumps(storage_name)}];"
            f"s.clear();"
            f"return 0;"
            f"}})()"
        )
    _eval_storage(tab, js, mutating=True)
    return len(pairs)


def clear_storage(tab, storage_name):
    """Clear all entries in localStorage or sessionStorage for the active origin."""
    _, origin, _ = validate_active_origin(tab._page_url())
    js = (
        f"(() => {{"
        f"const s = window[{json.dumps(storage_name)}];"
        f"const count = s.length;"
        f"s.clear();"
        f"return count;"
        f"}})()"
    )
    count = _eval_storage(tab, js, mutating=True)
    return {"storage": storage_name, "cleared": int(count or 0), "origin": origin}


def resolve_storage_state_path(file_path=None, target="state", home_dir=None, require_path=False):
    """Validate and resolve a storage-state JSON path inside PI_BROWSER_HARNESS_HOME/storage-state/ or temp dir."""
    home = _harness_home(home_dir)
    state_dir = (home / "storage-state").resolve()

    if file_path is None:
        if require_path:
            raise ValueError("file_path is required and must be a .json path inside storage-state or the temp directory")
        safe_target = "".join(ch for ch in str(target)[:12] if ch.isalnum() or ch in "-_") or "state"
        return state_dir / f"{safe_target}-{int(time.time() * 1000)}.json"

    if not _is_valid_text(file_path, 4096):
        raise ValueError("file_path must be a non-empty string (<= 4096 chars, no CR/LF/NUL)")

    if not file_path.lower().endswith(".json"):
        raise ValueError("file_path must end with .json")

    candidate = Path(file_path).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
        if not (_is_within(resolved, state_dir) or _is_within(resolved, temp_root)):
            raise ValueError(
                f"file_path must stay within {state_dir} or the system temp directory; pass a relative filename to save under {state_dir}"
            )
    else:
        resolved = (state_dir / candidate).resolve()
        if not _is_within(resolved, state_dir):
            raise ValueError(f"relative file_path cannot escape {state_dir}")

    return resolved


def _guard_storage_state(tab, refused_cls):
    if getattr(tab, "away", False):
        raise refused_cls(
            "refused: storage_state_save/load is disabled on remote host tabs to avoid writing personal browser credentials to local disk"
        )
    if not getattr(tab, "captures_downloads", True) and getattr(tab, "browser_context_id", None) is None:
        raise refused_cls(
            "refused: storage_state_save/load requires the harness browser or an explicit isolatedContext on external personal browsers"
        )


def _write_private_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if len(encoded) > MAX_STATE_FILE_BYTES:
        raise ValueError(f"storage state snapshot exceeds maximum size ({MAX_STATE_FILE_BYTES} bytes)")
    if os.name == "posix":
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.chmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = None
                handle.write(encoded)
        finally:
            if fd is not None:
                os.close(fd)
    else:
        path.write_bytes(encoded)


def save_storage_state(tab, file_path=None, refused_cls=PermissionError, home_dir=None):
    """Save active-origin cookies and localStorage as Playwright-compatible JSON with 0600 permissions."""
    _guard_storage_state(tab, refused_cls)
    current_url, origin, _ = validate_active_origin(tab._page_url())
    resolved = resolve_storage_state_path(file_path, target=tab.target, home_dir=home_dir, require_path=False)

    cookie_res = tab._read("Network.getCookies", urls=[current_url])
    raw_cookies = cookie_res.get("cookies") if isinstance(cookie_res, dict) else []
    if not isinstance(raw_cookies, list):
        raw_cookies = []
    valid_cookies = [item for item in raw_cookies if isinstance(item, dict) and item.get("name")]
    cookies_total = len(valid_cookies)
    cookies_out = [
        _normalize_cookie(item, redact=False, value_limit=None)
        for item in valid_cookies[:MAX_COOKIES]
    ]
    cookies_dropped = max(0, cookies_total - len(cookies_out))

    ls_entries, ls_total, _ = _read_raw_storage_entries_with_meta(
        tab,
        "localStorage",
        max_items=MAX_STORAGE_ITEMS,
        value_limit=0,
        total_limit=MAX_STATE_FILE_BYTES,
    )
    local_storage_out = [{"name": k, "value": v} for k, v in ls_entries]
    ls_dropped = max(0, ls_total - len(local_storage_out))
    truncated = cookies_dropped > 0 or ls_dropped > 0

    payload = {
        "cookies": cookies_out,
        "origins": [{"origin": origin, "localStorage": local_storage_out}] if local_storage_out else [],
    }
    _write_private_json(resolved, payload)
    print(f"[storage_state] {resolved}")
    if truncated:
        parts = []
        if cookies_dropped > 0:
            parts.append(f"cookies {len(cookies_out)}/{cookies_total} ({cookies_dropped} dropped)")
        if ls_dropped > 0:
            parts.append(f"localStorage {len(local_storage_out)}/{ls_total} ({ls_dropped} dropped)")
        print(f"[storage_state] warning: snapshot truncated ({', '.join(parts)})")
    return {
        "path": str(resolved),
        "origin": origin,
        "cookies": len(cookies_out),
        "cookiesTotal": cookies_total,
        "cookiesDropped": cookies_dropped,
        "localStorage": len(local_storage_out),
        "localStorageTotal": ls_total,
        "localStorageDropped": ls_dropped,
        "truncated": truncated,
    }


def load_storage_state(tab, file_path, clear=True, allow_mismatch=False, refused_cls=PermissionError, home_dir=None):
    """Restore active-origin cookies and localStorage from a Playwright-compatible JSON snapshot."""
    _guard_storage_state(tab, refused_cls)
    if not isinstance(clear, bool):
        raise ValueError("storage_state_load(clear=...) must be a boolean")
    if not isinstance(allow_mismatch, bool):
        raise ValueError("storage_state_load(allow_mismatch=...) must be a boolean")
    current_url, origin, parsed = validate_active_origin(tab._page_url())
    resolved = resolve_storage_state_path(file_path, target=tab.target, home_dir=home_dir, require_path=True)

    if not resolved.is_file():
        raise FileNotFoundError(f"storage state file not found: {resolved}")
    size = resolved.stat().st_size
    if size > MAX_STATE_FILE_BYTES:
        raise ValueError(f"storage state file exceeds maximum size ({MAX_STATE_FILE_BYTES} bytes)")

    data = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("storage state file must contain a JSON object")
    raw_cookies = data.get("cookies", [])
    raw_origins = data.get("origins", [])
    if not isinstance(raw_cookies, list) or not isinstance(raw_origins, list):
        raise ValueError("storage state JSON must contain 'cookies' and 'origins' lists")

    snapshot_origins = []
    seen_origins = set()
    seen_hosts = set()

    def _record_origin(value):
        if value not in seen_origins:
            seen_origins.add(value)
            snapshot_origins.append(value)
            parsed_orig = urlparse(value)
            if parsed_orig.hostname:
                seen_hosts.add(parsed_orig.hostname.lower())

    ls_pairs = []
    origins_skipped = 0
    ls_dropped = 0
    for entry in raw_origins:
        if not isinstance(entry, dict):
            origins_skipped += 1
            continue
        entry_origin = entry.get("origin")
        if isinstance(entry_origin, str) and entry_origin.strip():
            _record_origin(entry_origin.strip())
        if entry_origin != origin:
            origins_skipped += 1
            continue
        items = entry.get("localStorage")
        if not isinstance(items, list):
            continue
        for pair in items:
            if isinstance(pair, dict) and isinstance(pair.get("name"), str) and isinstance(pair.get("value"), str):
                if len(ls_pairs) >= MAX_STORAGE_ITEMS:
                    ls_dropped += 1
                    continue
                key = _validate_storage_key(pair["name"], "local_storage_set")
                value = pair["value"]
                if len(value) > MAX_STORAGE_SET_VALUE_LEN:
                    raise ValueError(f"local_storage_set(value=...) must be a string (<= {MAX_STORAGE_SET_VALUE_LEN} chars)")
                ls_pairs.append([key, value])

    cookie_params = []
    cookies_skipped = 0
    cookies_domain_mismatched = 0
    cookies_dropped = 0
    for item in raw_cookies:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("value"), str):
            cookies_skipped += 1
            continue
        dom = item.get("domain")
        if isinstance(dom, str) and dom.strip():
            cand_host = dom.strip().lstrip(".").lower()
            if cand_host and cand_host not in seen_hosts:
                seen_hosts.add(cand_host)
                clean_dom = dom.strip()
                if clean_dom not in seen_origins:
                    seen_origins.add(clean_dom)
                    snapshot_origins.append(clean_dom)
        if dom is not None and not _domain_matches_host(dom, parsed.hostname):
            cookies_skipped += 1
            cookies_domain_mismatched += 1
            continue
        if len(cookie_params) >= MAX_COOKIES:
            cookies_dropped += 1
            continue
        params = {"name": item["name"], "value": item["value"], "url": current_url}
        if isinstance(dom, str) and dom:
            params["domain"] = dom
        path_val = item.get("path")
        if isinstance(path_val, str) and path_val.startswith("/"):
            params["path"] = path_val
        if isinstance(item.get("secure"), bool):
            params["secure"] = item["secure"]
        if isinstance(item.get("httpOnly"), bool):
            params["httpOnly"] = item["httpOnly"]
        same_site = item.get("sameSite")
        if isinstance(same_site, str) and same_site.lower() in _SAME_SITE_MAP:
            params["sameSite"] = _SAME_SITE_MAP[same_site.lower()]
        expires = item.get("expires")
        if not isinstance(expires, bool) and isinstance(expires, (int, float)) and math.isfinite(float(expires)) and float(expires) > 0:
            params["expires"] = float(expires)
        cookie_params.append(params)

    has_other_origin_entries = origins_skipped > 0 or cookies_domain_mismatched > 0
    if has_other_origin_entries and not cookie_params and not ls_pairs and not allow_mismatch:
        origins_desc = ", ".join(snapshot_origins) if snapshot_origins else "(unknown)"
        raise ValueError(
            f"storage_state_load origin mismatch: active origin is {origin!r}, "
            f"but snapshot only has entries for [{origins_desc}] (0 matching cookies or localStorage items); "
            f"navigate to a matching origin or pass allow_mismatch=True"
        )

    tab.effect = True
    if clear:
        _clear_cookies_for_origin(tab, current_url, origin)

    cookies_restored = 0
    if cookie_params:
        try:
            tab.cdp("Network.setCookies", cookies=cookie_params)
            cookies_restored = len(cookie_params)
        except RuntimeError:
            if getattr(tab, "ended", False):
                raise
            for params in cookie_params:
                try:
                    res = tab.cdp("Network.setCookie", **params)
                except RuntimeError:
                    if getattr(tab, "ended", False):
                        raise
                    cookies_skipped += 1
                    continue
                if isinstance(res, dict) and res.get("success") is False:
                    cookies_skipped += 1
                else:
                    cookies_restored += 1

    ls_restored = _restore_storage_items(tab, "localStorage", ls_pairs, clear=clear)
    truncated = cookies_dropped > 0 or ls_dropped > 0
    if truncated:
        parts = []
        if cookies_dropped > 0:
            parts.append(f"cookies dropped={cookies_dropped}")
        if ls_dropped > 0:
            parts.append(f"localStorage dropped={ls_dropped}")
        print(f"[storage_state] warning: load truncated ({', '.join(parts)})")

    return {
        "path": str(resolved),
        "origin": origin,
        "cookiesRestored": cookies_restored,
        "cookiesSkipped": cookies_skipped,
        "cookiesDropped": cookies_dropped,
        "localStorageRestored": ls_restored,
        "localStorageDropped": ls_dropped,
        "originsSkipped": origins_skipped,
        "snapshotOrigins": snapshot_origins,
        "truncated": truncated,
        "cleared": clear,
    }
