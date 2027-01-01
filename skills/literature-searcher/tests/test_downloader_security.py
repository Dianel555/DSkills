from __future__ import annotations

import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_DIR))

from literature_searcher.downloader import (
    Downloader,
    _open_public_https,
    _resolve_public_https_target,
)


def _address_info(address: str) -> tuple:
    if ":" in address:
        return (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 443, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))


class DownloaderSecurityTests(unittest.TestCase):
    def test_rejects_non_https_userinfo_and_nonstandard_ports(self) -> None:
        urls = (
            "http://publisher.example/paper.pdf",
            "file:///tmp/paper.pdf",
            "https://researcher@publisher.example/paper.pdf",
            "https://publisher.example:8443/paper.pdf",
        )

        with mock.patch(
            "literature_searcher.downloader.socket.getaddrinfo"
        ) as getaddrinfo:
            for url in urls:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    _resolve_public_https_target(url)

        getaddrinfo.assert_not_called()

    def test_rejects_private_special_and_mixed_dns_answers(self) -> None:
        unsafe_answers = (
            ("127.0.0.1",),
            ("10.0.0.8",),
            ("169.254.169.254",),
            ("224.0.0.1",),
            ("0.0.0.0",),
            ("192.0.2.10",),
            ("::1",),
            ("fc00::1",),
            ("fe80::1",),
            ("93.184.216.34", "10.0.0.8"),
        )

        for answers in unsafe_answers:
            with self.subTest(answers=answers), mock.patch(
                "literature_searcher.downloader.socket.getaddrinfo",
                return_value=[_address_info(address) for address in answers],
            ), self.assertRaises(ValueError):
                _resolve_public_https_target(
                    "https://publisher.example/paper.pdf"
                )

    def test_revalidates_redirect_before_second_connection(self) -> None:
        redirect_response = mock.Mock(
            status=302,
            reason="Found",
            headers={"Location": "https://127.0.0.1/internal"},
        )
        redirect_response.getheader.return_value = "https://127.0.0.1/internal"
        first_connection = mock.Mock()
        first_connection.getresponse.return_value = redirect_response

        def resolve(hostname: str, port: int, type: int) -> list:
            address = "93.184.216.34" if hostname == "publisher.example" else "127.0.0.1"
            return [_address_info(address)]

        with (
            mock.patch(
                "literature_searcher.downloader.socket.getaddrinfo",
                side_effect=resolve,
            ),
            mock.patch(
                "literature_searcher.downloader._PinnedHTTPSConnection",
                return_value=first_connection,
            ) as connection,
            self.assertRaises(ValueError),
        ):
            with _open_public_https(
                "https://publisher.example/start.pdf",
                timeout=30,
            ):
                self.fail("unsafe redirect unexpectedly opened")

        connection.assert_called_once()

    def test_public_pdf_redirect_preserves_download_without_identity_header(self) -> None:
        redirect_response = mock.Mock(status=302, reason="Found", headers={})
        redirect_response.getheader.return_value = "/paper.pdf"
        pdf_response = mock.Mock(
            status=200,
            reason="OK",
            headers={"Content-Type": "application/pdf"},
        )
        pdf_response.read1.side_effect = [b"%PDF" + (b"x" * 1000), b""]

        first_connection = mock.Mock()
        first_connection.getresponse.return_value = redirect_response
        second_connection = mock.Mock()
        second_connection.getresponse.return_value = pdf_response

        with (
            mock.patch(
                "literature_searcher.downloader.socket.getaddrinfo",
                return_value=[_address_info("93.184.216.34")],
            ),
            mock.patch(
                "literature_searcher.downloader._PinnedHTTPSConnection",
                side_effect=[first_connection, second_connection],
            ),
            tempfile.TemporaryDirectory() as temporary_directory,
        ):
            result = Downloader._download_with_url(
                "https://publisher.example/start.pdf",
                Path(temporary_directory),
                "paper",
                email="researcher@example.com",
            )

            self.assertTrue(result[0])
            self.assertEqual(Path(result[1]).read_bytes(), b"%PDF" + (b"x" * 1000))

        self.assertEqual(first_connection.request.call_args.args[:2], ("GET", "/start.pdf"))
        self.assertEqual(second_connection.request.call_args.args[:2], ("GET", "/paper.pdf"))
        for connection in (first_connection, second_connection):
            headers = connection.request.call_args.kwargs["headers"]
            self.assertEqual(headers, {"User-Agent": "LiteratureSearcher/1.0"})
            self.assertNotIn("From", headers)


if __name__ == "__main__":
    unittest.main()
