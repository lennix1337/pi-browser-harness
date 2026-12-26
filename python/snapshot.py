"""Tree-aware accessibility snapshot search, subtree scoping, depth caps, and viewport-relative bounding boxes.

Lives beside vendored python/ax.py without modifying it, reusing its formatting and control conventions so [id]
handles stay compatible with click(id), type(id, text), and upload(id, path).
"""
from __future__ import annotations

import contextlib
import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any

import ax

MAX_QUERY_LEN = 512
MAX_TARGET_LEN = 512
MAX_CONTEXT = 20
MAX_DEPTH = 64
MAX_BOX_LOOKUPS = 100
MAX_OUTPUT_BUDGET = 1_000_000

LANDMARK_ROLES = frozenset({
    "dialog",
    "alertdialog",
    "navigation",
    "main",
    "form",
    "region",
    "section",
    "article",
    "complementary",
    "banner",
    "contentinfo",
    "search",
    "table",
    "grid",
    "tablist",
    "tabpanel",
    "menu",
    "toolbar",
    "list",
    "tree",
})


@dataclass
class _Entry:
    line: str
    node_id: int | None = None
    role: str | None = None
    name: str = ""
    path: tuple[str, ...] = ()


def validate_snapshot_options(
    max: int = 3000,
    query: str | None = None,
    regex: bool = False,
    context: int | None = None,
    target: int | str | None = None,
    depth: int | None = None,
    boxes: bool = False,
) -> dict[str, Any]:
    """Validate all snapshot query options before any CDP call is sent."""
    if isinstance(max, bool) or not isinstance(max, int) or not 1 <= max <= MAX_OUTPUT_BUDGET:
        raise ValueError(f"max must be an integer between 1 and {MAX_OUTPUT_BUDGET}")
    if not isinstance(regex, bool):
        raise ValueError("regex must be a boolean")
    if query is not None:
        if not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY_LEN:
            raise ValueError(f"query must be a non-empty string of 1..{MAX_QUERY_LEN} characters")
    elif regex:
        raise ValueError("regex=True requires a non-empty query string")

    pattern = None
    if regex and query is not None:
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error as err:
            raise ValueError(f"Invalid regular expression {query!r}: {err}") from None

    if context is None:
        ctx = 2
    else:
        if isinstance(context, bool) or not isinstance(context, int) or not 0 <= context <= MAX_CONTEXT:
            raise ValueError(f"context must be an integer between 0 and {MAX_CONTEXT}")
        ctx = context

    if target is not None:
        if isinstance(target, bool):
            raise ValueError("target must be a positive element ID (int) or a non-empty CSS selector (str)")
        if isinstance(target, int):
            if target < 1:
                raise ValueError("target element ID must be a positive integer")
        elif isinstance(target, str):
            if not target.strip() or len(target) > MAX_TARGET_LEN:
                raise ValueError(f"target CSS selector must be a non-empty string of 1..{MAX_TARGET_LEN} characters")
        else:
            raise ValueError("target must be a positive element ID (int) or a non-empty CSS selector (str)")

    if depth is not None:
        if isinstance(depth, bool) or not isinstance(depth, int) or not 0 <= depth <= MAX_DEPTH:
            raise ValueError(f"depth must be an integer between 0 and {MAX_DEPTH}")

    if not isinstance(boxes, bool):
        raise ValueError("boxes must be a boolean")

    return {
        "max": max,
        "query": query,
        "regex": regex,
        "pattern": pattern,
        "context": ctx,
        "target": target,
        "depth": depth,
        "boxes": boxes,
    }


def _evaluate(tab, fn: str) -> Any:
    result = tab._read(
        "Runtime.evaluate",
        expression=f"({fn})()",
        timeout=ax.CDP_TIMEOUT_MS,
        awaitPromise=True,
        returnByValue=True,
        userGesture=True,
    )
    if result.get("exceptionDetails"):
        details = result["exceptionDetails"]
        raise RuntimeError((details.get("exception") or {}).get("description") or details.get("text", "exception"))
    return (result.get("result") or {}).get("value")


def _capture_frames(tab) -> list[dict[str, Any]]:
    """Capture AX trees of the main frame and same-process child frames; cross-origin failures are skipped."""
    for i in range(21):
        try:
            main_nodes = (tab._read("Accessibility.getFullAXTree") or {}).get("nodes") or []
            children: list[tuple[str, str]] = []
            try:
                frame_tree = (tab._read("Page.getFrameTree") or {}).get("frameTree") or {}
            except Exception:
                frame_tree = {}

            def walk_frames(tree: dict[str, Any]) -> None:
                for child in tree.get("childFrames") or []:
                    frame = child.get("frame") or {}
                    fid = frame.get("id")
                    if fid:
                        children.append((frame.get("url", ""), fid))
                    walk_frames(child)

            walk_frames(frame_tree)
            frames = [{"url": "", "nodes": main_nodes}]
            for url, fid in children:
                try:
                    nodes = (tab._read("Accessibility.getFullAXTree", frameId=fid) or {}).get("nodes") or []
                    frames.append({"url": url, "nodes": nodes})
                except Exception:
                    frames.append({"url": url, "nodes": []})
            return frames
        except Exception as err:
            if i >= 20 or not ax.is_context_loss(err):
                raise
            time.sleep(0.05)
    raise AssertionError("unreachable")


def _resolve_selector_target(tab, selector: str) -> int:
    result = tab._read("Runtime.evaluate", expression=f"document.querySelector({json.dumps(selector)})")
    details = result.get("exceptionDetails")
    if details:
        msg = (details.get("exception") or {}).get("description") or details.get("text", "invalid selector")
        raise ValueError(f"Invalid target selector {selector!r}: {msg}")
    object_id = (result.get("result") or {}).get("objectId")
    if not object_id:
        raise ValueError(f"No element matches target selector: {selector}")
    try:
        described = tab._read("DOM.describeNode", objectId=object_id) or {}
    finally:
        with contextlib.suppress(Exception):
            tab._read("Runtime.releaseObject", objectId=object_id)
    backend_id = (described.get("node") or {}).get("backendNodeId")
    if not isinstance(backend_id, int):
        raise ValueError(f"Target selector {selector!r} could not be resolved to a DOM node")
    return backend_id


def _ancestor_path_to(by_id: dict[str, dict[str, Any]], node: dict[str, Any]) -> tuple[str, ...]:
    chain: list[str] = []
    parent_id = node.get("parentId")
    seen: set[str] = set()
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        parent = by_id.get(parent_id)
        if not parent:
            break
        if not parent.get("ignored"):
            role = ax.val(parent.get("role"))
            role = "" if role is None else str(role)
            if role in LANDMARK_ROLES:
                name = ax.norm(ax.val(parent.get("name")))
                chain.append(f'{role} "{ax.clip(name, 40)}"' if name else role)
        parent_id = parent.get("parentId")
    chain.reverse()
    return tuple(chain)


def _walk_frame(
    frame: dict[str, Any],
    root_node: dict[str, Any] | None,
    visible: str | None,
    previous: dict[int, tuple[str, str]],
    max_depth: int | None,
    initial_ancestors: tuple[str, ...] = (),
) -> list[_Entry]:
    nodes = frame.get("nodes") or []
    by_id = {n["nodeId"]: n for n in nodes if "nodeId" in n}
    entries: list[_Entry] = []
    text_parts: list[str] = []
    text_path: tuple[str, ...] = ()
    heading_stack: list[tuple[int, str]] = []

    def current_path(ancestors: tuple[str, ...]) -> tuple[str, ...]:
        headings = tuple(label for _, label in heading_stack)
        return ancestors + headings

    def flush() -> None:
        nonlocal text_path
        if text_parts:
            entries.append(_Entry(line=" ".join(text_parts), path=text_path))
            text_parts.clear()
            text_path = ()

    def walk(node: dict[str, Any] | None, inside: str, depth_level: int, ancestors: tuple[str, ...]) -> None:
        nonlocal text_path
        if not node:
            return
        role_val = ax.val(node.get("role"))
        role = "" if role_val is None else str(role_val)
        name = ax.norm(ax.val(node.get("name")))
        kids = node.get("childIds") or []

        if node.get("ignored"):
            for cid in kids:
                walk(by_id.get(cid), inside, depth_level, ancestors)
            return

        if role == "StaticText":
            folded = ax.fold(name)
            if folded and folded not in inside and (visible is None or folded in visible):
                if not text_parts:
                    text_path = current_path(ancestors)
                text_parts.append(name)
            return

        if max_depth is not None and depth_level > max_depth:
            return

        child_ancestors = ancestors
        if role in LANDMARK_ROLES:
            label = f'{role} "{ax.clip(name, 40)}"' if name else role
            child_ancestors = (*ancestors, label)

        if role == "heading" and name:
            flush()
            level_raw = ax.prop(node, "level")
            level = level_raw if isinstance(level_raw, int) and 1 <= level_raw <= 6 else 2
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            parent_path = current_path(ancestors)
            heading_label = f"## {ax.clip(name, 60)}"
            heading_stack.append((level, heading_label))
            entries.append(_Entry(line=f"## {name}", path=parent_path))
            for cid in kids:
                walk(by_id.get(cid), ax.fold(name), depth_level + 1, child_ancestors)
            return

        node_id = node.get("backendDOMNodeId")
        focusable = (
            ax.prop(node, "focusable")
            and role != "RootWebArea"
            and (name or ax.val(node.get("value")) or ax.prop(node, "editable"))
        )
        if not node_id or not (role in ax.CONTROLS or focusable):
            if role not in ax.BLOCKS:
                for cid in kids:
                    walk(by_id.get(cid), inside, depth_level + 1, child_ancestors)
                return
            flush()
            for cid in kids:
                walk(by_id.get(cid), inside, depth_level + 1, child_ancestors)
            flush()
            return

        flush()
        if entries and entries[-1].node_id is None and entries[-1].line.lower() == name.lower():
            entries.pop()

        value = ax.norm(ax.val(node.get("value")))
        checked, expanded = ax.prop(node, "checked"), ax.prop(node, "expanded")
        states = [
            s
            for s in (
                "" if checked is None else "unchecked" if checked == "false" else "checked",
                "" if expanded is None else "expanded" if expanded else "collapsed",
                "selected" if ax.prop(node, "selected") else "",
                "disabled" if ax.prop(node, "disabled") and not ax.prop(node, "focusable") else "",
                "focused" if ax.prop(node, "focused") else "",
            )
            if s
        ]
        popup = next((c for c in map(by_id.get, kids) if c and ax.val(c.get("role")) == "MenuListPopup"), None)
        options: list[str] = []

        def collect(child: dict[str, Any] | None) -> None:
            if not child:
                return
            if ax.val(child.get("role")) == "option":
                options.append(ax.norm(ax.val(child.get("name"))))
            else:
                for k in child.get("childIds") or []:
                    collect(by_id.get(k))

        collect(popup)
        shown = (
            "select"
            if popup
            else "file"
            if role == "button" and value
            else "textbox"
            if role == "generic" and ax.prop(node, "editable")
            else role
        )
        more = f" | … {len(options) - 5} more" if len(options) > 5 else ""
        line = (
            ("*" if previous and node_id not in previous else "")
            + f"[{node_id}] {shown}"
            + (f' "{ax.clip(name, 150)}"' if name else "")
            + (f" = {ax.quote(ax.clip(value, 100))}" if value else "")
            + (" " + " ".join(states) if states else "")
            + ("  options: " + " | ".join(options[:5]) + more if options else "")
        )
        entries.append(_Entry(line=line, node_id=node_id, role=shown, name=name, path=current_path(ancestors)))
        if popup or role in ax.NATIVE_INPUTS:
            return
        next_inside = ax.fold(f"{inside} {ax.clip(name, 150)} {value}")
        for cid in kids:
            walk(by_id.get(cid), next_inside, depth_level + 1, child_ancestors)
        flush()

    walk(root_node, "", 0, initial_ancestors)
    flush()
    if frame.get("url") and entries:
        entries.insert(0, _Entry(line=f'--- frame {frame["url"]} ---'))
    return entries


def _file_inputs(tab) -> list[dict[str, Any]]:
    try:
        root = (tab._read("DOM.getDocument", depth=0) or {}).get("root") or {}
        root_id = root.get("nodeId")
        if not root_id:
            return []
        ids = (tab._read("DOM.querySelectorAll", nodeId=root_id, selector="input[type=file]") or {}).get("nodeIds") or []
        nodes = []
        for nid in ids:
            node = (tab._read("DOM.describeNode", nodeId=nid) or {}).get("node")
            if node and "backendNodeId" in node:
                nodes.append(node)
        return nodes
    except Exception:
        return []


def _filter_entries(
    entries: list[_Entry],
    query: str,
    pattern: re.Pattern[str] | None,
    context: int,
) -> list[_Entry]:
    query_lower = query.lower()
    matched: list[int] = []
    for idx, entry in enumerate(entries):
        if pattern is not None:
            if pattern.search(entry.line):
                matched.append(idx)
        elif query_lower in entry.line.lower():
            matched.append(idx)

    if not matched:
        return []

    hunks: list[tuple[int, int, list[int]]] = []
    for idx in matched:
        start = max(0, idx - context)
        end = min(len(entries) - 1, idx + context)
        if hunks and start <= hunks[-1][1] + 1:
            prev_start, prev_end, prev_matches = hunks[-1]
            hunks[-1] = (prev_start, max(prev_end, end), [*prev_matches, idx])
        else:
            hunks.append((start, end, [idx]))

    out: list[_Entry] = []
    for hunk_idx, (start, end, hunk_matches) in enumerate(hunks):
        if hunk_idx > 0:
            out.append(_Entry(line="---"))
        first_path = entries[hunk_matches[0]].path
        shown_path: tuple[str, ...] = ()
        if first_path:
            out.append(_Entry(line="path: " + " > ".join(first_path)))
            shown_path = first_path
        match_set = set(hunk_matches)
        for idx in range(start, end + 1):
            entry = entries[idx]
            if idx in match_set and entry.path and entry.path != shown_path:
                out.append(_Entry(line="path: " + " > ".join(entry.path)))
                shown_path = entry.path
            out.append(entry)
    return out


def _fit_count(entries: list[_Entry], budget: float) -> int:
    size = 0
    for i, entry in enumerate(entries):
        size += len(entry.line) + 1
        if size > budget:
            return i
    return len(entries)


def _apply_budget(entries: list[_Entry], max_chars: int) -> list[_Entry]:
    if _fit_count(entries, max_chars) >= len(entries):
        return entries
    head = _fit_count(entries, max_chars * 0.8)
    tail = _fit_count(entries[::-1], max_chars * 0.2)
    if head + tail >= len(entries):
        return entries
    cut = len(entries) - head - tail
    tail_slice = entries[len(entries) - tail :] if tail > 0 else []
    return [
        *entries[:head],
        _Entry(line=f"... {cut} lines cut here (narrow with query=..., target=..., depth=..., or raise max=...)"),
        *tail_slice,
    ]


def _attach_boxes(tab, entries: list[_Entry]) -> None:
    control_entries = [entry for entry in entries if entry.node_id is not None]
    if not control_entries:
        return
    offset_x, offset_y = 0.0, 0.0
    try:
        metrics = tab._read("Page.getLayoutMetrics") or {}
        view = metrics.get("cssVisualViewport") or {}
        offset_x = float(view.get("offsetX") or 0.0)
        offset_y = float(view.get("offsetY") or 0.0)
    except Exception:
        pass

    boxes_by_id: dict[int, str] = {}
    lookups = 0
    deadline = getattr(tab, "deadline", math.inf)
    for entry in control_entries:
        node_id = entry.node_id
        if node_id is None:
            continue
        if node_id in boxes_by_id:
            entry.line += boxes_by_id[node_id]
            continue
        if lookups >= MAX_BOX_LOOKUPS or time.monotonic() >= deadline - 1.5:
            break
        lookups += 1
        try:
            result = tab._read("DOM.getContentQuads", backendNodeId=node_id) or {}
            quads = result.get("quads") or []
        except Exception:
            continue
        if not quads:
            continue
        xs = [float(x) for quad in quads if len(quad) >= 8 for x in quad[0:8:2]]
        ys = [float(y) for quad in quads if len(quad) >= 8 for y in quad[1:8:2]]
        if not xs or not ys:
            continue
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        width, height = max_x - min_x, max_y - min_y
        if not all(math.isfinite(v) for v in (min_x, min_y, width, height)) or width <= 0 or height <= 0:
            continue
        box_suffix = f" box=({round(min_x - offset_x)},{round(min_y - offset_y)},{round(width)},{round(height)})"
        boxes_by_id[node_id] = box_suffix
        entry.line += box_suffix


def query_state(
    tab,
    max: int = 3000,
    query: str | None = None,
    regex: bool = False,
    context: int | None = None,
    target: int | str | None = None,
    depth: int | None = None,
    boxes: bool = False,
) -> ax.Printed:
    """Capture a tree-aware accessibility snapshot with optional search, scoping, depth cap, and bounding boxes."""
    opts = validate_snapshot_options(
        max=max,
        query=query,
        regex=regex,
        context=context,
        target=target,
        depth=depth,
        boxes=boxes,
    )

    ax_helpers = tab.ax
    since = getattr(ax_helpers, "acted_at", 0) if getattr(ax_helpers, "acted", False) else 0
    ax_helpers.acted = False
    settled = ax_helpers.settle(cap_ms=3000, since=since) if hasattr(ax_helpers, "settle") else {}
    probe = settled.get("probe") if isinstance(settled, dict) else None

    target_backend_id: int | None = None
    if isinstance(opts["target"], int):
        target_backend_id = opts["target"]
    elif isinstance(opts["target"], str):
        target_backend_id = _resolve_selector_target(tab, opts["target"])

    frames = _capture_frames(tab)

    if isinstance(probe, dict) and "url" in probe and "title" in probe:
        info = probe
    else:
        try:
            evaluated = _evaluate(tab, "() => ({url: location.href, title: document.title})")
            info = evaluated if isinstance(evaluated, dict) else {}
        except Exception:
            info = {}
        info = {
            "url": info.get("url") or tab._page_url(),
            "title": info.get("title") or "",
        }

    try:
        visible_val = _evaluate(tab, ax.VISIBLE_JS)
        visible = visible_val if isinstance(visible_val, str) else None
    except Exception:
        visible = None

    previous = getattr(ax_helpers, "last", None) or {}
    entries: list[_Entry] = []

    if target_backend_id is not None:
        found_frame = None
        found_node = None
        for frame in frames:
            for node in frame.get("nodes") or []:
                if node.get("backendDOMNodeId") == target_backend_id:
                    found_frame = frame
                    found_node = node
                    break
            if found_node is not None:
                break
        if found_frame is None or found_node is None:
            raise ValueError(f"Target element [{target_backend_id}] not found in accessibility tree")
        by_id = {n["nodeId"]: n for n in found_frame.get("nodes") or [] if "nodeId" in n}
        initial_ancestors = _ancestor_path_to(by_id, found_node)
        entries.extend(_walk_frame(found_frame, found_node, visible, previous, opts["depth"], initial_ancestors))
    else:
        for frame in frames:
            nodes = frame.get("nodes") or []
            root = nodes[0] if nodes else None
            entries.extend(_walk_frame(frame, root, visible, previous, opts["depth"]))

        seen_ids = {entry.node_id for entry in entries if entry.node_id is not None}
        if not (isinstance(probe, dict) and probe.get("files") is False):
            hidden_entries: list[_Entry] = []
            for file_node in _file_inputs(tab):
                bid = file_node["backendNodeId"]
                if bid in seen_ids:
                    continue
                attrs = file_node.get("attributes") or []

                def attr(key: str) -> str | None:
                    return next((attrs[i] for i in range(1, len(attrs), 2) if attrs[i - 1] == key), None)

                fname = next((v for v in (attr("aria-label"), attr("name"), attr("id")) if v is not None), "")
                hidden_entries.append(_Entry(line=f'[{bid}] file "{fname}" (hidden)', node_id=bid, role="file", name=fname))
            entries[:0] = hidden_entries

    if opts["query"] is not None:
        selected = _filter_entries(entries, opts["query"], opts["pattern"], opts["context"])
        if not selected:
            body_entries = [_Entry(line=f'(no matches for {opts["query"]!r})')]
        else:
            body_entries = _apply_budget(selected, opts["max"])
    else:
        if entries:
            body_entries = _apply_budget(entries, opts["max"])
        else:
            nav_err = ax_helpers._nav_error(info["url"]) if hasattr(ax_helpers, "_nav_error") else None
            empty_msg = (
                f"(the page did not load: {nav_err})"
                if nav_err
                else "(nothing in the accessibility tree for this scope)"
            )
            body_entries = [_Entry(line=empty_msg)]

    if opts["boxes"]:
        _attach_boxes(tab, body_entries)

    new_last: dict[int, tuple[str, str]] = {}
    for entry in body_entries:
        if entry.node_id is not None and entry.role is not None:
            new_last[entry.node_id] = (entry.role, entry.name)
    ax_helpers.last = new_last

    pending = settled.get("pending", 0) if isinstance(settled, dict) else 0
    dialogs = ax_helpers._flush_dialogs() if hasattr(ax_helpers, "_flush_dialogs") else ""
    header = (
        f'[state] {info["title"]} | {info["url"]}'
        + (f" | loading: {pending}" if pending else "")
        + dialogs
    )
    out = ax.well_formed(f"{header}\n" + "\n".join(entry.line for entry in body_entries) + "\n[/state]")
    tab._emit(out)
    return ax.Printed(out)
