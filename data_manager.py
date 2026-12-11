# -*- coding: utf-8 -*-
import json
import os
import shutil
import stat
import tempfile
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Dict, Any

from astrbot.api import logger

from ._auth_storage import is_link_or_reparse_point

_CORRUPT_STATE_BACKUP_LIMIT = 5
_FILE_COMPARE_CHUNK_SIZE = 64 * 1024

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
    BASE_PATH = Path(get_astrbot_data_path())
except ImportError:
    BASE_PATH = Path.cwd() / "data"


class MiHomeDataManager:
    def __init__(self, plugin_name: str):
        self.data_dir = BASE_PATH / "plugin_data" / plugin_name
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._harden_path(self.data_dir, 0o700, "插件数据目录")
        self.auth_path = self.data_dir / "auth.json"
        self.state_path = self.data_dir / "state.json"
        self._state_lock = threading.RLock()
        self._state_corrupt = False
        self._state_cache: tuple[tuple[int, ...], Dict[str, Any]] | None = None
        self.auth_storage_is_secure()

    @staticmethod
    def _harden_path(path: Path, mode: int, label: str) -> bool:
        try:
            if is_link_or_reparse_point(path):
                logger.error(f"[MiHome] {label}不能是链接或重解析点")
                return False
            path.chmod(mode)
            if os.name != "nt":
                actual_mode = stat.S_IMODE(path.stat().st_mode)
                if actual_mode & 0o077:
                    logger.error(f"[MiHome] {label}权限加固未生效")
                    return False
            return True
        except Exception as e:
            logger.error(f"[MiHome] {label}权限加固失败: {e}")
            return False

    def get_auth_path(self) -> str:
        return str(self.auth_path)

    def auth_exists(self) -> bool:
        return (
            self.auth_path.exists()
            or is_link_or_reparse_point(self.auth_path)
        )

    def harden_auth_file(self) -> bool:
        if (
            is_link_or_reparse_point(self.auth_path)
            or not self.auth_path.exists()
            or not self.auth_path.is_file()
        ):
            logger.error("[MiHome] 登录凭证文件缺失或类型异常")
            return False
        return self._harden_path(self.auth_path, 0o600, "登录凭证文件")

    def auth_storage_is_secure(self) -> bool:
        if not self._harden_path(self.data_dir, 0o700, "插件数据目录"):
            return False
        try:
            if is_link_or_reparse_point(self.auth_path):
                logger.error("[MiHome] 登录凭证路径不能是链接或重解析点")
                return False
            if self.auth_path.exists():
                return self.harden_auth_file()
        except OSError as exc:
            logger.error(f"[MiHome] 登录凭证路径无法访问: {type(exc).__name__}")
            return False
        return True

    def clear_auth_file(self) -> bool:
        try:
            if self.auth_exists():
                self.auth_path.unlink(missing_ok=True)
            return True
        except Exception as e:
            logger.error(f"[MiHome] 登录凭证移除失败: {type(e).__name__}")
            return False

    def clear_state_backups(self) -> bool:
        """显式登出时清理可能包含旧账号设备信息的备份与临时文件。"""

        with self._state_lock:
            ok = True
            patterns = (
                f"{self.state_path.name}.corrupt-*",
                ".state-*.tmp",
                ".auth-*.tmp",
            )
            for pattern in patterns:
                for backup_path in self.data_dir.glob(pattern):
                    if backup_path.parent != self.data_dir:
                        ok = False
                        continue
                    try:
                        backup_path.unlink()
                    except Exception as exc:
                        logger.error(
                            "[MiHome] 旧账号状态文件清理失败: "
                            f"{type(exc).__name__}"
                        )
                        ok = False
            return ok

    def _state_storage_is_linked(self) -> bool:
        return is_link_or_reparse_point(self.data_dir) or is_link_or_reparse_point(
            self.state_path,
        )

    @staticmethod
    def _state_signature(info: os.stat_result) -> tuple[int, ...]:
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)

    def load_state(self) -> Dict[str, Any]:
        with self._state_lock:
            try:
                if self._state_storage_is_linked():
                    logger.error("[MiHome] 状态文件不能是链接或重解析点")
                    self._state_cache = None
                    self._state_corrupt = False
                    return {}
                signature = self._state_signature(self.state_path.stat())
                cached = getattr(self, "_state_cache", None)
                if cached is not None and cached[0] == signature:
                    return deepcopy(cached[1])
                with self.state_path.open("r", encoding="utf-8") as f:
                    signature = self._state_signature(os.fstat(f.fileno()))
                    state = json.load(f)
                if not isinstance(state, dict):
                    raise ValueError("状态文件根节点必须是对象")
                self._state_corrupt = False
                self._state_cache = (signature, deepcopy(state))
                return state
            except FileNotFoundError:
                self._state_cache = None
                self._state_corrupt = False
                return {}
            except Exception as e:
                logger.debug(f"[MiHome] 状态文件读取忽略: {type(e).__name__}")
                self._state_cache = None
                self._state_corrupt = True
                return {}

    def _state_backup_paths(self) -> list[Path]:
        prefix = f"{self.state_path.name}.corrupt-"
        return sorted(
            (
                path
                for path in self.data_dir.glob(f"{prefix}*")
                if path.parent == self.data_dir
            ),
            key=lambda path: self._state_backup_order(path, prefix),
        )

    @staticmethod
    def _state_backup_order(path: Path, prefix: str) -> tuple[int, str]:
        try:
            timestamp = int(path.name.removeprefix(prefix))
        except ValueError:
            try:
                timestamp = path.stat().st_mtime_ns
            except OSError:
                timestamp = 0
        return timestamp, path.name

    @staticmethod
    def _files_have_same_content(first: Path, second: Path) -> bool:
        if (
            is_link_or_reparse_point(first)
            or is_link_or_reparse_point(second)
        ):
            return False
        try:
            if (
                not first.is_file()
                or not second.is_file()
                or first.stat().st_size != second.stat().st_size
            ):
                return False
            with first.open("rb") as first_file, second.open("rb") as second_file:
                while True:
                    first_chunk = first_file.read(_FILE_COMPARE_CHUNK_SIZE)
                    second_chunk = second_file.read(_FILE_COMPARE_CHUNK_SIZE)
                    if first_chunk != second_chunk:
                        return False
                    if not first_chunk:
                        return True
        except OSError:
            return False

    @staticmethod
    def _remove_state_backup(path: Path) -> bool:
        try:
            path.unlink()
            return True
        except OSError as exc:
            logger.error(
                "[MiHome] 损坏状态备份清理失败: "
                f"{type(exc).__name__}"
            )
            return False

    def _prune_state_backups(self, preserve: Path | None = None) -> None:
        backups = self._state_backup_paths()
        excess = len(backups) - _CORRUPT_STATE_BACKUP_LIMIT
        if excess <= 0:
            return
        for backup_path in backups:
            if excess <= 0:
                break
            if preserve is not None and backup_path == preserve:
                continue
            if self._remove_state_backup(backup_path):
                excess -= 1

    def _backup_corrupt_state(self) -> None:
        if self._state_storage_is_linked():
            raise PermissionError("状态文件不能是链接或重解析点")
        self._prune_state_backups()
        backups = self._state_backup_paths()
        matching_backups = [
            path
            for path in backups
            if self._files_have_same_content(self.state_path, path)
        ]
        if matching_backups:
            preserved_backup = matching_backups[-1]
            for duplicate_path in matching_backups[:-1]:
                self._remove_state_backup(duplicate_path)
            if not self._harden_path(
                preserved_backup,
                0o600,
                "损坏状态备份",
            ):
                raise PermissionError("损坏状态备份权限加固失败")
            self._prune_state_backups(preserve=preserved_backup)
            return

        backup_path = self.state_path.with_name(
            f"{self.state_path.name}.corrupt-{time.time_ns()}"
        )
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self.data_dir, prefix=".state-", suffix=".tmp", delete=False,
            ) as backup_file:
                temp_path = Path(backup_file.name)
                if not self._harden_path(temp_path, 0o600, "损坏状态备份"):
                    raise PermissionError("损坏状态备份权限加固失败")
                with self.state_path.open("rb") as state_file:
                    shutil.copyfileobj(state_file, backup_file)
            os.replace(temp_path, backup_path)
            temp_path = None
        finally:
            if temp_path is not None:
                self._remove_state_backup(temp_path)
        self._prune_state_backups(preserve=backup_path)

    def save_state(self, state: Dict[str, Any]) -> bool:
        with self._state_lock:
            temp_path = None
            try:
                if self._state_storage_is_linked():
                    raise PermissionError("状态文件不能是链接或重解析点")
                if self._state_corrupt and self.state_path.exists():
                    self._backup_corrupt_state()

                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.data_dir,
                    prefix=".state-",
                    suffix=".tmp",
                    delete=False,
                ) as f:
                    temp_path = Path(f.name)
                    json.dump(state, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                if not self._harden_path(
                    temp_path,
                    0o600,
                    "临时状态文件",
                ):
                    raise PermissionError("临时状态文件权限加固失败")
                os.replace(temp_path, self.state_path)
                temp_path = None
                self._state_cache = None
                self._state_corrupt = False
                if not self._harden_path(self.state_path, 0o600, "状态文件"):
                    return False
                return True
            except Exception as e:
                logger.error(f"[MiHome] 状态保存失败: {e}")
                return False
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except Exception:
                        pass

    def update_state(self, **kwargs) -> bool:
        with self._state_lock:
            state = self.load_state()
            if (
                not self._state_corrupt
                and all(
                    key in state and state[key] == value
                    for key, value in kwargs.items()
                )
            ):
                return True
            state.update(kwargs)
            return self.save_state(state)

    def compare_and_update_state(
        self,
        expected_state: Dict[str, Any],
        **kwargs,
    ) -> tuple[str, Dict[str, Any]]:
        """仅在状态未变化时强制合并保存，并返回保存后的实际快照。"""

        with self._state_lock:
            current_state = self.load_state()
            if current_state != expected_state:
                return "changed", current_state

            target_state = dict(current_state)
            target_state.update(kwargs)
            saved = self.save_state(target_state)
            observed_state = self.load_state()
            return ("saved" if saved else "failed"), observed_state
