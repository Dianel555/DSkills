from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_DIR))

from literature_searcher.downloader import MAX_PDF_RESPONSE_BYTES, Downloader


class _Response:
    def __init__(self, body: bytes, *, declared_size: int | None = None) -> None:
        self.body = body
        self.offset = 0
        self.read_calls = 0
        self.headers = {"Content-Type": "application/pdf"}
        if declared_size is not None:
            self.headers["Content-Length"] = str(declared_size)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int) -> bytes:
        self.read_calls += 1
        chunk = self.body[self.offset : self.offset + size]
        self.offset += len(chunk)
        return chunk


class DownloaderResponseLimitTests(unittest.TestCase):
    def test_declared_oversized_pdf_is_rejected_before_read(self) -> None:
        response = _Response(b"", declared_size=MAX_PDF_RESPONSE_BYTES + 1)
        with tempfile.TemporaryDirectory() as temporary_directory, mock.patch(
            "literature_searcher.downloader.urllib.request.urlopen", return_value=response
        ):
            result = Downloader._download_with_url(
                "https://publisher.invalid/paper.pdf", Path(temporary_directory), "paper"
            )

        self.assertFalse(result[0])
        self.assertIn("byte limit", result[2])
        self.assertEqual(response.read_calls, 0)

    def test_chunked_oversized_pdf_is_rejected_without_length(self) -> None:
        response = _Response(b"%PDF" + (b"x" * 20))
        with tempfile.TemporaryDirectory() as temporary_directory, mock.patch(
            "literature_searcher.downloader.urllib.request.urlopen", return_value=response
        ), mock.patch("literature_searcher.downloader.MAX_PDF_RESPONSE_BYTES", 8):
            result = Downloader._download_with_url(
                "https://publisher.invalid/paper.pdf", Path(temporary_directory), "paper"
            )

        self.assertFalse(result[0])
        self.assertIn("byte limit", result[2])

    def test_valid_pdf_is_streamed_to_final_path(self) -> None:
        body = b"%PDF" + (b"document" * 200)
        response = _Response(body, declared_size=len(body))
        with tempfile.TemporaryDirectory() as temporary_directory, mock.patch(
            "literature_searcher.downloader.urllib.request.urlopen", return_value=response
        ):
            result = Downloader._download_with_url(
                "https://publisher.invalid/paper.pdf", Path(temporary_directory), "paper"
            )
            saved = Path(result[1]).read_bytes()

        self.assertTrue(result[0])
        self.assertEqual(saved, body)

    def test_trickle_pdf_exceeding_deadline_is_removed(self) -> None:
        response = _Response(b"%PDF" + (b"x" * 2000))
        with tempfile.TemporaryDirectory() as temporary_directory, mock.patch(
            "literature_searcher.downloader.urllib.request.urlopen", return_value=response
        ), mock.patch(
            "literature_searcher.downloader.time.monotonic", side_effect=[0.0, 0.0, 2.0]
        ):
            outdir = Path(temporary_directory)
            result = Downloader._download_with_url(
                "https://publisher.invalid/paper.pdf", outdir, "paper", timeout=1
            )
            retained_files = list(outdir.iterdir())

        self.assertFalse(result[0])
        self.assertIn("deadline", result[2])
        self.assertEqual(retained_files, [])


if __name__ == "__main__":
    unittest.main()
