"""Run 级文件变更快照、Unified Diff 生成与一键安全回滚。

在每次 run 执行文件写工具前后自动捕获工作区内的文件基线（首次修改前的原文）与
修改后状态，支持：
1. 按 run_id 汇总所有新建 / 修改 / 删除文件的 unified diff 与增删行统计；
2. 全量或单文件一键回滚，严格校验工作区边界并检测外部修改冲突，防止静默覆盖。
"""

from __future__ import annotations

from datetime import datetime, timezone
import difflib
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

from agent.redaction import redact_sensitive_text
from agent.tools import edits as edits_mod
from agent.tools import files as files_mod
from agent.workspace import workspace_scope

logger = logging.getLogger(__name__)

MAX_SNAPSHOT_BYTES = 1_000_000
MAX_DIFF_LINES = 500
MAX_DIFF_CHARS = 30_000

SNAPSHOT_TRACKED_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "edit_files",
    "append_file",
    "save_json",
    "delete_file",
    "restore_file_backup",
    "generate_chart",
})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot_dir() -> Path:
    base = edits_mod.BACKUP_DIR / "run_snapshots"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def _snapshot_file_path(snapshot_id: str) -> Path:
    return _snapshot_dir() / f"{snapshot_id}.json"


def _make_snapshot_id(run_id: str, rel_path: str) -> str:
    digest = hashlib.sha256(f"{run_id}:{rel_path}".encode("utf-8")).hexdigest()[:24]
    return f"rs-{digest}"


def _extract_target_paths(tool_name: str, args: dict[str, Any] | None) -> list[str]:
    if not isinstance(args, dict):
        return []
    paths: list[str] = []
    if tool_name == "edit_files":
        raw_edits = args.get("edits")
        if isinstance(raw_edits, list):
            for item in raw_edits:
                if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                    paths.append(item["path"].strip())
    elif tool_name == "generate_chart":
        p = args.get("output_path") or args.get("path")
        if isinstance(p, str) and p.strip():
            paths.append(p.strip())
    else:
        p = args.get("path")
        if isinstance(p, str) and p.strip():
            paths.append(p.strip())
    return list(dict.fromkeys(paths))


def _read_file_state(root: Path, raw_path: str) -> tuple[str | None, bool, bytes | None, str | None]:
    """返回 (relative_path, exists, raw_bytes_or_none, sha256_or_none)。"""
    with workspace_scope(root):
        resolved, err = files_mod._resolve_safe(raw_path)
        if err or resolved is None:
            return None, False, None, None
        if files_mod._is_sensitive_path(raw_path, resolved):
            return None, False, None, None
        try:
            rel = resolved.relative_to(root).as_posix()
        except ValueError:
            return None, False, None, None
        if not resolved.exists() or not resolved.is_file():
            return rel, False, None, None
        try:
            size = resolved.stat().st_size
            if size > MAX_SNAPSHOT_BYTES:
                h = hashlib.sha256()
                with resolved.open("rb") as fh:
                    while chunk := fh.read(65_536):
                        h.update(chunk)
                return rel, True, None, h.hexdigest()
            data = resolved.read_bytes()
            return rel, True, data, _sha256_bytes(data)
        except OSError:
            return rel, False, None, None


def _compute_diff_and_stats(path: str, before: bytes | None, after: bytes | None) -> tuple[str, int, int]:
    if before is None and after is None:
        return "", 0, 0
    if before is not None and b"\x00" in before[:4096]:
        return "（二进制文件，不展示文本差异）", 0, 0
    if after is not None and b"\x00" in after[:4096]:
        return "（二进制文件，不展示文本差异）", 0, 0
    try:
        old_lines = (before or b"").decode("utf-8").splitlines(keepends=True)
        new_lines = (after or b"").decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return "（非 UTF-8 文件，不展示文本差异）", 0, 0
    lines = list(difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
    ))
    additions = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
    deletions = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
    shown = lines[:MAX_DIFF_LINES]
    diff_text = "\n".join(ln.rstrip("\n") for ln in shown)
    truncated = len(lines) > len(shown)
    if len(diff_text) > MAX_DIFF_CHARS:
        diff_text = diff_text[:MAX_DIFF_CHARS]
        truncated = True
    if truncated:
        diff_text += "\n…（差异过长，已截断）"
    return redact_sensitive_text(diff_text), additions, deletions


def _save_before_snapshot(snapshot_id: str, workspace: str, rel_path: str, data: bytes, sha256: str) -> str | None:
    """持久化文件修改前原文（UTF-8 文本或 base64 二进制）。"""
    import base64

    dest = _snapshot_file_path(snapshot_id)
    if dest.is_file():
        return snapshot_id
    record: dict[str, Any] = {
        "version": 1,
        "snapshot_id": snapshot_id,
        "workspace": workspace,
        "path": rel_path,
        "before_sha256": sha256,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        record["encoding"] = "utf-8"
        record["content"] = data.decode("utf-8")
    except UnicodeDecodeError:
        record["encoding"] = "base64"
        record["content_base64"] = base64.b64encode(data).decode("ascii")
    try:
        files_mod._atomic_write(dest, json.dumps(record, ensure_ascii=False))
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        return snapshot_id
    except OSError:
        logger.warning("保存 run 级写前快照失败：%s", rel_path, exc_info=True)
        return None


def _load_before_bytes(snapshot_id: str | None) -> bytes | None:
    if not snapshot_id:
        return None
    import base64

    dest = _snapshot_file_path(snapshot_id)
    if not dest.is_file():
        return None
    try:
        record = json.loads(dest.read_text(encoding="utf-8"))
        if record.get("encoding") == "base64":
            return base64.b64decode(record["content_base64"])
        content = record.get("content")
        if isinstance(content, str):
            return content.encode("utf-8")
    except Exception:
        logger.warning("读取 run 级写前快照失败：%s", snapshot_id, exc_info=True)
    return None


# 进程内暂存写前基线，仅当写后确认文件确有实质变化时才落盘备份与写库，
# 避免预览失败或基线冲突拒绝写入时留下多余备份目录。
_PENDING_PRE_STATES: dict[tuple[str, str], tuple[bool, bytes | None, str | None]] = {}


def capture_pre_write_baselines(
    *,
    store: Any,
    run_id: str,
    workspace: str | Path,
    tool_name: str,
    args: dict[str, Any] | None,
) -> list[str]:
    """工具写入前在内存中捕获目标文件基线（同一 run_id + path 仅首次写入前采样）。"""
    if not run_id or store is None or tool_name not in SNAPSHOT_TRACKED_TOOLS:
        return []
    targets = _extract_target_paths(tool_name, args)
    if not targets:
        return []
    root = Path(workspace).expanduser().resolve()
    captured_rels: list[str] = []
    for raw_path in targets:
        rel, existed, data, sha = _read_file_state(root, raw_path)
        if not rel:
            continue
        captured_rels.append(rel)
        existing = store.get_run_file_snapshot(run_id, rel)
        if existing is not None:
            continue
        key = (run_id, rel)
        if key not in _PENDING_PRE_STATES:
            _PENDING_PRE_STATES[key] = (existed, data, sha)
    return captured_rels


def finalize_post_write_snapshots(
    *,
    store: Any,
    run_id: str,
    workspace: str | Path,
    rel_paths: list[str],
) -> None:
    """工具写入完成后，按本轮最初基线重算当前状态、Unified Diff 与增删统计。"""
    if not run_id or store is None or not rel_paths:
        return
    root = Path(workspace).expanduser().resolve()
    for rel in rel_paths:
        row = store.get_run_file_snapshot(run_id, rel)
        pending = _PENDING_PRE_STATES.pop((run_id, rel), None)
        _, exists_now, after_bytes, after_sha = _read_file_state(root, rel)

        if row is not None:
            existed_before = bool(row["existed_before"])
            before_sha = row["before_sha256"]
            before_backup_id = row["before_backup_id"]
            before_bytes = _load_before_bytes(before_backup_id) if existed_before else None
        elif pending is not None:
            existed_before, before_bytes, before_sha = pending
            if existed_before == exists_now and before_sha == after_sha:
                # 写工具未实际改变磁盘内容（如基线校验拒绝写入），不创建备份目录也不写库
                continue
            before_backup_id = None
            if existed_before and before_bytes is not None and before_sha is not None:
                before_backup_id = _save_before_snapshot(
                    _make_snapshot_id(run_id, rel), str(root), rel, before_bytes, before_sha,
                )
        else:
            continue

        if existed_before == exists_now and before_sha == after_sha:
            kind = "unchanged"
            diff_text, adds, dels = "", 0, 0
        else:
            if not existed_before and exists_now:
                kind = "added"
            elif existed_before and not exists_now:
                kind = "deleted"
            else:
                kind = "modified"
            if existed_before and before_bytes is None:
                diff_text, adds, dels = "（原文件过大或快照不可用，仅记录摘要）", 0, 0
            elif exists_now and after_bytes is None:
                diff_text, adds, dels = "（新文件过大，仅记录摘要）", 0, 0
            else:
                diff_text, adds, dels = _compute_diff_and_stats(rel, before_bytes, after_bytes)
        store.upsert_run_file_snapshot(
            run_id=run_id,
            workspace=str(root),
            path=rel,
            existed_before=existed_before,
            before_sha256=before_sha,
            before_backup_id=before_backup_id,
            after_sha256=after_sha,
            kind=kind,
            additions=adds,
            deletions=dels,
            diff=diff_text,
            rolled_back_at=None,
        )


def rollback_run_snapshots(
    *,
    store: Any,
    run_id: str,
    workspace: str | Path,
    paths: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """安全回滚指定 run 的全部或部分文件变更，默认校验磁盘冲突防静默覆盖。"""
    root = Path(workspace).expanduser().resolve()
    rows = store.list_run_file_snapshots(run_id, workspace=str(root))
    target_set = set(paths) if paths else None

    rolled_back: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    with workspace_scope(root):
        for row in rows:
            rel = row["path"]
            if target_set is not None and rel not in target_set:
                continue
            if row["kind"] == "unchanged":
                skipped.append({"path": rel, "reason": "文件未发生实质变更"})
                continue
            if row.get("rolled_back_at"):
                skipped.append({"path": rel, "reason": "该文件已回滚"})
                continue

            resolved, err = files_mod._resolve_safe(rel)
            if err or resolved is None:
                conflicts.append({"path": rel, "reason": err or "路径越界或非法"})
                continue
            if files_mod._is_sensitive_path(rel, resolved):
                conflicts.append({"path": rel, "reason": "受保护或敏感路径禁止回滚"})
                continue

            _, exists_now, _, cur_sha = _read_file_state(root, rel)
            expected_after_sha = row["after_sha256"]
            existed_before = bool(row["existed_before"])
            before_sha = row["before_sha256"]

            # 已经与基线一致
            if (not existed_before and not exists_now) or (existed_before and exists_now and cur_sha == before_sha):
                store.mark_run_file_snapshot_rolled_back(run_id, rel)
                skipped.append({"path": rel, "reason": "文件当前已与修改前一致"})
                continue

            # 磁盘冲突检测
            if not force:
                if row["kind"] in {"added", "modified"}:
                    if not exists_now or cur_sha != expected_after_sha:
                        conflicts.append({
                            "path": rel,
                            "reason": "文件已被外部修改或删除，已拒绝静默覆盖（如需强制恢复请显式确认）",
                        })
                        continue
                elif row["kind"] == "deleted":
                    if exists_now:
                        conflicts.append({
                            "path": rel,
                            "reason": "该路径已被外部重新创建，已拒绝静默覆盖",
                        })
                        continue

            if not existed_before:
                # 本轮新建的文件 -> 删除
                try:
                    resolved.unlink(missing_ok=True)
                    store.mark_run_file_snapshot_rolled_back(run_id, rel)
                    rolled_back.append({"path": rel, "action": "deleted_created_file"})
                except OSError as exc:
                    conflicts.append({"path": rel, "reason": f"删除新建文件失败：{exc}"})
            else:
                before_bytes = _load_before_bytes(row["before_backup_id"])
                if before_bytes is None:
                    conflicts.append({"path": rel, "reason": "缺少修改前原文快照（文件过大或快照已清理）"})
                    continue
                try:
                    resolved.parent.mkdir(parents=True, exist_ok=True)
                    files_mod._atomic_write_bytes(resolved, before_bytes)
                    store.mark_run_file_snapshot_rolled_back(run_id, rel)
                    rolled_back.append({"path": rel, "action": "restored_previous_content"})
                except OSError as exc:
                    conflicts.append({"path": rel, "reason": f"写回原文件失败：{exc}"})

    return {
        "run_id": run_id,
        "rolled_back": rolled_back,
        "conflicts": conflicts,
        "skipped": skipped,
        "ok": len(conflicts) == 0,
    }
