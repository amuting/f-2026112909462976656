# -*- coding: utf-8 -*-
"""找出資料夾裡內容相同、而且超過 1MB 的影音檔，匯出完整路徑，並可保留一份、刪除其餘複本。

只檢查聲音與影片。影像檔不檢查。比對的是檔案內容，不是檔名。

用法
----
不帶參數會開啟視窗：

    python find_duplicate_images.py

只掃描並匯出文字檔（不會刪除）：

    python find_duplicate_images.py D:\\Photos

刪除重複檔，每組保留修改時間較早的一個，其餘移到資源回收桶：

    python find_duplicate_images.py D:\\Photos --delete

略過再次確認：

    python find_duplicate_images.py D:\\Photos --delete --yes

永久刪除（不進資源回收桶，無法還原）：

    python find_duplicate_images.py D:\\Photos --delete --yes --permanent
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import os
import queue
import stat
import sys
import threading
from collections import defaultdict
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".jpe",
    ".jfif",
    ".png",
    ".gif",
    ".bmp",
    ".dib",
    ".webp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
    ".avif",
    ".ico",
    ".raw",
    ".cr2",
    ".cr3",
    ".nef",
    ".nrw",
    ".arw",
    ".dng",
    ".orf",
    ".rw2",
    ".pef",
    ".srw",
    ".raf",
    ".psd",
    ".tga",
    ".jp2",
}

AUDIO_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".flac",
    ".aac",
    ".m4a",
    ".wma",
    ".ogg",
    ".opus",
    ".oga",
    ".aiff",
    ".aif",
    ".ape",
    ".wv",
    ".mka",
    ".ac3",
    ".dts",
    ".amr",
    ".mid",
    ".midi",
    ".caf",
    ".au",
}

VIDEO_EXTENSIONS = {
    ".mp4",
    ".m4v",
    ".mov",
    ".qt",
    ".avi",
    ".mkv",
    ".wmv",
    ".flv",
    ".webm",
    ".mpeg",
    ".mpg",
    ".mpe",
    ".m2v",
    ".m2ts",
    ".mts",
    ".ts",
    ".3gp",
    ".3g2",
    ".vob",
    ".ogv",
    ".asf",
    ".rm",
    ".rmvb",
    ".f4v",
    ".divx",
    ".wtv",
}

# 只搜尋影音。影像副檔名留著，是為了明確排除，避免 --ext 把它們加回來。
MEDIA_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS
# 超過 1MB。1MB 以 Windows 的演算法計，等於 1024 × 1024 位元組。剛好 1MB 的檔案不收。
MIN_FILE_BYTES = 1024 * 1024

# 掃到整顆磁碟時，這些資料夾不是使用者的媒體檔，也不該拿去刪。
SKIP_DIR_NAMES = {
    "$recycle.bin",
    "system volume information",
}

KEEP_STRATEGIES = ("oldest", "newest", "first", "shortest")
PARTIAL_BYTES = 64 * 1024
READ_CHUNK = 1024 * 1024

STRATEGY_LABELS = {
    "oldest": "保留修改時間較早的一個（時間相同就保留路徑排序前面的）",
    "newest": "保留修改時間較新的一個（時間相同就保留路徑排序前面的）",
    "first": "保留完整路徑排序最前面的一個",
    "shortest": "保留路徑較短的一個（一樣短就保留排序前面的）",
}


@dataclass
class FileInfo:
    """一個超過 1MB 的影音檔在磁碟上的位置，以及之後要用來比對的資訊。"""

    path: Path
    size: int
    mtime: float
    # ("inode", 裝置, 編號) 代表同一個檔案的硬連結。
    # 編號拿不到時改用路徑，避免把不同檔案誤認成同一個。
    identity: tuple


@dataclass
class DuplicateGroup:
    """內容完全相同、但不是同一個檔案的一組影音檔。"""

    digest: str
    size: int
    files: list[FileInfo]

    def wasted_bytes(self) -> int:
        extra_copies = len({item.identity for item in self.files}) - 1
        return self.size * max(extra_copies, 0)


@dataclass
class ScanResult:
    root: Path
    started_at: datetime
    finished_at: datetime
    image_count: int
    image_bytes: int
    compared_count: int
    groups: list[DuplicateGroup]
    kind_counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass
class DeleteResult:
    kept: list[Path]
    deleted: list[Path]
    failed: list[tuple[Path, str]]
    mode: str


def configure_stdio() -> None:
    """讓 Windows 主控台可以印出中文路徑。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


def file_kind(path: Path) -> str:
    """依副檔名分辨聲音或影片。影像檔不在搜尋範圍內。"""
    suffix = path.suffix.casefold()
    if suffix in VIDEO_EXTENSIONS:
        return "影片"
    if suffix in AUDIO_EXTENSIONS:
        return "聲音"
    return "其他"


def describe_file(item: FileInfo) -> str:
    """報告用的一行：類型加上完整路徑。"""
    return f"[{file_kind(item.path)}] {item.path}"


def count_kinds(files: list[FileInfo]) -> dict[str, int]:
    counts = {"聲音": 0, "影片": 0}
    for item in files:
        kind = file_kind(item.path)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def format_kind_counts(counts: dict[str, int]) -> str:
    parts = [f"{name} {counts.get(name, 0)}" for name in ("聲音", "影片")]
    others = counts.get("其他", 0)
    if others:
        parts.append(f"其他 {others}")
    return "、".join(parts)


def format_bytes(size: int) -> str:
    """把位元組數轉成比較好讀的單位。"""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{size} 位元組"
            return f"{size:,} 位元組（{value:.2f} {unit}）"
        value /= 1024
    return f"{size:,} 位元組"


def file_identity(path: Path, stat_result: os.stat_result) -> tuple:
    """區分「同一個檔案的兩個名稱」和「兩個內容相同的複本」。"""
    inode = int(getattr(stat_result, "st_ino", 0) or 0)
    if inode:
        return ("inode", int(stat_result.st_dev), inode)
    return ("path", os.path.normcase(str(path)))


def is_inside(root: Path, path: Path) -> bool:
    """刪除前再確認路徑仍在使用者指定的資料夾裡。"""
    try:
        root_text = os.path.normcase(str(root.resolve()))
        path_text = os.path.normcase(str(path.resolve()))
        return os.path.commonpath([root_text, path_text]) == root_text
    except (OSError, ValueError):
        return False


def hash_file(path: Path, limit: int | None = None) -> str:
    """計算 SHA-256。limit 有值時只讀前面那段，用來先淘汰明顯不同的檔。"""
    digest = hashlib.sha256()
    remaining = limit
    with path.open("rb") as handle:
        while True:
            chunk_size = READ_CHUNK
            if remaining is not None:
                if remaining <= 0:
                    break
                chunk_size = min(chunk_size, remaining)
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return digest.hexdigest()


def collect_images(
    root: Path,
    extensions: set[str],
    errors: list[str],
    on_progress,
) -> list[FileInfo]:
    """走訪資料夾，只收集超過 1MB 的聲音與影片。影像檔與較小的檔先排除，也不讀內容。"""
    found: list[FileInfo] = []
    seen: set[str] = set()

    def remember_error(error: OSError) -> None:
        location = getattr(error, "filename", None) or root
        errors.append(f"無法讀取：{location}（{error.strerror or error}）")

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=remember_error):
        kept_dirs = []
        for name in dirnames:
            if name.casefold() in SKIP_DIR_NAMES:
                continue
            folder = Path(dirpath) / name
            try:
                if folder.is_symlink():
                    continue
            except OSError as error:
                remember_error(error)
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in filenames:
            path = (Path(dirpath) / name).absolute()
            suffix = path.suffix.casefold()
            if suffix in IMAGE_EXTENSIONS or suffix not in extensions:
                continue
            key = os.path.normcase(str(path))
            if key in seen:
                continue
            try:
                if path.is_symlink():
                    continue
                stat_result = path.stat()
            except OSError as error:
                remember_error(error)
                continue
            if not stat.S_ISREG(stat_result.st_mode) or stat_result.st_size <= MIN_FILE_BYTES:
                continue
            seen.add(key)
            found.append(
                FileInfo(
                    path=path,
                    size=int(stat_result.st_size),
                    mtime=float(stat_result.st_mtime),
                    identity=file_identity(path, stat_result),
                )
            )
            if on_progress and len(found) % 100 == 0:
                on_progress(f"已找到 {len(found)} 個超過 1MB 的影音檔，目前：{path}")

    if on_progress:
        on_progress(f"檔案清單完成，共 {len(found)} 個。")
    return found


def find_duplicate_images(
    root: Path,
    extensions: set[str] | None = None,
    on_progress=None,
) -> ScanResult:
    """找出內容重複、而且超過 1MB 的聲音與影片。

    影像檔不檢查。先用檔案大小分組。大小只有一份的檔案不可能有完整複本，就不必讀內容。
    大小相同的檔案先看前 64KB，仍相同才計算完整的 SHA-256。
    """
    root = root.absolute()
    started_at = datetime.now()
    errors: list[str] = []
    chosen = extensions or set(MEDIA_EXTENSIONS)
    images = collect_images(root, chosen, errors, on_progress)

    by_size: dict[int, list[FileInfo]] = defaultdict(list)
    for item in images:
        by_size[item.size].append(item)
    candidates = [item for group in by_size.values() if len(group) >= 2 for item in group]

    if on_progress:
        on_progress(
            f"大小唯一的檔案已略過。需要比對內容的檔案有 {len(candidates)} 個。"
        )

    full_digest: dict[Path, str] = {}
    done = 0
    for size, group in by_size.items():
        if len(group) < 2:
            continue
        by_partial: dict[str, list[FileInfo]] = defaultdict(list)
        whole_file = size <= PARTIAL_BYTES
        for item in group:
            try:
                partial = hash_file(item.path, None if whole_file else PARTIAL_BYTES)
            except OSError as error:
                errors.append(f"無法讀取：{item.path}（{error.strerror or error}）")
                done += 1
                continue
            if whole_file:
                full_digest[item.path] = partial
            by_partial[partial].append(item)
            done += 1
            if on_progress and done % 20 == 0:
                on_progress(f"正在比對內容 {done}/{len(candidates)}：{item.path.name}")

        if whole_file:
            continue
        for partial_group in by_partial.values():
            if len(partial_group) < 2:
                continue
            for item in partial_group:
                if on_progress and item.size >= 32 * 1024 * 1024:
                    on_progress(f"正在計算完整指紋（{format_bytes(item.size)}）：{item.path.name}")
                try:
                    full_digest[item.path] = hash_file(item.path)
                except OSError as error:
                    errors.append(f"無法讀取：{item.path}（{error.strerror or error}）")

    by_digest: dict[tuple[int, str], list[FileInfo]] = defaultdict(list)
    for item in candidates:
        digest = full_digest.get(item.path)
        if digest:
            by_digest[(item.size, digest)].append(item)

    groups: list[DuplicateGroup] = []
    for (size, digest), files in by_digest.items():
        identities = {item.identity for item in files}
        if len(identities) < 2:
            continue
        files.sort(key=lambda item: os.path.normcase(str(item.path)))
        groups.append(DuplicateGroup(digest=digest, size=size, files=files))

    groups.sort(key=lambda group: (-group.wasted_bytes(), os.path.normcase(str(group.files[0].path))))
    finished_at = datetime.now()
    if on_progress:
        on_progress(f"比對完成，重複群組 {len(groups)} 組。")
    return ScanResult(
        root=root,
        started_at=started_at,
        finished_at=finished_at,
        image_count=len(images),
        image_bytes=sum(item.size for item in images),
        compared_count=len(candidates),
        groups=groups,
        kind_counts=count_kinds(images),
        errors=errors,
    )


def choose_keeper(group: DuplicateGroup, strategy: str) -> FileInfo:
    """決定這一組要留下哪一個檔案。"""
    if strategy not in KEEP_STRATEGIES:
        raise ValueError(f"不認識的保留方式：{strategy}")

    def by_path(item: FileInfo):
        return os.path.normcase(str(item.path))

    if strategy == "oldest":
        return min(group.files, key=lambda item: (item.mtime, by_path(item)))
    if strategy == "newest":
        # 時間相同時，min 會落到路徑排序前面的那個。
        return min(group.files, key=lambda item: (-item.mtime, by_path(item)))
    if strategy == "shortest":
        return min(group.files, key=lambda item: (len(str(item.path)), by_path(item)))
    return min(group.files, key=by_path)


def removal_plan(group: DuplicateGroup, strategy: str) -> tuple[FileInfo, list[FileInfo], list[FileInfo]]:
    """回傳 (保留的代表路徑, 同一個檔案的其他名稱, 要刪除的複本)。"""
    keeper = choose_keeper(group, strategy)
    aliases = [
        item
        for item in group.files
        if item.identity == keeper.identity and item.path != keeper.path
    ]
    extras = [item for item in group.files if item.identity != keeper.identity]
    return keeper, aliases, extras


def iter_removals(groups: list[DuplicateGroup], strategy: str) -> list[Path]:
    paths: list[Path] = []
    seen: set[str] = set()
    for group in groups:
        _keeper, _aliases, extras = removal_plan(group, strategy)
        for item in extras:
            key = os.path.normcase(str(item.path))
            if key in seen:
                continue
            seen.add(key)
            paths.append(item.path)
    return paths


def render_report(result: ScanResult, strategy: str) -> str:
    """產生給人閱讀的完整報告。路徑一律是絕對路徑。"""
    removals = iter_removals(result.groups, strategy)
    wasted = sum(group.wasted_bytes() for group in result.groups)
    elapsed = result.finished_at - result.started_at
    lines = [
        "重複影音報告",
        "============",
        f"掃描資料夾：{result.root}",
        f"開始時間：{result.started_at:%Y-%m-%d %H:%M:%S}",
        f"結束時間：{result.finished_at:%Y-%m-%d %H:%M:%S}",
        f"花費時間：{elapsed.total_seconds():.1f} 秒",
        f"檔案數量：{result.image_count}（{format_kind_counts(result.kind_counts)}）",
        f"檔案總大小：{format_bytes(result.image_bytes)}",
        f"實際比對內容的數量：{result.compared_count}",
        f"重複群組：{len(result.groups)}",
        f"可刪除的複本：{len(removals)}",
        f"刪除複本後可釋出：{format_bytes(wasted)}",
        f"保留方式：{STRATEGY_LABELS[strategy]}",
        f"搜尋條件：只檢查聲音與影片，且檔案大小超過 1MB（{MIN_FILE_BYTES:,} 位元組）。影像檔不檢查。",
        "比對方式：先依檔案大小分組，再以 SHA-256 比對完整內容。",
        "檔名不同也沒有關係，內容相同就會列在同一組。",
        "",
    ]

    if not result.groups:
        lines.append("沒有找到內容重複、而且超過 1MB 的影音檔。")
    else:
        lines.append("每一組都會保留一個檔案，其餘複本列在「可刪除」。")
        lines.append("")

    for index, group in enumerate(result.groups, start=1):
        keeper, aliases, extras = removal_plan(group, strategy)
        kinds = sorted({file_kind(item.path) for item in group.files})
        lines.extend(
            [
                "----------------------------------------",
                f"群組 {index}",
                f"類型：{'、'.join(kinds)}",
                f"大小：{format_bytes(group.size)}",
                f"SHA-256：{group.digest}",
                "【保留】",
                describe_file(keeper),
            ]
        )
        if aliases:
            lines.append("【同一個檔案的其他路徑，不會刪除】")
            lines.extend(describe_file(item) for item in aliases)
        lines.append("【重複，可刪除】")
        if extras:
            lines.extend(describe_file(item) for item in extras)
        else:
            lines.append("（沒有）")
        lines.append("")

    lines.append("========================================")
    lines.append("建議刪除的完整路徑（每行一個）")
    lines.append("========================================")
    if removals:
        lines.extend(str(path) for path in removals)
    else:
        lines.append("（沒有可刪除的路徑）")
    lines.append("")

    if result.errors:
        lines.append("========================================")
        lines.append("掃描時讀不到的項目")
        lines.append("========================================")
        lines.extend(result.errors)
        lines.append("")

    lines.extend(
        [
            "刪除方式",
            "--------",
            "視窗程式：掃描完成後按「刪除重複檔，保留一份」。",
            "命令列：在同一個資料夾路徑後面加上 --delete。",
            "預設會把複本移到資源回收桶，每組仍保留上面標示的那一個。",
            "若要永久刪除，再加 --permanent。永久刪除無法從資源回收桶還原。",
            "範例：",
            f'  python find_duplicate_images.py "{result.root}" --delete',
            f'  python find_duplicate_images.py "{result.root}" --delete --yes --keep {strategy}',
            "",
        ]
    )
    return "\n".join(lines)


def default_output_dir() -> Path:
    return Path(__file__).resolve().parent


def timestamp_name(prefix: str, when: datetime | None = None) -> str:
    moment = when or datetime.now()
    return f"{prefix}_{moment:%Y%m%d_%H%M%S}.txt"


def write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig 讓 Windows 記事本直接正確開啟中文。
    path.write_text(content, encoding="utf-8-sig")
    return path


def export_result(result: ScanResult, strategy: str, report_path: Path | None = None) -> tuple[Path, Path | None]:
    """寫出完整報告，以及只有待刪路徑的純文字清單。"""
    moment = result.finished_at
    folder = default_output_dir()
    report = report_path or (folder / timestamp_name("重複影音報告", moment))
    write_text(report, render_report(result, strategy))

    removals = iter_removals(result.groups, strategy)
    delete_list = None
    if removals:
        delete_list = report.with_name(timestamp_name("建議刪除的路徑", moment))
        write_text(delete_list, "\n".join(str(path) for path in removals) + "\n")
    return report, delete_list


class RecycleError(OSError):
    pass


def move_to_recycle_bin(paths: list[Path]) -> None:
    """用 Windows 殼層把檔案移到資源回收桶。"""
    if not paths:
        return
    if sys.platform != "win32":
        raise RecycleError("資源回收桶只在 Windows 上可用。")

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", ctypes.c_void_p),
            ("pTo", ctypes.c_void_p),
            ("fFlags", wintypes.WORD),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_void_p),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    buffer_text = "\0".join(str(path) for path in paths) + "\0\0"
    buffer = ctypes.create_unicode_buffer(buffer_text)
    operation = SHFILEOPSTRUCTW()
    operation.hwnd = None
    operation.wFunc = FO_DELETE
    operation.pFrom = ctypes.addressof(buffer)
    operation.pTo = None
    operation.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    operation.fAnyOperationsAborted = False
    operation.hNameMappings = None
    operation.lpszProgressTitle = None

    shell32 = ctypes.windll.shell32
    shell32.SHFileOperationW.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
    shell32.SHFileOperationW.restype = ctypes.c_int
    code = shell32.SHFileOperationW(ctypes.byref(operation))
    if code != 0 or operation.fAnyOperationsAborted:
        raise RecycleError(f"無法移到資源回收桶（代碼 {code}）。")


def delete_duplicates(
    result: ScanResult,
    strategy: str,
    permanent: bool = False,
    on_progress=None,
) -> DeleteResult:
    """刪除每組多餘的複本。被選為保留的那個檔案不會被刪。"""
    kept: list[Path] = []
    deleted: list[Path] = []
    failed: list[tuple[Path, str]] = []
    mode = "permanent" if permanent else "recycle"

    for group in result.groups:
        keeper, _aliases, _extras = removal_plan(group, strategy)
        kept.append(keeper.path)

    planned = iter_removals(result.groups, strategy)
    keeper_keys = {os.path.normcase(str(path)) for path in kept}

    batch: list[Path] = []

    def flush() -> None:
        if not batch:
            return
        current = list(batch)
        batch.clear()
        if permanent:
            for path in current:
                try:
                    path.unlink()
                except OSError as error:
                    failed.append((path, error.strerror or str(error)))
                    continue
                if path.exists():
                    failed.append((path, "檔案仍然存在。"))
                else:
                    deleted.append(path)
            return
        recycle_error = ""
        try:
            move_to_recycle_bin(current)
        except OSError as error:
            recycle_error = error.strerror or str(error)
        for path in current:
            if not path.exists():
                deleted.append(path)
            else:
                failed.append((path, recycle_error or "檔案仍然存在，沒有進入資源回收桶。"))

    for index, path in enumerate(planned, start=1):
        key = os.path.normcase(str(path))
        if key in keeper_keys:
            failed.append((path, "這是要保留的檔案，已略過。"))
            continue
        if not is_inside(result.root, path):
            failed.append((path, "路徑不在掃描資料夾內，已略過。"))
            continue
        if not path.exists():
            failed.append((path, "檔案已經不存在。"))
            continue
        batch.append(path)
        if len(batch) >= 40:
            flush()
        if on_progress and index % 20 == 0:
            on_progress(f"正在處理要刪除的檔案 {index}/{len(planned)}")
    flush()
    if on_progress:
        on_progress(f"刪除處理完成。成功 {len(deleted)} 個，失敗 {len(failed)} 個。")
    return DeleteResult(kept=kept, deleted=deleted, failed=failed, mode=mode)


def render_delete_log(result: ScanResult, delete_result: DeleteResult, strategy: str) -> str:
    action = "永久刪除" if delete_result.mode == "permanent" else "移到資源回收桶"
    lines = [
        "重複影音刪除紀錄",
        "================",
        f"時間：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"掃描資料夾：{result.root}",
        f"處理方式：{action}",
        f"保留方式：{STRATEGY_LABELS[strategy]}",
        f"成功：{len(delete_result.deleted)}",
        f"失敗：{len(delete_result.failed)}",
        "",
        "【保留的完整路徑】",
    ]
    lines.extend(str(path) for path in delete_result.kept)
    lines.extend(["", f"【已{action}的完整路徑】"])
    if delete_result.deleted:
        lines.extend(str(path) for path in delete_result.deleted)
    else:
        lines.append("（沒有）")
    lines.extend(["", "【失敗的完整路徑】"])
    if delete_result.failed:
        for path, reason in delete_result.failed:
            lines.append(f"{path}\t{reason}")
    else:
        lines.append("（沒有）")
    lines.append("")
    return "\n".join(lines)


def confirm_delete(result: ScanResult, strategy: str, permanent: bool) -> bool:
    removals = iter_removals(result.groups, strategy)
    if not removals:
        print("沒有可刪除的重複檔。")
        return False
    action = "永久刪除" if permanent else "移到資源回收桶"
    print("")
    print(f"將{action} {len(removals)} 個重複檔，每組保留一個。")
    print(f"保留方式：{STRATEGY_LABELS[strategy]}")
    preview = removals[:20]
    for path in preview:
        print(f"  刪除 {path}")
    if len(removals) > len(preview):
        print(f"  ……另外還有 {len(removals) - len(preview)} 個")
    if permanent:
        print("永久刪除後無法從資源回收桶還原。")
    answer = input("確定要繼續嗎？請輸入 yes 或 是：").strip().casefold()
    return answer in {"yes", "y", "是"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="找出 Windows 資料夾裡內容重複、而且超過 1MB 的聲音與影片。影像檔不檢查。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "範例：\n"
            "  python find_duplicate_images.py\n"
            "  python find_duplicate_images.py D:\\Photos\n"
            "  python find_duplicate_images.py D:\\Photos --delete\n"
            "  python find_duplicate_images.py D:\\Photos --delete --yes --keep oldest\n"
        ),
    )
    parser.add_argument("folder", nargs="?", help="要掃描的資料夾。省略時開啟視窗。")
    parser.add_argument("--export", help="報告文字檔的儲存路徑。")
    parser.add_argument(
        "--keep",
        choices=KEEP_STRATEGIES,
        default="oldest",
        help="每一組要保留哪一個。預設是 oldest（修改時間較早）。",
    )
    parser.add_argument("--delete", action="store_true", help="刪除重複檔，每組保留一個。")
    parser.add_argument("--yes", action="store_true", help="刪除前不再詢問。")
    parser.add_argument(
        "--permanent",
        action="store_true",
        help="永久刪除，不移到資源回收桶。",
    )
    parser.add_argument("--console", action="store_true", help="不要開啟視窗，改在命令列詢問資料夾。")
    parser.add_argument(
        "--ext",
        help="額外納入的副檔名，以逗號分隔，例如 .mp4,.flac。會與內建清單合併。",
    )
    return parser


def parse_extensions(extra: str | None) -> set[str]:
    extensions = set(MEDIA_EXTENSIONS)
    if not extra:
        return extensions
    for piece in extra.split(","):
        text = piece.strip().lower()
        if not text:
            continue
        if not text.startswith("."):
            text = "." + text
        if text in IMAGE_EXTENSIONS:
            continue
        extensions.add(text)
    return extensions


def run_cli(folder: str, export: str | None, strategy: str, delete: bool, assume_yes: bool, permanent: bool, extensions: set[str]) -> int:
    root = Path(folder.strip().strip('"')).expanduser()
    if not root.exists() or not root.is_dir():
        print(f"找不到資料夾：{root}", file=sys.stderr)
        return 1

    print(f"開始掃描：{root.absolute()}")
    result = find_duplicate_images(root, extensions, on_progress=print)
    report_path = Path(export).expanduser() if export else None
    if report_path and report_path.is_dir():
        report_path = report_path / timestamp_name("重複影音報告", result.finished_at)
    saved_report, delete_list = export_result(result, strategy, report_path)

    print("")
    print(render_report(result, strategy))
    print(f"已匯出報告：{saved_report}")
    if delete_list:
        print(f"已匯出待刪路徑：{delete_list}")

    if not delete:
        print("")
        print("這次只產生清單，沒有刪除檔案。")
        print("若要保留每組其中一個、其餘移到資源回收桶，請加上 --delete 再執行一次。")
        return 0

    if not assume_yes and not confirm_delete(result, strategy, permanent):
        print("已取消刪除。報告仍然保留。")
        return 0

    delete_result = delete_duplicates(result, strategy, permanent=permanent, on_progress=print)
    log_path = saved_report.with_name(timestamp_name("刪除紀錄"))
    write_text(log_path, render_delete_log(result, delete_result, strategy))
    action = "永久刪除" if permanent else "移到資源回收桶"
    print("")
    print(f"已{action}：{len(delete_result.deleted)} 個")
    print(f"失敗：{len(delete_result.failed)} 個")
    print(f"已匯出刪除紀錄：{log_path}")
    for path, reason in delete_result.failed:
        print(f"失敗 {path}：{reason}", file=sys.stderr)
    return 1 if delete_result.failed else 0


class DuplicateApp:
    """給一般 Windows 使用的簡單視窗。掃描與刪除都走同一套函式。"""

    def __init__(self) -> None:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk

        self.tk = tk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.ttk = ttk

        self.root = tk.Tk()
        self.root.title("重複影音檔尋找工具")
        self.root.geometry("980x680")
        self.root.minsize(760, 520)

        self.folder_var = tk.StringVar()
        self.keep_var = tk.StringVar(value="oldest")
        self.permanent_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(
            value="只搜尋超過 1MB 的聲音與影片，影像檔會略過。選擇資料夾後按「開始掃描」。掃描本身不會刪除檔案。"
        )
        self.events: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.result: ScanResult | None = None
        self.report_file: Path | None = None
        self.delete_list_file: Path | None = None

        self._build(scrolledtext)
        self.root.after(120, self._poll)

    def _build(self, scrolledtext) -> None:
        tk = self.tk
        ttk = self.ttk
        pad = {"padx": 10, "pady": 6}

        frame = ttk.Frame(self.root)
        frame.pack(fill=tk.BOTH, expand=True)

        folder_row = ttk.Frame(frame)
        folder_row.pack(fill=tk.X, **pad)
        ttk.Label(folder_row, text="資料夾").pack(side=tk.LEFT)
        entry = ttk.Entry(folder_row, textvariable=self.folder_var)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        ttk.Button(folder_row, text="瀏覽", command=self.choose_folder).pack(side=tk.LEFT)

        option_row = ttk.Frame(frame)
        option_row.pack(fill=tk.X, **pad)
        ttk.Label(option_row, text="保留方式").pack(side=tk.LEFT)
        keep_box = ttk.Combobox(
            option_row,
            textvariable=self.keep_var,
            state="readonly",
            width=72,
            values=[f"{key} — {STRATEGY_LABELS[key]}" for key in KEEP_STRATEGIES],
        )
        keep_box.current(0)
        keep_box.pack(side=tk.LEFT, padx=8)
        keep_box.bind("<<ComboboxSelected>>", lambda _event: self.refresh_view())
        self.keep_box = keep_box

        button_row = ttk.Frame(frame)
        button_row.pack(fill=tk.X, **pad)
        self.scan_button = ttk.Button(button_row, text="開始掃描", command=self.start_scan)
        self.scan_button.pack(side=tk.LEFT)
        self.export_button = ttk.Button(button_row, text="另存報告", command=self.save_report_as, state=tk.DISABLED)
        self.export_button.pack(side=tk.LEFT, padx=8)
        self.delete_button = ttk.Button(
            button_row,
            text="刪除重複檔，保留一份",
            command=self.start_delete,
            state=tk.DISABLED,
        )
        self.delete_button.pack(side=tk.LEFT)
        ttk.Checkbutton(
            button_row,
            text="永久刪除（不進資源回收桶）",
            variable=self.permanent_var,
        ).pack(side=tk.LEFT, padx=12)

        ttk.Label(frame, textvariable=self.status_var, wraplength=920).pack(fill=tk.X, **pad)
        self.output = scrolledtext.ScrolledText(frame, wrap=tk.NONE, font=("Microsoft JhengHei UI", 10))
        self.output.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        self._show_help()

    def _show_help(self) -> None:
        self.output.delete("1.0", self.tk.END)
        self.output.insert(
            self.tk.END,
            "這個工具只找出「內容完全相同」而且超過 1MB 的聲音與影片。\n"
            "jpg、png 等影像檔不會搜尋。1MB 與更小的影音檔也不會列入。\n"
            "檔名不一樣也沒有關係。\n\n"
            "步驟：\n"
            "1. 選擇資料夾，按「開始掃描」。\n"
            "2. 程式會把每一組的完整路徑寫進文字檔，並標成聲音或影片。\n"
            "3. 確認報告後，再按「刪除重複檔，保留一份」。\n"
            "   每一組會留下一個，其餘預設移到資源回收桶，還可以還原。\n\n"
            "影片若很大，只有開頭相同的檔案才會把整份內容算完，掃描會久一點。\n",
        )

    def choose_folder(self) -> None:
        selected = self.filedialog.askdirectory(title="選擇要掃描的資料夾")
        if selected:
            self.folder_var.set(selected)

    def selected_strategy(self) -> str:
        text = self.keep_box.get()
        strategy = text.split("—", 1)[0].strip()
        if strategy not in KEEP_STRATEGIES:
            return "oldest"
        return strategy

    def refresh_view(self) -> None:
        """保留方式改變後，畫面上的路徑和已匯出的文字檔一起更新。"""
        if not self.result:
            return
        strategy = self.selected_strategy()
        text = render_report(self.result, strategy)
        self.output.delete("1.0", self.tk.END)
        self.output.insert(self.tk.END, text)
        if self.report_file:
            write_text(self.report_file, text)
        removals = iter_removals(self.result.groups, strategy)
        if removals:
            if self.delete_list_file is None and self.report_file is not None:
                self.delete_list_file = self.report_file.with_name(
                    timestamp_name("建議刪除的路徑", self.result.finished_at)
                )
            if self.delete_list_file:
                write_text(self.delete_list_file, "\n".join(str(path) for path in removals) + "\n")
        elif self.delete_list_file:
            try:
                self.delete_list_file.unlink()
            except OSError:
                pass
            self.delete_list_file = None
        self.status_var.set(f"已依新的保留方式更新清單。{STRATEGY_LABELS[strategy]}")

    def set_busy(self, busy: bool) -> None:
        state = self.tk.DISABLED if busy else self.tk.NORMAL
        self.scan_button.configure(state=state)
        has_result = self.result is not None
        self.export_button.configure(state=self.tk.NORMAL if has_result and not busy else self.tk.DISABLED)
        can_delete = bool(self.result and self.result.groups) and not busy
        self.delete_button.configure(state=self.tk.NORMAL if can_delete else self.tk.DISABLED)

    def start_scan(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        folder = self.folder_var.get().strip().strip('"')
        root = Path(folder).expanduser() if folder else None
        if root is None or not root.exists() or not root.is_dir():
            self.messagebox.showerror("找不到資料夾", "請先選擇一個存在的資料夾。")
            return
        strategy = self.selected_strategy()
        self.result = None
        self.set_busy(True)
        self.status_var.set("正在掃描，請稍候。這一步只會讀取檔案，不會刪除。")
        self.output.delete("1.0", self.tk.END)
        self.output.insert(self.tk.END, f"開始掃描：{root.absolute()}\n")

        def work() -> None:
            try:
                result = find_duplicate_images(
                    root,
                    on_progress=lambda message: self.events.put(("progress", message)),
                )
                report, delete_list = export_result(result, strategy)
                self.events.put(("scanned", result, report, delete_list, strategy))
            except Exception as error:  # noqa: BLE001 - 顯示給使用者，避免視窗無反應
                self.events.put(("error", str(error)))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def start_delete(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        if not self.result or not self.result.groups:
            self.messagebox.showinfo("沒有重複檔", "目前沒有可刪除的重複影音檔。")
            return
        strategy = self.selected_strategy()
        permanent = bool(self.permanent_var.get())
        removals = iter_removals(self.result.groups, strategy)
        if not removals:
            self.messagebox.showinfo("沒有重複檔", "目前沒有可刪除的重複影音檔。")
            return
        action = "永久刪除" if permanent else "移到資源回收桶"
        warning = "永久刪除後無法還原。" if permanent else "之後還可以從資源回收桶還原。"
        agreed = self.messagebox.askyesno(
            "確認刪除重複檔",
            f"將{action} {len(removals)} 個重複檔。\n"
            f"{STRATEGY_LABELS[strategy]}\n"
            f"{warning}\n\n"
            "要保留的那個檔案不會被刪。確定要繼續嗎？",
        )
        if not agreed:
            return
        result = self.result
        self.set_busy(True)

        def work() -> None:
            try:
                delete_result = delete_duplicates(
                    result,
                    strategy,
                    permanent=permanent,
                    on_progress=lambda message: self.events.put(("progress", message)),
                )
                log_path = default_output_dir() / timestamp_name("刪除紀錄")
                write_text(log_path, render_delete_log(result, delete_result, strategy))
                self.events.put(("deleted", delete_result, log_path, strategy))
            except Exception as error:  # noqa: BLE001
                self.events.put(("error", str(error)))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def save_report_as(self) -> None:
        if not self.result:
            return
        selected = self.filedialog.asksaveasfilename(
            title="儲存重複影音報告",
            defaultextension=".txt",
            initialfile="重複影音報告.txt",
            filetypes=[("文字檔", "*.txt"), ("所有檔案", "*.*")],
        )
        if not selected:
            return
        path = write_text(Path(selected), render_report(self.result, self.selected_strategy()))
        self.status_var.set(f"已另存報告：{path}")

    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "progress":
                    self.status_var.set(event[1])
                elif kind == "scanned":
                    _kind, result, report, delete_list, strategy = event
                    self.result = result
                    self.report_file = report
                    self.delete_list_file = delete_list
                    text = render_report(result, strategy)
                    self.output.delete("1.0", self.tk.END)
                    self.output.insert(self.tk.END, text)
                    extra = f"\n待刪路徑：{delete_list}" if delete_list else ""
                    self.status_var.set(
                        f"掃描完成。重複群組 {len(result.groups)} 組。報告：{report}{extra}"
                    )
                    self.set_busy(False)
                elif kind == "deleted":
                    _kind, delete_result, log_path, _strategy = event
                    action = "永久刪除" if delete_result.mode == "permanent" else "移到資源回收桶"
                    self.output.insert(self.tk.END, "\n" + render_delete_log(self.result, delete_result, self.selected_strategy()))
                    self.output.see(self.tk.END)
                    self.status_var.set(
                        f"已{action} {len(delete_result.deleted)} 個，失敗 {len(delete_result.failed)} 個。紀錄：{log_path}"
                    )
                    self.set_busy(False)
                    self.messagebox.showinfo(
                        "刪除完成",
                        f"已{action} {len(delete_result.deleted)} 個重複檔。\n"
                        f"失敗 {len(delete_result.failed)} 個。\n\n"
                        f"紀錄已儲存：\n{log_path}",
                    )
                elif kind == "error":
                    self.set_busy(False)
                    self.status_var.set("發生錯誤。")
                    self.messagebox.showerror("發生錯誤", event[1])
        except queue.Empty:
            pass
        self.root.after(120, self._poll)

    def run(self) -> None:
        self.root.mainloop()


def launch_gui() -> int:
    try:
        DuplicateApp().run()
    except Exception as error:  # noqa: BLE001
        print(f"無法開啟視窗：{error}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    extensions = parse_extensions(args.ext)

    if args.folder:
        return run_cli(args.folder, args.export, args.keep, args.delete, args.yes, args.permanent, extensions)

    if args.console:
        folder = input("請輸入要掃描的資料夾完整路徑：").strip()
        return run_cli(folder, args.export, args.keep, args.delete, args.yes, args.permanent, extensions)

    return launch_gui()


if __name__ == "__main__":
    raise SystemExit(main())
