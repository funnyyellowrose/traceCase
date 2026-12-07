"""Bounded PDF parsing subprocess. No settings, keys or model imports."""

import io
import json
import resource
import sys


def main():
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    try:
        from pypdf import PdfReader

        data = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024 or not data.startswith(b"%PDF-"):
            raise ValueError()
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 50:
            raise ValueError()
        pages, length = [], 0
        for number, page in enumerate(reader.pages, 1):
            text = page.extract_text() or ""
            length += len(text)
            if length > 120_000:
                raise ValueError()
            pages.append({"page": number, "text": text})
        print(json.dumps(pages))
    except Exception:
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
