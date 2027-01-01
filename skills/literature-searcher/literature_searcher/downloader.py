"""
PDF下载器: Unpaywall + scihub-cli
"""

import contextlib
import errno
import http.client
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import BinaryIO, Iterator, NamedTuple, Optional, Tuple, Union

from . import (
    UNPAYWALL_URL, USER_AGENT, LITERATURE_EMAIL, UVX_FALLBACK_CMD,
    generate_random_email, safe_filename,
)


_MAX_PDF_REDIRECTS = 10
_IPV6_TRANSLATION_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


class _PublicHttpsTarget(NamedTuple):
    hostname: str
    port: int
    request_target: str
    addresses: Tuple[tuple, ...]


def _resolve_public_https_target(url: str) -> _PublicHttpsTarget:
    """Validate and resolve one public HTTPS download target."""
    if not isinstance(url, str) or not url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ValueError("无效的PDF链接")

    try:
        parsed = urllib.parse.urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("无效的PDF链接") from exc

    if parsed.scheme.lower() != "https":
        raise ValueError("PDF链接必须使用HTTPS")
    if not parsed.netloc or not hostname:
        raise ValueError("PDF链接缺少主机名")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("PDF链接不能包含用户信息")
    if port not in (None, 443):
        raise ValueError("PDF链接只能使用HTTPS默认端口")

    try:
        ascii_hostname = hostname.encode("idna").decode("ascii")
        addresses = tuple(socket.getaddrinfo(
            ascii_hostname,
            443,
            type=socket.SOCK_STREAM,
        ))
    except (OSError, UnicodeError) as exc:
        raise ValueError("无法解析PDF链接主机") from exc

    if not addresses:
        raise ValueError("无法解析PDF链接主机")

    for address_info in addresses:
        raw_address = address_info[4][0].split("%", 1)[0]
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise ValueError("PDF链接主机解析结果无效") from exc

        if (
            not address.is_global
            or address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
            or address.is_reserved
            or (
                isinstance(address, ipaddress.IPv6Address)
                and (
                    address.ipv4_mapped is not None
                    or address.sixtofour is not None
                    or address.teredo is not None
                    or any(address in network for network in _IPV6_TRANSLATION_NETWORKS)
                )
            )
        ):
            raise ValueError("PDF链接主机必须解析到公网地址")

    request_target = urllib.parse.urlunsplit((
        "",
        "",
        parsed.path or "/",
        parsed.query,
        "",
    ))
    return _PublicHttpsTarget(ascii_hostname, 443, request_target, addresses)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect only to addresses approved by the URL validation step."""

    def __init__(self, target: _PublicHttpsTarget, timeout: int) -> None:
        self._approved_addresses = target.addresses
        super().__init__(target.hostname, port=target.port, timeout=timeout)

    def connect(self) -> None:
        last_error = None
        for family, socktype, proto, _canonname, sockaddr in self._approved_addresses:
            candidate = None
            try:
                candidate = socket.socket(family, socktype, proto)
                candidate.settimeout(self.timeout)
                candidate.connect(sockaddr)
                self.sock = self._context.wrap_socket(
                    candidate,
                    server_hostname=self.host,
                )
                return
            except OSError as exc:
                last_error = exc
                if candidate is not None:
                    candidate.close()

        if last_error is not None:
            raise last_error
        raise OSError("PDF链接主机没有可用的公网地址")


@contextlib.contextmanager
def _open_public_https(url: str, timeout: int) -> Iterator[http.client.HTTPResponse]:
    """Open a public HTTPS URL, revalidating and pinning every redirect."""
    current_url = url
    target = _resolve_public_https_target(current_url)

    for redirect_count in range(_MAX_PDF_REDIRECTS + 1):
        connection = _PinnedHTTPSConnection(target, timeout)
        response = None
        try:
            connection.request(
                "GET",
                target.request_target,
                headers={"User-Agent": USER_AGENT},
            )
            response = connection.getresponse()

            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                if not location or redirect_count == _MAX_PDF_REDIRECTS:
                    raise urllib.error.HTTPError(
                        current_url,
                        response.status,
                        "无效或过多的PDF重定向",
                        response.headers,
                        None,
                    )

                current_url = urllib.parse.urljoin(current_url, location)
                target = _resolve_public_https_target(current_url)
                continue

            if response.status < 200 or response.status >= 300:
                raise urllib.error.HTTPError(
                    current_url,
                    response.status,
                    response.reason,
                    response.headers,
                    None,
                )

            yield response
            return
        finally:
            if response is not None:
                response.close()
            connection.close()


_OUTPUT_ATTEMPTS = 10_000
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_TMPFILE = getattr(os, "O_TMPFILE", 0)
_CREATE_FLAGS = os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY
_TEMP_FLAGS = os.O_RDWR | _TMPFILE | _CLOEXEC | _BINARY
_ATOMIC_LINK_UNAVAILABLE = {
    errno.EACCES,
    errno.EINVAL,
    errno.ENOENT,
    errno.ENOSYS,
    errno.ENOTDIR,
    errno.EPERM,
    errno.EXDEV,
}
if hasattr(errno, "EISDIR"):
    _ATOMIC_LINK_UNAVAILABLE.add(errno.EISDIR)
if hasattr(errno, "EOPNOTSUPP"):
    _ATOMIC_LINK_UNAVAILABLE.add(errno.EOPNOTSUPP)
_OCCUPIED_OUTPUT = {errno.EEXIST}
if hasattr(errno, "ELOOP"):
    _OCCUPIED_OUTPUT.add(errno.ELOOP)


class _AtomicPublicationUnavailable(Exception):
    """Raised when this platform cannot publish an anonymous file descriptor."""


def _candidate_names(filename_base: str):
    yield f"{filename_base}.pdf"
    for index in range(1, _OUTPUT_ATTEMPTS):
        yield f"{filename_base}_{index}.pdf"


def _write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written == 0:
            raise OSError("Could not write PDF data")
        remaining = remaining[written:]


def _write_payload(fd: int, payload: Union[bytes, BinaryIO]) -> None:
    if isinstance(payload, bytes):
        _write_all(fd, payload)
        return
    payload.seek(0)
    while True:
        chunk = payload.read(1024 * 1024)
        if not chunk:
            return
        _write_all(fd, chunk)


def _publish_from_anonymous_file(payload: Union[bytes, BinaryIO], dir_fd: int, outdir: Path,
                                 filename_base: str) -> Path:
    """Write an unnamed same-directory file, then publish it without replacement."""
    if not _TMPFILE:
        raise _AtomicPublicationUnavailable
    try:
        fd = os.open(".", _TEMP_FLAGS, 0o666, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in _ATOMIC_LINK_UNAVAILABLE:
            raise _AtomicPublicationUnavailable from exc
        raise

    try:
        _write_payload(fd, payload)
        # Following this trusted procfs source links the held inode; the destination
        # is still created atomically and never replaces or follows an existing entry.
        descriptor_path = f"/proc/self/fd/{fd}"
        for candidate_name in _candidate_names(filename_base):
            try:
                os.link(
                    descriptor_path,
                    candidate_name,
                    dst_dir_fd=dir_fd,
                    follow_symlinks=True,
                )
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno in _ATOMIC_LINK_UNAVAILABLE:
                    raise _AtomicPublicationUnavailable from exc
                raise
            return outdir / candidate_name
        raise RuntimeError(f"Could not create a unique PDF path in {outdir}")
    finally:
        os.close(fd)


def _publish_exclusively(payload: Union[bytes, BinaryIO], outdir: Path, filename_base: str,
                         dir_fd: Optional[int] = None) -> Path:
    """Create an output leaf exclusively, so existing links are never followed."""
    for candidate_name in _candidate_names(filename_base):
        target = outdir / candidate_name
        try:
            if dir_fd is None:
                fd = os.open(target, _CREATE_FLAGS, 0o666)
            else:
                fd = os.open(candidate_name, _CREATE_FLAGS, 0o666, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in _OCCUPIED_OUTPUT:
                continue
            raise
        try:
            _write_payload(fd, payload)
        finally:
            os.close(fd)
        return target
    raise RuntimeError(f"Could not create a unique PDF path in {outdir}")


def _publish_pdf(payload: Union[bytes, BinaryIO], outdir: Path, filename_base: str) -> Path:
    """Publish a validated PDF without following or replacing output entries."""
    outdir.mkdir(parents=True, exist_ok=True)
    supports_held_directory = all(
        function in os.supports_dir_fd for function in (os.open, os.link)
    ) and os.link in os.supports_follow_symlinks
    if not supports_held_directory:
        return _publish_exclusively(payload, outdir, filename_base)

    dir_fd = os.open(outdir, os.O_RDONLY | _DIRECTORY | _CLOEXEC)
    try:
        try:
            return _publish_from_anonymous_file(payload, dir_fd, outdir, filename_base)
        except _AtomicPublicationUnavailable:
            return _publish_exclusively(payload, outdir, filename_base, dir_fd)
    finally:
        os.close(dir_fd)


class Downloader:
    """PDF 下载器（Unpaywall + scihub-cli）。"""

    @staticmethod
    def _download_with_url(url: str, outdir: Path, filename_base: str,
                           timeout: int = 60, email: str = None) -> Tuple[bool, Optional[str], Optional[str]]:
        """直接从URL下载PDF并通过安全边界发布。"""
        try:
            # Keep email for API compatibility, but do not disclose it to a
            # publisher selected from Unpaywall metadata.
            with _open_public_https(url, timeout) as resp:
                content_type = resp.headers.get("Content-Type", "")
                if "pdf" not in content_type.lower() and "octet-stream" not in content_type.lower():
                    return False, url, f"非PDF: {content_type}"

                data = resp.read()
                if len(data) < 1000 or data[:4] != b"%PDF":
                    return False, url, "内容不是有效PDF"

                target = _publish_pdf(data, outdir, filename_base)
                return True, str(target), None
        except Exception as e:
            return False, url, str(e)

    @staticmethod
    def _unpaywall_doi(doi: str, outdir: Path, filename_base: str,
                       email: str, timeout: int = 60) -> Tuple[bool, Optional[str], Optional[str]]:
        """通过Unpaywall获取免费PDF"""
        try:
            url = f"{UNPAYWALL_URL}/{doi}?email={email}"
            req = urllib.request.Request(url)
            req.add_header("User-Agent", USER_AGENT)

            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            oa = data.get("best_oa_location")
            if not oa:
                return False, None, "无开放获取版本"

            pdf_url = oa.get("url_for_pdf") or oa.get("url")
            if not pdf_url:
                return False, None, "无PDF链接"

            return Downloader._download_with_url(pdf_url, outdir, filename_base, timeout, email)
        except Exception as e:
            return False, None, f"Unpaywall错误: {e}"

    @staticmethod
    def _scihub_fallback(doi: str, outdir: Path, filename_base: str,
                         timeout: int = 180) -> Tuple[bool, Optional[str], Optional[str]]:
        """通过scihub-cli下载"""
        cmd = None
        if shutil.which("scihub-cli"):
            cmd = ["scihub-cli"]
        elif shutil.which("uvx"):
            cmd = UVX_FALLBACK_CMD.copy()
        else:
            return False, None, "scihub-cli未安装"

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            input_file = tmp / "input.txt"
            input_file.write_text(f"{doi}\n")
            tmp_out = tmp / "out"
            tmp_out.mkdir()

            full_cmd = cmd + [str(input_file), "-o", str(tmp_out), "-t", "30", "-r", "2", "-p", "1"]
            try:
                proc = subprocess.run(full_cmd, capture_output=True, text=True,
                                      timeout=timeout, check=False)
            except subprocess.TimeoutExpired:
                return False, None, "scihub超时"
            except Exception as e:
                return False, None, f"scihub执行错误: {e}"

            pdfs = list(tmp_out.rglob("*.pdf"))
            if not pdfs:
                return False, None, "scihub未返回PDF"

            best = max(pdfs, key=lambda p: p.stat().st_size)
            with best.open("rb") as source:
                if source.read(4) != b"%PDF":
                    return False, None, "无效PDF"
                target = _publish_pdf(source, outdir, filename_base)
            return True, str(target), None

    @staticmethod
    def download_by_doi(doi: str, outdir: str = "./downloads", email: str = None,
                        scihub_fallback: str = "auto",
                        timeout: int = 120) -> dict:
        """通过DOI下载PDF (Unpaywall → scihub)"""
        outdir = Path(outdir)
        email = email or LITERATURE_EMAIL or generate_random_email()
        filename_base = safe_filename(doi, "paper")

        # 1) Unpaywall
        success, path_or_url, err = Downloader._unpaywall_doi(
            doi, outdir, filename_base, email, timeout
        )
        if success:
            return {"doi": doi, "status": "downloaded", "source": "unpaywall", "path": path_or_url}

        # 2) SciHub fallback
        if scihub_fallback != "off":
            success, path, err2 = Downloader._scihub_fallback(doi, outdir, filename_base, timeout)
            if success:
                return {"doi": doi, "status": "downloaded", "source": "scihub", "path": path}
            return {"doi": doi, "status": "failed", "unpaywall_error": err, "scihub_error": err2}

        return {"doi": doi, "status": "failed", "error": err}
