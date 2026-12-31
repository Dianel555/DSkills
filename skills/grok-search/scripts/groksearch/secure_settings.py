"""No-follow access to a project's Claude settings file.

The repository containing ``.claude`` may be untrusted.  All path components below
the caller-selected project root are therefore opened without following links, and
writes are published from an exclusive temporary file beside ``settings.json``.
"""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import stat
import sys
from contextlib import suppress
from pathlib import Path

_SETTINGS_DIR = ".claude"
_SETTINGS_FILE = "settings.json"
_TEMP_ATTEMPTS = 8

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_GENERIC_DELETE = 0x00010000
_SYNCHRONIZE = 0x00100000
_FILE_LIST_DIRECTORY = 0x00000001
_FILE_READ_ATTRIBUTES = 0x00000080
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_FILE_SHARE_ALL = _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE
_OPEN_EXISTING = 3
_CREATE_NEW = 1
_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_ALREADY_EXISTS = 183
_INVALID_HANDLE = 0xFFFFFFFFFFFFFFFF


class UnsafeSettingsPathError(OSError):
    """A project settings path could not be used without crossing its boundary."""


if sys.platform == "win32":  # pragma: no cover - definitions are loaded only on Windows
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFinalPathNameByHandleW.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    _kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _kernel32.GetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
    _kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.SetFileInformationByHandle.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    _kernel32.SetFileInformationByHandle.restype = wintypes.BOOL

    class _ByHandleFileInformation(ctypes.Structure):  # noqa: N801 - Windows structure name
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _FileRenameInfo(ctypes.Structure):  # noqa: N801 - Windows structure name
        _fields_ = [
            ("ReplaceIfExists", wintypes.BOOL),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    def _win_final_path(handle: int) -> str:
        needed = _kernel32.GetFinalPathNameByHandleW(handle, None, 0, 0)
        if needed == 0:
            raise UnsafeSettingsPathError(f"cannot resolve settings handle: WinError {ctypes.get_last_error()}")
        buf = ctypes.create_unicode_buffer(needed + 1)
        if _kernel32.GetFinalPathNameByHandleW(handle, buf, needed + 1, 0) == 0:
            raise UnsafeSettingsPathError(f"cannot resolve settings handle: WinError {ctypes.get_last_error()}")
        return buf.value

    def _win_native_path(path: str) -> str:
        if path.startswith("\\\\?\\UNC\\"):
            path = "\\\\" + path[len("\\\\?\\UNC\\") :]
        elif path.startswith("\\\\?\\"):
            path = path[len("\\\\?\\") :]
        return os.path.normpath(path)

    def _win_normalize(path: str) -> str:
        return os.path.normcase(_win_native_path(path))

    def _win_info(handle: int, path: Path) -> _ByHandleFileInformation:
        info = _ByHandleFileInformation()
        if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise UnsafeSettingsPathError(f"cannot inspect {path}: WinError {ctypes.get_last_error()}")
        return info

    def _win_rename_by_handle(handle: int, destination: Path) -> None:
        raw = str(destination).encode("utf-16-le")
        buf = ctypes.create_string_buffer(ctypes.sizeof(_FileRenameInfo) + len(raw))
        info = _FileRenameInfo.from_buffer(buf)
        info.ReplaceIfExists = True
        info.FileNameLength = len(raw)
        ctypes.memmove(ctypes.byref(info, _FileRenameInfo.FileName.offset), raw, len(raw))
        if not _kernel32.SetFileInformationByHandle(handle, 3, buf, ctypes.sizeof(buf)):
            raise UnsafeSettingsPathError(
                f"cannot publish {destination}: WinError {ctypes.get_last_error()}"
            )


def _temporary_name() -> str:
    return f".{_SETTINGS_FILE}.{os.getpid()}.{secrets.token_hex(8)}.tmp"


class ProjectSettingsFile:
    """Read and atomically replace ``.claude/settings.json`` below one project root."""

    def __init__(self, root: Path):
        try:
            self.root = Path(root).resolve(strict=True)
        except OSError as exc:
            raise UnsafeSettingsPathError(f"cannot open project root {root}: {exc}") from exc

        self._root_fd = -1
        self._settings_dir_fd = -1
        self._root_handle = -1
        self._settings_dir_handle = -1
        self._windows_root_path: Path | None = None
        self._windows_settings_dir: Path | None = None
        self._existing_mode: int | None = None

        if sys.platform == "win32":
            self._open_root_windows()
        else:
            self._open_root_posix()

    def _open_root_posix(self) -> None:
        if not _O_NOFOLLOW or not _O_DIRECTORY:
            raise UnsafeSettingsPathError("this platform cannot open project settings without following links")
        try:
            self._root_fd = os.open(
                self.root,
                os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
            )
            if not stat.S_ISDIR(os.fstat(self._root_fd).st_mode):
                raise UnsafeSettingsPathError(f"project root is not a directory: {self.root}")
        except OSError as exc:
            self.close()
            if isinstance(exc, UnsafeSettingsPathError):
                raise
            raise UnsafeSettingsPathError(f"cannot safely open project root {self.root}: {exc}") from exc

    def _open_settings_dir_posix(self, *, create: bool) -> int | None:
        if self._settings_dir_fd >= 0:
            return self._settings_dir_fd
        flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
        try:
            self._settings_dir_fd = os.open(_SETTINGS_DIR, flags, dir_fd=self._root_fd)
        except FileNotFoundError:
            if not create:
                return None
            try:
                os.mkdir(_SETTINGS_DIR, 0o777, dir_fd=self._root_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise UnsafeSettingsPathError(f"cannot safely create {self.root / _SETTINGS_DIR}: {exc}") from exc
            try:
                self._settings_dir_fd = os.open(_SETTINGS_DIR, flags, dir_fd=self._root_fd)
            except OSError as exc:
                raise UnsafeSettingsPathError(f"refusing unsafe settings directory: {exc}") from exc
        except OSError as exc:
            raise UnsafeSettingsPathError(f"refusing unsafe settings directory: {exc}") from exc
        return self._settings_dir_fd

    def _open_root_windows(self) -> None:
        handle = _kernel32.CreateFileW(
            str(self.root),
            _FILE_LIST_DIRECTORY,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
        if not handle or handle == _INVALID_HANDLE:
            raise UnsafeSettingsPathError(
                f"cannot safely open project root {self.root}: WinError {ctypes.get_last_error()}"
            )
        self._root_handle = handle
        try:
            info = _win_info(handle, self.root)
            if not info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
                raise UnsafeSettingsPathError(f"project root is not a directory: {self.root}")
            self._windows_root_path = Path(_win_native_path(_win_final_path(handle)))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _windows_contains(parent: Path, child: str) -> bool:
        parent_key = _win_normalize(str(parent))
        child_key = _win_normalize(child)
        return child_key == parent_key or child_key.startswith(parent_key + os.sep)

    def _open_settings_dir_windows(self, *, create: bool) -> int | None:
        if self._settings_dir_handle >= 0:
            return self._settings_dir_handle
        if self._windows_root_path is None:
            raise UnsafeSettingsPathError("project root handle is unavailable")
        path = self._windows_root_path / _SETTINGS_DIR

        def open_directory() -> int:
            return _kernel32.CreateFileW(
                str(path),
                _FILE_LIST_DIRECTORY,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )

        handle = open_directory()
        if not handle or handle == _INVALID_HANDLE:
            error = ctypes.get_last_error()
            if error not in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND) or not create:
                if error in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                    return None
                raise UnsafeSettingsPathError(f"refusing unsafe settings directory: WinError {error}")
            try:
                os.mkdir(path, 0o777)
            except FileExistsError:
                pass
            except OSError as exc:
                raise UnsafeSettingsPathError(f"cannot safely create {path}: {exc}") from exc
            handle = open_directory()
            if not handle or handle == _INVALID_HANDLE:
                raise UnsafeSettingsPathError(
                    f"refusing unsafe settings directory: WinError {ctypes.get_last_error()}"
                )

        self._settings_dir_handle = handle
        try:
            info = _win_info(handle, path)
            if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise UnsafeSettingsPathError(f"refusing reparse-point settings directory: {path}")
            if not info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
                raise UnsafeSettingsPathError(f"settings path is not a directory: {path}")
            final_path = _win_final_path(handle)
            if not self._windows_contains(self._windows_root_path, final_path):
                raise UnsafeSettingsPathError(f"settings directory resolves outside project root: {path}")
            self._windows_settings_dir = Path(_win_native_path(final_path))
        except BaseException:
            _kernel32.CloseHandle(handle)
            self._settings_dir_handle = -1
            raise
        return self._settings_dir_handle

    def load(self) -> tuple[bool, object]:
        """Return ``(exists, parsed_json)`` without following either settings component."""
        if sys.platform == "win32":
            return self._load_windows()
        return self._load_posix()

    def _load_posix(self) -> tuple[bool, object]:
        directory_fd = self._open_settings_dir_posix(create=False)
        if directory_fd is None:
            return False, None
        try:
            fd = os.open(
                _SETTINGS_FILE,
                os.O_RDONLY | _O_NONBLOCK | _O_NOFOLLOW | _O_CLOEXEC,
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            return False, None
        except OSError as exc:
            raise UnsafeSettingsPathError(f"refusing unsafe settings file: {exc}") from exc
        try:
            file_stat = os.fstat(fd)
            if not stat.S_ISREG(file_stat.st_mode):
                raise UnsafeSettingsPathError("refusing settings.json because it is not a regular file")
            self._existing_mode = stat.S_IMODE(file_stat.st_mode)
            with os.fdopen(fd, encoding="utf-8") as handle:
                fd = -1
                return True, json.load(handle)
        finally:
            if fd >= 0:
                os.close(fd)

    def _load_windows(self) -> tuple[bool, object]:
        if self._open_settings_dir_windows(create=False) is None:
            return False, None
        if self._windows_settings_dir is None:
            raise UnsafeSettingsPathError("settings directory handle is unavailable")
        path = self._windows_settings_dir / _SETTINGS_FILE
        handle = _kernel32.CreateFileW(
            str(path),
            _GENERIC_READ,
            _FILE_SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if not handle or handle == _INVALID_HANDLE:
            error = ctypes.get_last_error()
            if error in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                return False, None
            raise UnsafeSettingsPathError(f"refusing unsafe settings file: WinError {error}")
        fd = -1
        try:
            info = _win_info(handle, path)
            if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise UnsafeSettingsPathError(f"refusing reparse-point settings file: {path}")
            if info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
                raise UnsafeSettingsPathError(f"settings path is not a file: {path}")
            if not self._windows_contains(self._windows_settings_dir, _win_final_path(handle)):
                raise UnsafeSettingsPathError(f"settings file resolves outside settings directory: {path}")
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            handle = -1
            with os.fdopen(fd, encoding="utf-8") as file_handle:
                fd = -1
                return True, json.load(file_handle)
        finally:
            if fd >= 0:
                os.close(fd)
            elif handle >= 0:
                _kernel32.CloseHandle(handle)

    def write(self, value: object) -> None:
        """Serialize first, then atomically publish inside the verified directory."""
        payload = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
        if sys.platform == "win32":
            self._write_windows(payload)
        else:
            self._write_posix(payload)

    def _write_posix(self, payload: bytes) -> None:
        directory_fd = self._open_settings_dir_posix(create=True)
        if directory_fd is None:
            raise UnsafeSettingsPathError("settings directory could not be created")
        for _ in range(_TEMP_ATTEMPTS):
            temporary = _temporary_name()
            try:
                fd = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
                    0o666,
                    dir_fd=directory_fd,
                )
            except FileExistsError:
                continue
            except OSError as exc:
                raise UnsafeSettingsPathError(f"cannot safely create settings temporary: {exc}") from exc

            published = False
            try:
                if self._existing_mode is not None:
                    os.fchmod(fd, self._existing_mode)
                with os.fdopen(fd, "wb") as handle:
                    fd = -1
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(
                    temporary,
                    _SETTINGS_FILE,
                    src_dir_fd=directory_fd,
                    dst_dir_fd=directory_fd,
                )
                published = True
            except OSError as exc:
                raise UnsafeSettingsPathError(f"cannot safely publish settings file: {exc}") from exc
            finally:
                if fd >= 0:
                    os.close(fd)
                if not published:
                    with suppress(OSError):
                        os.unlink(temporary, dir_fd=directory_fd)
            return
        raise UnsafeSettingsPathError("cannot create a unique settings temporary file")

    def _refuse_windows_destination_reparse(self, path: Path) -> None:
        handle = _kernel32.CreateFileW(
            str(path),
            _FILE_READ_ATTRIBUTES,
            _FILE_SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if not handle or handle == _INVALID_HANDLE:
            error = ctypes.get_last_error()
            if error in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                return
            raise UnsafeSettingsPathError(f"cannot inspect settings destination: WinError {error}")
        try:
            info = _win_info(handle, path)
            if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise UnsafeSettingsPathError(f"refusing reparse-point settings file: {path}")
            if info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
                raise UnsafeSettingsPathError(f"settings path is not a file: {path}")
            if self._windows_settings_dir is None or not self._windows_contains(
                self._windows_settings_dir, _win_final_path(handle)
            ):
                raise UnsafeSettingsPathError(f"settings destination resolves outside its directory: {path}")
        finally:
            _kernel32.CloseHandle(handle)

    def _write_windows(self, payload: bytes) -> None:
        if self._open_settings_dir_windows(create=True) is None or self._windows_settings_dir is None:
            raise UnsafeSettingsPathError("settings directory could not be created")
        destination = self._windows_settings_dir / _SETTINGS_FILE
        self._refuse_windows_destination_reparse(destination)
        for _ in range(_TEMP_ATTEMPTS):
            temporary = self._windows_settings_dir / _temporary_name()
            handle = _kernel32.CreateFileW(
                str(temporary),
                _GENERIC_WRITE | _GENERIC_DELETE | _SYNCHRONIZE,
                _FILE_SHARE_ALL,
                None,
                _CREATE_NEW,
                _FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if not handle or handle == _INVALID_HANDLE:
                error = ctypes.get_last_error()
                if error == _ERROR_ALREADY_EXISTS:
                    continue
                raise UnsafeSettingsPathError(f"cannot safely create settings temporary: WinError {error}")

            fd = -1
            published = False
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
                handle = -1
                remaining = memoryview(payload)
                while remaining:
                    remaining = remaining[os.write(fd, remaining) :]
                os.fsync(fd)
                _win_rename_by_handle(msvcrt.get_osfhandle(fd), destination)
                published = True
            finally:
                if fd >= 0:
                    os.close(fd)
                elif handle >= 0:
                    _kernel32.CloseHandle(handle)
                if not published:
                    with suppress(OSError):
                        os.unlink(temporary)
            return
        raise UnsafeSettingsPathError("cannot create a unique settings temporary file")

    def close(self) -> None:
        if self._settings_dir_fd >= 0:
            fd, self._settings_dir_fd = self._settings_dir_fd, -1
            os.close(fd)
        if self._root_fd >= 0:
            fd, self._root_fd = self._root_fd, -1
            os.close(fd)
        if sys.platform == "win32":
            if self._settings_dir_handle >= 0:
                handle, self._settings_dir_handle = self._settings_dir_handle, -1
                _kernel32.CloseHandle(handle)
            if self._root_handle >= 0:
                handle, self._root_handle = self._root_handle, -1
                _kernel32.CloseHandle(handle)

    def __enter__(self) -> ProjectSettingsFile:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
