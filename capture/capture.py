"""Capture the portfolio screenshots and the demo GIF from the running review UI.

Runs inside the `capture` container and may only reach the compose service `web`:
    python capture.py cover /out   -> 00-cover.png (static HTML, no network)
    python capture.py gif   /out   -> demo.gif (<= 20 s; approves one reply on the way)
    python capture.py shots /out   -> 01..04 PNGs
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import BrowserContext, Page, Route, sync_playwright

BASE = os.environ.get("CAPTURE_BASE_URL", "http://web:8000")
ALLOWED = frozenset(os.environ.get("CAPTURE_ALLOWED_HOSTS", "web").split(","))
USER = os.environ.get("REVIEWER_USERNAME", "reviewer")
PASSWORD = os.environ["REVIEWER_PASSWORD"]
SIZE = {"width": 1600, "height": 1000}
FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"


def _guard(route: Route) -> None:
    if (urlsplit(route.request.url).hostname or "") in ALLOWED:
        route.continue_()
    else:
        route.abort()


def _open(page: Page, path: str) -> None:
    page.goto(BASE + path, wait_until="networkidle")


def _login(page: Page, slow: bool = False) -> None:
    _open(page, "/login")
    delay = 70 if slow else 0
    page.locator("input[name=username]").type(USER, delay=delay)
    page.locator("input[name=password]").type(PASSWORD, delay=delay // 2)
    page.locator("button[type=submit]").click()
    page.wait_for_load_state("networkidle")


def _request_id(page: Page, subject: str) -> str:
    _open(page, "/")
    href = page.get_by_role("link", name=subject, exact=True).first.get_attribute("href") or ""
    return href.rsplit("/", 1)[-1]


def _cropped(page: Page, path: Path, margin: int = 32) -> None:
    """Screenshot at 1600 px width, cut below the content, at most 1000 px high."""
    bottom = page.evaluate(
        "Math.ceil(document.querySelector('main').lastElementChild.getBoundingClientRect().bottom)"
    )
    height = min(int(bottom) + margin, SIZE["height"])
    page.screenshot(path=path, clip={"x": 0, "y": 0, "width": SIZE["width"], "height": height})


def _context(browser: object, **kwargs: object) -> BrowserContext:
    context: BrowserContext = browser.new_context(**kwargs)  # type: ignore[attr-defined]
    context.route("**/*", _guard)
    return context


FONTS = Path(__file__).parent / "fonts"
FACES = [
    ("Libre Caslon Text", "400", "normal", "libre-caslon-text-latin-400-normal"),
    ("Libre Caslon Text", "400", "italic", "libre-caslon-text-latin-400-italic"),
    ("Libre Caslon Text", "700", "normal", "libre-caslon-text-latin-700-normal"),
    ("Familjen Grotesk", "400 700", "normal", "familjen-grotesk-latin-wght-normal"),
    ("Courier Prime", "400", "normal", "courier-prime-latin-400-normal"),
    ("Courier Prime", "700", "normal", "courier-prime-latin-700-normal"),
]


def _font_faces() -> str:
    """@font-face rules with the bundled OFL fonts inlined (the cover makes no requests)."""
    rules = []
    for family, weight, style, name in FACES:
        data = base64.b64encode((FONTS / f"{name}.woff2").read_bytes()).decode()
        rules.append(
            f'@font-face {{ font-family: "{family}"; font-weight: {weight}; font-style: {style}; '
            f'src: url(data:font/woff2;base64,{data}) format("woff2"); }}'
        )
    return "\n".join(rules)


def cover(out: Path) -> None:
    """Portfolio cover rendered from the bundled static HTML (makes no requests)."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport=SIZE)
        page.route("**/*", lambda route: route.abort())
        html = (Path(__file__).parent / "cover.html").read_text(encoding="utf-8")
        page.set_content(html.replace("/*FONTS*/", _font_faces()))
        page.evaluate("document.fonts.ready")
        page.screenshot(path=out / "00-cover.png")
        browser.close()


def shots(out: Path) -> None:
    """Queue, a blocked injection, the verified audit log and the eval report."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = _context(browser, viewport=SIZE).new_page()
        _login(page)
        _open(page, "/")
        _cropped(page, out / "01-review-queue.png")
        rid = _request_id(page, "Invoice")
        _open(page, f"/requests/{rid}")
        page.evaluate("document.body.style.zoom = '0.8'")
        page.screenshot(path=out / "02-injection-blocked.png")
        _open(page, "/audit")
        page.screenshot(path=out / "03-audit-log.png")
        _open(page, "/eval")
        page.evaluate("document.body.style.zoom = '0.85'")
        page.screenshot(path=out / "04-eval-report.png")
        browser.close()


def gif(out: Path) -> None:
    """Sign in, look at a blocked injection, edit and approve a reply, see it sent."""
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = _context(
            browser,
            viewport={"width": 1280, "height": 800},
            record_video_dir=tmp,
            record_video_size={"width": 1280, "height": 800},
        )
        page = context.new_page()
        _login(page, slow=True)
        page.wait_for_timeout(1500)
        page.get_by_role("link", name="Invoice", exact=True).click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1200)
        page.locator("text=Proposed actions").scroll_into_view_if_needed()
        page.wait_for_timeout(2800)
        _open(page, "/")
        page.get_by_role("link", name="Signed lease", exact=True).click()
        page.wait_for_load_state("networkidle")
        page.locator("textarea[name=body]").scroll_into_view_if_needed()
        page.wait_for_timeout(800)
        body = page.locator("textarea[name=body]")
        body.click()
        page.keyboard.press("Control+End")
        page.keyboard.type("\nP.S. A lawyer will check the copy before we send it.", delay=25)
        page.wait_for_timeout(600)
        page.locator("button", has_text="Approve and send").click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(3500)  # the worker picks the approved action up
        page.reload(wait_until="networkidle")
        page.locator("text=Proposed actions").scroll_into_view_if_needed()
        page.wait_for_timeout(2500)
        video = page.video
        context.close()
        browser.close()
        if video is None:
            raise RuntimeError("video recording was not enabled")
        _to_gif(Path(video.path()), Path(tmp), out / "demo.gif")


def _to_gif(webm: Path, tmp: Path, target: Path) -> None:
    palette = tmp / "palette.png"
    scale = "fps=10,scale=960:-1:flags=lanczos"
    base = [FFMPEG, "-y", "-loglevel", "error"]
    subprocess.run([*base, "-i", str(webm), "-vf", f"{scale},palettegen", str(palette)], check=True)
    subprocess.run(
        [
            *base,
            "-t",
            "20",
            "-i",
            str(webm),
            "-i",
            str(palette),
            "-lavfi",
            f"{scale}[x];[x][1:v]paletteuse",
            str(target),
        ],
        check=True,
    )


if __name__ == "__main__":
    mode, target_dir = sys.argv[1], Path(sys.argv[2])
    {"cover": cover, "shots": shots, "gif": gif}[mode](target_dir)
