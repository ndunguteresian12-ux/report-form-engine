"""Lighter pages for weak networks.

Swaps the in-browser Tailwind compiler for the ready-built static/elimu.css.
(Render already compresses replies.) OFF unless LIGHT_PAGES=on. Rebuild the CSS after adding new
class names:
  npx @tailwindcss/cli@4.3.5 -i tailwind.input.css -o static/elimu.css --minify
"""
import hashlib
import logging
import os
from pathlib import Path

from fastapi.responses import Response

CDN_TAG = b'<script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script>'
CSS_FILE = Path(__file__).parent / "static" / "elimu.css"


def install_light_pages(app):
    if os.getenv("LIGHT_PAGES", "").strip().lower() != "on":
        return
    if not CSS_FILE.is_file():  # never leave pages unstyled
        logging.getLogger(__name__).warning("LIGHT_PAGES is on but static/elimu.css is missing; not applied.")
        return
    version = hashlib.sha256(CSS_FILE.read_bytes()).hexdigest()[:10]
    link = f'<link rel="stylesheet" href="/static/elimu.css?v={version}">'.encode()

    async def swap(request, call_next):
        response = await call_next(request)
        if ("text/html" not in response.headers.get("content-type", "")
                or "attachment" in response.headers.get("content-disposition", "").lower()):
            return response
        body = b"".join([chunk async for chunk in response.body_iterator]).replace(CDN_TAG, link)
        new = Response(body, status_code=response.status_code)
        new.raw_headers = [h for h in response.raw_headers if h[0].lower() != b"content-length"] + [
            (b"content-length", str(len(body)).encode())]
        return new

    app.middleware("http")(swap)
