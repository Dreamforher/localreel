import os
import stat
from pathlib import Path

from fastapi import HTTPException

BASELINE_PLAYABLE_EXTS = frozenset({".mp4", ".webm", ".mov"})
EXTENDED_MEDIA_EXTS = frozenset({".mkv", ".m4v"})
SCANNABLE_MEDIA_EXTS = BASELINE_PLAYABLE_EXTS | EXTENDED_MEDIA_EXTS
MEDIA = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".m4v": "video/x-m4v",
}


def identity(path: Path) -> str:
    return stat_identity(path.stat())


def stat_identity(stat: os.stat_result) -> str:
    if not stat.st_ino or not stat.st_dev:
        raise HTTPException(409, "无法确认存储身份")
    return f"{stat.st_dev:x}/{stat.st_ino:x}"


INVALID_CHARS = set('<>:"/\\|?*')


def component(value: str) -> str:
    if (not value or value.startswith(".") or value.endswith((" ", ".")) or
            any(ch in INVALID_CHARS or ord(ch) < 32 for ch in value) or os.path.isreserved(value)):
        raise HTTPException(400, "名称无效或为 Windows 保留名")
    return value


def reject_link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise HTTPException(400, "路径含链接或目录联接")


def checked(root, relative="", *, trash=False, configured=True, staging=False):
    if configured and not root["is_configured"]:
        raise HTTPException(409, "根目录已移除")
    base = Path(root["path"])
    reject_link(base)
    if not base.is_dir() or base.resolve() != base or identity(base) != root["storage_identity"]:
        raise HTTPException(409, "原目录离线或存储身份已改变")
    target = base
    for index, part in enumerate(relative.split("/") if relative else ()):
        if index or not ((trash and part == ".trash") or (staging and part == ".rasbora-uploads")):
            component(part)
        target /= part
        reject_link(target)
    if not target.resolve().is_relative_to(base):
        raise HTTPException(400, "超出根目录")
    return target
