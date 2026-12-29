"""Shared stdlib-only harness home resolution, path containment, and artifact path validation."""
import os
from pathlib import Path
import tempfile
import time


def harness_home(home_dir=None, resolve=False):
    """Return the configured PI_BROWSER_HARNESS_HOME directory or default cache path."""
    if home_dir is not None:
        base = Path(home_dir)
    else:
        env_home = os.environ.get("PI_BROWSER_HARNESS_HOME")
        base = Path(env_home) if env_home else Path.home() / ".cache" / "pi-browser-harness"
    return base.expanduser().resolve() if resolve else base


def is_within(path, root):
    """Return True if path is located inside (or equal to) root."""
    try:
        Path(path).relative_to(Path(root))
        return True
    except ValueError:
        return False


def _format_extensions(extensions):
    if len(extensions) == 1:
        return extensions[0]
    return f"{', '.join(extensions[:-1])} or {extensions[-1]}"


def resolve_artifact_path(
    file_path=None,
    *,
    subdir,
    target=None,
    default_target="artifact",
    extensions=(".json",),
    home_dir=None,
    require_path=False,
    allow_home_root=False,
):
    """Validate and resolve an artifact path inside the harness directory or system temp directory."""
    exts = tuple(extensions)
    if not exts:
        raise ValueError("extensions must be non-empty")
    ext_label = _format_extensions(exts)

    home = harness_home(home_dir, resolve=True)
    artifact_dir = (home / subdir).resolve()

    if file_path is None:
        if require_path:
            raise ValueError(f"file_path is required and must be a {ext_label} path inside {subdir} or the temp directory")
        raw_target = default_target if target is None else target
        safe_target = "".join(ch for ch in str(raw_target)[:12] if ch.isalnum() or ch in "-_") or default_target
        return artifact_dir / f"{safe_target}-{int(time.time() * 1000)}{exts[0]}"

    if not isinstance(file_path, str) or not file_path or len(file_path) > 4096 or any(ch in file_path for ch in "\r\n\0"):
        raise ValueError("file_path must be a non-empty string (<= 4096 chars, no CR/LF/NUL)")

    lower = file_path.lower()
    if not any(lower.endswith(ext.lower()) for ext in exts):
        raise ValueError(f"file_path must end with {ext_label}")

    candidate = Path(file_path).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
        allowed_root = home if allow_home_root else artifact_dir
        if not (is_within(resolved, allowed_root) or is_within(resolved, temp_root)):
            raise ValueError(
                f"file_path must stay within {allowed_root} or the system temp directory; pass a relative filename to save under {artifact_dir}"
            )
    else:
        resolved = (artifact_dir / candidate).resolve()
        if not is_within(resolved, artifact_dir):
            raise ValueError(f"relative file_path cannot escape {artifact_dir}")

    return resolved
