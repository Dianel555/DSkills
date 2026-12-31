"""
PDF下载器: Unpaywall + scihub-cli
"""

import contextlib
import http.client
import ipaddress
import json
import shutil
import socket
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Iterator, NamedTuple, Optional, Tuple

from . import (
    UNPAYWALL_URL, USER_AGENT, LITERATURE_EMAIL, UVX_FALLBACK_CMD,
    generate_random_email, unique_path, safe_filename,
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


class Downloader:
    """PDF 下载器（Unpaywall + scihub-cli）。"""

    @staticmethod
    def _download_with_url(url: str, outdir: Path, filename_base: str,
                           timeout: int = 60, email: str = None) -> Tuple[bool, Optional[str], Optional[str]]:
        """直接从URL下载PDF"""
        try:
            # Keep ``email`` in the private API for compatibility, but never
            # disclose contact identity to metadata-selected publisher hosts.
            with _open_public_https(url, timeout) as resp:
                content_type = resp.headers.get("Content-Type", "")
                if "pdf" not in content_type.lower() and "octet-stream" not in content_type.lower():
                    return False, url, f"非PDF: {content_type}"

                data = resp.read()
                if len(data) < 1000 or data[:4] != b"%PDF":
                    return False, url, "内容不是有效PDF"

                outdir.mkdir(parents=True, exist_ok=True)
                target = unique_path(outdir / f"{filename_base}.pdf")
                with open(target, "wb") as f:
                    f.write(data)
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
            if best.read_bytes()[:4] != b"%PDF":
                return False, None, "无效PDF"

            outdir.mkdir(parents=True, exist_ok=True)
            target = unique_path(outdir / f"{filename_base}.pdf")
            shutil.copy2(best, target)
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
