"""Atomic persistence for the credential format used by the pinned SDK."""

import json
import os
import stat
import tempfile
import time
from pathlib import Path


def is_link_or_reparse_point(path: Path) -> bool:
    """Inspect the directory entry without following symlinks or Windows junctions."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def save_auth_data(api) -> None:
    """SDK instance hook. Publish a complete private file or keep the old one."""
    path = Path(api.auth_data_path)
    for target in (path.parent, path):
        if is_link_or_reparse_point(target):
            raise PermissionError("认证路径不能是链接或重解析点")
    if not path.parent.is_dir() or (path.exists() and not path.is_file()):
        raise PermissionError("认证路径类型异常")

    saved_at = int(time.time() * 1000)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".auth-", suffix=".tmp", delete=False,
        ) as output:
            temporary = Path(output.name)
            output_path_data = {**api.auth_data, "saveTime": saved_at}
            json.dump(output_path_data, output, indent=2, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, path)
        api.auth_data["saveTime"] = saved_at
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
