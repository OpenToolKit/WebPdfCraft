#!/usr/bin/env python3
"""End-to-end smoke test for a built PdfCraft PWA bundle.

Checks user-visible outcomes without relying on upstream internal debug hooks:
  0. Static contract: required files, <head> offline-lock / splash markup order,
     manifest JSON, icons, HTTP MIME types, SRI hashes (including register script),
     CORE_ASSETS 200 + application/wasm MIME, and non-empty/non-zero MODEL_HASHES
     matching dist/models/*.onnx under a realistic /WebPdfCraft/ subpath.
  1. First boot of plain /WebPdfCraft/ (no ?control): splash dismissal without
     retry UI, #pdfcraft canvas sized and covering viewport, non-flat painted UI,
     pill reaches "Online", and OCR models finish warming in cache.
  2. Opening a saturated magenta PDF via documented ?file= URL renders magenta
     pixels on screen after the download completes.
  3. Full offline reload (Playwright offline + server kill switch): clean boot,
     pill shows "Offline" with offline description, cached OCR models pass SHA-256,
     and dragging/dropping a saturated green PDF renders green pixels offline.
  4. Offline-only mode (back online, verified via local cross-origin probe server):
     positive control proves all 7 vectors reach servers before lock, warm & cold
     (post-SW-eviction) & post-reload locked phases produce 0 server hits while
     cached OCR models still verify, hard-reload bypass shows "Reload to lock",
     unlocking + reloading restores all probes, and pill drag persists without
     toggling.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html.parser
import http.server
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

MOUNT_PREFIX = "/WebPdfCraft/"

REQUIRED_FILES = (
    "index.html",
    "manifest.webmanifest",
    "sw.js",
    "build-info.json",
)

SRI_ALGORITHMS = {
    "sha256": hashlib.sha256,
    "sha384": hashlib.sha384,
    "sha512": hashlib.sha512,
}

# All network vectors exercised in Stage 4, partitioned by which server receives them.
APP_PROBE_VECTORS = ("same_get", "same_post")
CROSS_ORIGIN_PROBE_VECTORS = ("fetch", "img", "ws", "sse", "beacon")


def make_solid_color_pdf(rgb: tuple[float, float, float]) -> bytes:
    """Build a valid 1-page Letter PDF filled with a saturated solid RGB color."""
    r, g, b = rgb
    stream_body = f"{r:g} {g:g} {b:g} rg 0 0 612 792 re f\n".encode("ascii")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n"
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R >>\n"
            b"endobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(stream_body)} >>\nstream\n".encode("ascii")
            + stream_body
            + b"endstream\nendobj\n"
        ),
    ]

    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    buf.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


class HtmlValidator(html.parser.HTMLParser):
    """Collect SRI pairs, manifest link, register script, offline-lock order, and splash placement."""

    def __init__(self, expected_register_script: str) -> None:
        super().__init__()
        self.expected_register_script = expected_register_script
        self.items: list[tuple[str, str]] = []
        self.has_manifest = False
        self.has_register_script = False
        self._in_head = False
        self._in_body = False
        self._tag_index = 0
        self.charset_order: int | None = None
        self.offline_lock_order: int | None = None
        self.first_module_order: int | None = None
        self.splash_in_body_count = 0
        self.splash_total_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._tag_index += 1
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "head":
            self._in_head = True
        elif t == "body":
            self._in_body = True
        if t == "meta" and self._in_head and "charset" in attr_map and self.charset_order is None:
            self.charset_order = self._tag_index
        if attr_map.get("id") == "pdfcraft-splash":
            self.splash_total_count += 1
            if self._in_body:
                self.splash_in_body_count += 1
        if t == "link":
            if attr_map.get("rel") == "manifest" and attr_map.get("href") == "./manifest.webmanifest":
                self.has_manifest = True
            if attr_map.get("href") and attr_map.get("integrity"):
                self.items.append((attr_map["href"], attr_map["integrity"]))
        elif t == "script":
            if self._in_head and attr_map.get("id") == "pdfcraft-offline-lock" and self.offline_lock_order is None:
                self.offline_lock_order = self._tag_index
            if attr_map.get("type") == "module" and self.first_module_order is None:
                self.first_module_order = self._tag_index
            if attr_map.get("src") == self.expected_register_script:
                self.has_register_script = True
            if attr_map.get("src") and attr_map.get("integrity"):
                self.items.append((attr_map["src"], attr_map["integrity"]))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "head":
            self._in_head = False
        elif t == "body":
            self._in_body = False


class AppServer(http.server.ThreadingHTTPServer):
    """Hardened static server mounted only under /WebPdfCraft/ with request log and kill switch."""

    allow_reuse_address = True

    def __init__(self, dist_dir: Path, test_pdf: bytes) -> None:
        self.dist_root = dist_dir.resolve()
        self.test_pdf = test_pdf
        self._lock = threading.Lock()
        self._offline = False
        self._phase = "static"
        self._hits: list[dict[str, str]] = []
        self._pdf_completed = 0
        super().__init__(("127.0.0.1", 0), _AppRequestHandler)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}{MOUNT_PREFIX}"

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def set_offline(self, enabled: bool) -> None:
        with self._lock:
            self._offline = enabled

    def is_offline(self) -> bool:
        with self._lock:
            return self._offline

    def set_phase(self, phase: str) -> None:
        with self._lock:
            self._phase = phase

    def record_hit(self, method: str, raw_path: str) -> bool:
        with self._lock:
            self._hits.append({"method": method, "path": raw_path, "phase": self._phase})
            return self._offline

    def mark_pdf_completed(self) -> None:
        with self._lock:
            self._pdf_completed += 1

    def pdf_completed_count(self) -> int:
        with self._lock:
            return self._pdf_completed

    def hits_snapshot(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._hits)


class _AppRequestHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".wasm": "application/wasm",
        ".webmanifest": "application/manifest+json",
        ".js": "text/javascript",
        ".pdf": "application/pdf",
    }

    server: AppServer

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(self.server_dir(args[2])), **kwargs)

    @staticmethod
    def server_dir(server: AppServer) -> Path:
        return server.dist_root

    def list_directory(self, path):
        self.send_error(403, "Directory listing disabled")
        return None

    def _check_kill_switch(self, method: str) -> bool:
        if self.server.record_hit(method, self.path):
            # Kill switch: close socket immediately without any HTTP response.
            self.close_connection = True
            return True
        return False

    def _strip_mount(self) -> str | None:
        path_only = self.path.split("?", 1)[0]
        if not path_only.startswith(MOUNT_PREFIX):
            return None
        return path_only[len(MOUNT_PREFIX) :]

    def translate_path(self, path: str) -> str:
        rel = path.split("?", 1)[0]
        if rel.startswith(MOUNT_PREFIX):
            rel = "/" + rel[len(MOUNT_PREFIX) :]
        return super().translate_path(rel)

    def send_head(self):
        rel = self._strip_mount()
        if rel is None:
            self.send_error(404, "Not found outside mount prefix")
            return None
        local_path = Path(self.translate_path(self.path))
        root_resolved = self.server.dist_root
        try:
            cur = local_path
            while True:
                if cur.is_symlink():
                    self.send_error(403, "Symlinks disabled")
                    return None
                if cur == root_resolved or cur == cur.parent:
                    break
                cur = cur.parent
            resolved = local_path.resolve()
            if resolved != root_resolved and root_resolved not in resolved.parents:
                self.send_error(403, "Path outside dist directory")
                return None
        except OSError:
            self.send_error(404, "Not found")
            return None
        return super().send_head()

    def do_GET(self):
        if self._check_kill_switch("GET"):
            return
        rel = self._strip_mount()
        if rel is None:
            self.send_error(404, "Not found outside mount prefix")
            return
        if rel == "__smoke_test.pdf":
            data = self.server.test_pdf
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
            self.server.mark_pdf_completed()
            return
        if rel == "__probe":
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        super().do_GET()

    def do_HEAD(self):
        if self._check_kill_switch("HEAD"):
            return
        if self._strip_mount() is None:
            self.send_error(404, "Not found outside mount prefix")
            return
        super().do_HEAD()

    def do_POST(self):
        if self._check_kill_switch("POST"):
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > 0:
            self.rfile.read(min(length, 65536))
        rel = self._strip_mount()
        if rel == "__probe":
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        self.send_error(404, "Not found")

    def log_message(self, format, *args):
        pass


class ProbeServer(http.server.ThreadingHTTPServer):
    """Cross-origin loopback probe server that records every HTTP/WebSocket hit."""

    allow_reuse_address = True

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: list[dict[str, str]] = []
        super().__init__(("127.0.0.1", 0), _ProbeRequestHandler)

    @property
    def host_port(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"

    @property
    def origin(self) -> str:
        return f"http://{self.host_port}"

    @property
    def ws_origin(self) -> str:
        return f"ws://{self.host_port}"

    def record_hit(self, method: str, raw_path: str, upgrade: str) -> None:
        with self._lock:
            self._hits.append({"method": method, "path": raw_path, "upgrade": upgrade})

    def hits_snapshot(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._hits)


class _ProbeRequestHandler(http.server.BaseHTTPRequestHandler):
    server: ProbeServer

    def _send_cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Cache-Control", "no-store")

    def do_OPTIONS(self):
        self.server.record_hit("OPTIONS", self.path, "")
        self.send_response(204)
        self._send_cors()
        self.end_headers()

    def do_GET(self):
        upgrade = (self.headers.get("Upgrade") or "").lower()
        self.server.record_hit("GET", self.path, upgrade)
        path_only = self.path.split("?", 1)[0]
        if upgrade == "websocket" or path_only == "/ws":
            self.send_response(400)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        if path_only == "/sse":
            self.send_response(200)
            self._send_cors()
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": ok\n\n")
            self.wfile.flush()
            self.close_connection = True
            return
        self.send_response(204)
        self._send_cors()
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 0:
            self.rfile.read(min(length, 65536))
        self.server.record_hit("POST", self.path, "")
        self.send_response(204)
        self._send_cors()
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_servers(dist_dir: Path, test_pdf: bytes) -> tuple[AppServer, ProbeServer]:
    app_server = AppServer(dist_dir, test_pdf)
    probe_server = ProbeServer()
    threading.Thread(target=app_server.serve_forever, daemon=True).start()
    threading.Thread(target=probe_server.serve_forever, daemon=True).start()
    return app_server, probe_server


def http_get(base_url: str, rel_path: str) -> tuple[int, str, bytes]:
    cleaned = rel_path.removeprefix("./").lstrip("/")
    url = f"{base_url}{cleaned}"
    with urllib.request.urlopen(url, timeout=15) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def verify_sri(data: bytes, integrity: str, target: str) -> None:
    matched = False
    for token in integrity.split():
        if "-" not in token:
            continue
        algo, expected_b64 = token.split("-", 1)
        hasher_fn = SRI_ALGORITHMS.get(algo.lower())
        if not hasher_fn:
            continue
        actual_b64 = base64.b64encode(hasher_fn(data).digest()).decode("ascii")
        if actual_b64 == expected_b64:
            matched = True
            break
    assert matched, f"SRI mismatch for {target} (expected {integrity})"


def run_static_checks(dist_dir: Path, app_base: str) -> tuple[dict, dict[str, str]]:
    for name in REQUIRED_FILES:
        path = dist_dir / name
        if not path.is_file():
            raise AssertionError(f"Missing required file: {path}")

    build_info = json.loads((dist_dir / "build-info.json").read_text(encoding="utf-8"))
    register_script = build_info.get("register_script", "./pwa-register.js")
    reg_file = dist_dir / register_script.removeprefix("./")
    if not reg_file.is_file():
        raise AssertionError(f"Missing register script: {reg_file}")

    status, _, html_bytes = http_get(app_base, "index.html")
    assert status == 200, f"index.html returned HTTP {status}"
    collector = HtmlValidator(register_script)
    collector.feed(html_bytes.decode("utf-8"))
    assert collector.has_manifest, "manifest link missing from index.html"
    assert collector.has_register_script, f"{register_script} script missing from index.html"
    assert collector.offline_lock_order is not None, "#pdfcraft-offline-lock script missing from <head>"
    if collector.charset_order is not None:
        assert collector.charset_order < collector.offline_lock_order, (
            "<meta charset> must appear before #pdfcraft-offline-lock"
        )
    if collector.first_module_order is not None:
        assert collector.offline_lock_order < collector.first_module_order, (
            "#pdfcraft-offline-lock must appear before upstream <script type=module>"
        )
    assert collector.splash_total_count == 1 and collector.splash_in_body_count == 1, (
        f"Expected #pdfcraft-splash once inside <body>, got total={collector.splash_total_count}, "
        f"in_body={collector.splash_in_body_count}"
    )
    assert collector.items, "Expected at least one SRI integrity attribute in index.html"

    checked_register_sri = False
    for target, integrity in collector.items:
        st, _, data = http_get(app_base, target)
        assert st == 200, f"{target} returned HTTP {st}"
        verify_sri(data, integrity, target)
        if target == register_script:
            checked_register_sri = True
    assert checked_register_sri, f"{register_script} is missing an SRI integrity attribute"

    st, ct, manifest_bytes = http_get(app_base, "manifest.webmanifest")
    assert st == 200 and "manifest+json" in ct, f"manifest HTTP {st} ({ct})"
    manifest = json.loads(manifest_bytes)
    assert manifest.get("icons"), "manifest has no icons"
    for icon in manifest["icons"]:
        st_i, ct_i, _ = http_get(app_base, icon["src"])
        assert st_i == 200 and "image/png" in ct_i, f"icon {icon['src']} HTTP {st_i} ({ct_i})"

    st, ct, sw_bytes = http_get(app_base, "sw.js")
    assert st == 200 and "javascript" in ct, f"sw.js HTTP {st} ({ct})"
    sw = sw_bytes.decode("utf-8")

    m_core = re.search(r"const CORE_ASSETS = (\[.*?\]);", sw, re.S)
    assert m_core, "CORE_ASSETS missing from sw.js"
    core_assets: list[str] = json.loads(m_core.group(1))
    for asset in core_assets:
        st_a, ct_a, _ = http_get(app_base, asset)
        assert st_a == 200, f"{asset} returned HTTP {st_a}"
        if asset.endswith(".wasm"):
            assert "application/wasm" in ct_a, f"{asset} served with wrong MIME type {ct_a}"

    m_models = re.search(r"const MODEL_HASHES = (\{.*?\});", sw, re.S)
    assert m_models, "MODEL_HASHES missing from sw.js"
    model_hashes: dict[str, str] = json.loads(m_models.group(1))
    assert model_hashes, "MODEL_HASHES in sw.js is empty; expected OCR ONNX models"

    disk_models = {f"./models/{p.name}" for p in sorted((dist_dir / "models").glob("*.onnx"))}
    assert set(model_hashes.keys()) == disk_models, (
        f"MODEL_HASHES keys {sorted(model_hashes.keys())} != dist/models/*.onnx {sorted(disk_models)}"
    )
    for asset, expected_sha in model_hashes.items():
        st_m, _, m_data = http_get(app_base, asset)
        assert st_m == 200, f"{asset} returned HTTP {st_m}"
        assert len(m_data) > 0, f"Model file {asset} is empty (0 bytes)"
        actual_sha = hashlib.sha256(m_data).hexdigest()
        assert actual_sha == expected_sha, f"Model SHA-256 mismatch for {asset}"

    print(
        f"[OK] Static, MIME, SRI, and model-hash checks passed for PdfCraft v{build_info['version']} "
        f"({len(core_assets)} core, {len(model_hashes)} models) under {MOUNT_PREFIX}"
    )
    return build_info, model_hashes


def launch_browser(playwright, headless: bool):
    args = [
        "--use-gl=angle",
        "--use-angle=swiftshader",
        "--enable-webgl",
        "--enable-unsafe-swiftshader",
        "--ignore-gpu-blocklist",
    ]
    # Prefer system Chrome (preinstalled on GitHub Actions ubuntu-latest) to avoid extra downloads.
    if os.environ.get("PLAYWRIGHT_USE_BUNDLED") != "1" and (
        shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    ):
        try:
            return playwright.chromium.launch(headless=headless, channel="chrome", args=args)
        except Exception as exc:
            print(f"[INFO] System Chrome launch failed ({exc}); falling back to Playwright Chromium")
    return playwright.chromium.launch(headless=headless, args=args)


def capture_canvas_stats(page, decoder_page) -> dict:
    """Screenshot #pdfcraft with Playwright (works on WebGPU and WebGL2) and analyze pixels."""
    box = page.locator("#pdfcraft").bounding_box()
    assert box and box["width"] > 0 and box["height"] > 0, f"Invalid #pdfcraft bounding box: {box}"
    png_bytes = page.screenshot(
        clip=box,
        animations="disabled",
        caret="hide",
        style="#pdfcraft-net-wrap,#pdfcraft-pwa-toast{visibility:hidden!important}",
    )
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return decoder_page.evaluate(
        """async (encoded) => {
            const bin = atob(encoded);
            const bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
            const bmp = await createImageBitmap(new Blob([bytes], { type: 'image/png' }));
            const canvas = new OffscreenCanvas(bmp.width, bmp.height);
            const ctx = canvas.getContext('2d');
            ctx.drawImage(bmp, 0, 0);
            bmp.close();
            const { data, width, height } = ctx.getImageData(0, 0, canvas.width, canvas.height);
            const total = width * height;
            const counts = new Map();
            let magenta = 0;
            let green = 0;
            for (let i = 0; i < data.length; i += 4) {
                const r = data[i];
                const g = data[i + 1];
                const b = data[i + 2];
                if (r >= 200 && g <= 70 && b >= 200) magenta += 1;
                if (r <= 70 && g >= 200 && b <= 70) green += 1;
                const key = ((r >> 3) << 10) | ((g >> 3) << 5) | (b >> 3);
                counts.set(key, (counts.get(key) || 0) + 1);
            }
            let maxCount = 0;
            for (const c of counts.values()) {
                if (c > maxCount) maxCount = c;
            }
            return {
                width,
                height,
                total,
                distinct: counts.size,
                modalShare: total ? maxCount / total : 1,
                magentaShare: total ? magenta / total : 0,
                greenShare: total ? green / total : 0,
            };
        }""",
        b64,
    )


def wait_visual(
    page,
    decoder_page,
    predicate,
    label: str,
    timeout_ms: int = 30_000,
    allow_wiggle: bool = True,
) -> dict:
    """Poll canvas pixels until predicate matches, nudging with a gentle center hover if needed."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    last_stats: dict | None = None
    wiggles = 0
    while True:
        last_stats = capture_canvas_stats(page, decoder_page)
        if predicate(last_stats):
            if wiggles > 0:
                print(f"[INFO] Visual check '{label}' needed {wiggles} mouse wiggle(s) to repaint")
            return last_stats
        if time.monotonic() >= deadline:
            raise AssertionError(f"Visual check '{label}' timed out after {timeout_ms}ms; last stats={last_stats}")
        if allow_wiggle:
            box = page.locator("#pdfcraft").bounding_box()
            if box:
                cx = box["x"] + box["width"] / 2.0 + ((wiggles % 7) - 3) * 4
                cy = box["y"] + box["height"] / 2.0
                page.mouse.move(cx, cy)
                wiggles += 1
        page.wait_for_timeout(250)


def wait_for_app_boot(page, timeout_ms: int) -> None:
    """Verify splash exits without retry UI and #pdfcraft is topmost and sized to the viewport."""
    page.wait_for_function(
        "() => !document.getElementById('pdfcraft-splash') || Boolean(document.querySelector('.pdfcraft-splash-retry'))",
        timeout=timeout_ms,
    )
    retry_status = page.evaluate(
        """() => {
            if (!document.querySelector('.pdfcraft-splash-retry')) return null;
            const el = document.getElementById('pdfcraft-splash-status');
            return el ? el.textContent : 'startup retry shown';
        }"""
    )
    assert retry_status is None, f"App failed to start (splash retry shown): {retry_status}"

    page.wait_for_function(
        """() => {
            const canvas = document.getElementById('pdfcraft');
            if (!canvas) return false;
            const topEl = document.elementFromPoint(window.innerWidth / 2, window.innerHeight / 2);
            if (topEl !== canvas) return false;
            const dpr = window.devicePixelRatio || 1;
            const expectedW = canvas.clientWidth * dpr;
            const expectedH = canvas.clientHeight * dpr;
            return (
                canvas.clientWidth > 300 &&
                canvas.clientHeight > 150 &&
                Math.abs(canvas.width - expectedW) <= 2 &&
                Math.abs(canvas.height - expectedH) <= 2
            );
        }""",
        timeout=15_000,
    )


def get_pill_description(page) -> str:
    return page.evaluate(
        """() => {
            const pill = document.getElementById('pdfcraft-net-pill');
            if (!pill) return '';
            const id = pill.getAttribute('aria-describedby');
            const tip = id ? document.getElementById(id) : null;
            return tip ? (tip.textContent || '').trim() : '';
        }"""
    )


def verify_models_via_fetch(page, model_hashes: dict[str, str], context_label: str) -> None:
    """Fetch every OCR model from the page and verify HTTP 200, non-zero size, and SHA-256."""
    results = page.evaluate(
        """async (entries) => {
            const out = {};
            for (const [relPath, expectedSha] of entries) {
                const resp = await fetch(relPath, { cache: 'no-cache' });
                const buf = await resp.arrayBuffer();
                const digest = await crypto.subtle.digest('SHA-256', buf);
                const sha = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
                out[relPath] = {
                    status: resp.status,
                    size: buf.byteLength,
                    sha,
                    expectedSha,
                };
            }
            return out;
        }""",
        list(model_hashes.items()),
    )
    for rel_path, info in results.items():
        assert info["status"] == 200, f"[{context_label}] {rel_path} returned HTTP {info['status']}"
        assert info["size"] > 0, f"[{context_label}] {rel_path} returned 0 bytes"
        assert info["sha"] == info["expectedSha"], (
            f"[{context_label}] SHA-256 mismatch for {rel_path}: got {info['sha']}, expected {info['expectedSha']}"
        )


def dispatch_pdf_drop(page, pdf_bytes: bytes, filename: str) -> None:
    """Dispatch dragenter -> dragover -> drop with a PDF File onto the center of #pdfcraft."""
    b64 = base64.b64encode(pdf_bytes).decode("ascii")
    page.evaluate(
        """([encoded, name]) => {
            const canvas = document.getElementById('pdfcraft');
            if (!canvas) throw new Error('#pdfcraft canvas not found');
            const rect = canvas.getBoundingClientRect();
            const clientX = Math.round(rect.left + rect.width / 2);
            const clientY = Math.round(rect.top + rect.height / 2);
            const bin = atob(encoded);
            const bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
            const file = new File([bytes], name, { type: 'application/pdf' });
            const dt = new DataTransfer();
            dt.items.add(file);
            for (const type of ['dragenter', 'dragover', 'drop']) {
                const ev = new DragEvent(type, {
                    bubbles: true,
                    cancelable: true,
                    clientX,
                    clientY,
                    dataTransfer: dt,
                });
                canvas.dispatchEvent(ev);
            }
        }""",
        [b64, filename],
    )


def fire_probes(page, app_base: str, probe_server: ProbeServer, phase: str) -> None:
    """Fire all 7 network vectors tagged with ?phase=<phase> (ignoring client-side throws)."""
    page.evaluate(
        """async ([appBase, probeOrigin, probeWsOrigin, phase]) => {
            const tasks = [];
            tasks.push(
                fetch(`${appBase}__probe?phase=${phase}&v=same_get`, { cache: 'no-store' }).catch(() => {})
            );
            tasks.push(
                fetch(`${appBase}__probe?phase=${phase}&v=same_post`, {
                    method: 'POST',
                    body: 'x',
                    cache: 'no-store',
                }).catch(() => {})
            );
            tasks.push(
                fetch(`${probeOrigin}/fetch?phase=${phase}`, {
                    mode: 'no-cors',
                    cache: 'no-store',
                }).catch(() => {})
            );
            tasks.push(
                new Promise((resolve) => {
                    const img = new Image();
                    const done = () => {
                        clearTimeout(timer);
                        img.remove();
                        resolve();
                    };
                    const timer = setTimeout(done, 1000);
                    img.onload = done;
                    img.onerror = done;
                    img.src = `${probeOrigin}/img?phase=${phase}`;
                })
            );
            tasks.push(
                new Promise((resolve) => {
                    try {
                        const ws = new WebSocket(`${probeWsOrigin}/ws?phase=${phase}`);
                        const done = () => {
                            clearTimeout(timer);
                            try { ws.close(); } catch {}
                            resolve();
                        };
                        const timer = setTimeout(done, 1000);
                        ws.onopen = done;
                        ws.onerror = done;
                        ws.onclose = done;
                    } catch {
                        resolve();
                    }
                })
            );
            tasks.push(
                new Promise((resolve) => {
                    try {
                        const es = new EventSource(`${probeOrigin}/sse?phase=${phase}`);
                        const done = () => {
                            clearTimeout(timer);
                            try { es.close(); } catch {}
                            resolve();
                        };
                        const timer = setTimeout(done, 1000);
                        es.onopen = done;
                        es.onerror = done;
                    } catch {
                        resolve();
                    }
                })
            );
            try {
                if (navigator.sendBeacon) {
                    navigator.sendBeacon(`${probeOrigin}/beacon?phase=${phase}`, 'x');
                }
            } catch {
                // Expected when locked.
            }
            await Promise.allSettled(tasks);
        }""",
        [app_base, probe_server.origin, probe_server.ws_origin, phase],
    )


def _phase_query_matches(raw_path: str, phase: str) -> tuple[str, dict[str, list[str]]] | None:
    parsed = urllib.parse.urlsplit(raw_path)
    qs = urllib.parse.parse_qs(parsed.query)
    if qs.get("phase") == [phase]:
        return parsed.path, qs
    return None


def collect_phase_hits(app_server: AppServer, probe_server: ProbeServer, phase: str) -> tuple[set[str], set[str]]:
    app_vectors: set[str] = set()
    for hit in app_server.hits_snapshot():
        matched = _phase_query_matches(hit["path"], phase)
        if not matched:
            continue
        path_only, qs = matched
        if path_only == f"{MOUNT_PREFIX}__probe":
            for v in qs.get("v", []):
                app_vectors.add(v)

    probe_vectors: set[str] = set()
    for hit in probe_server.hits_snapshot():
        matched = _phase_query_matches(hit["path"], phase)
        if not matched:
            continue
        path_only, _ = matched
        probe_vectors.add(path_only.lstrip("/"))
    return app_vectors, probe_vectors


def assert_probe_hits(
    page,
    app_server: AppServer,
    probe_server: ProbeServer,
    phase: str,
    timeout_ms: int = 5_000,
) -> None:
    deadline = time.monotonic() + timeout_ms / 1000.0
    expected_app = set(APP_PROBE_VECTORS)
    expected_probe = set(CROSS_ORIGIN_PROBE_VECTORS)
    while True:
        got_app, got_probe = collect_phase_hits(app_server, probe_server, phase)
        if expected_app <= got_app and expected_probe <= got_probe:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"Probe positive control failed for phase={phase!r}: "
                f"missing app={sorted(expected_app - got_app)}, "
                f"missing probe={sorted(expected_probe - got_probe)}"
            )
        page.wait_for_timeout(100)


def assert_no_probe_hits(
    page,
    app_server: AppServer,
    probe_server: ProbeServer,
    phase: str,
    check_app: bool = True,
    check_probe: bool = True,
) -> None:
    page.wait_for_timeout(1500)
    got_app, got_probe = collect_phase_hits(app_server, probe_server, phase)
    if check_app:
        assert not got_app, f"Expected 0 same-origin probe hits for phase={phase!r}, got {sorted(got_app)}"
    if check_probe:
        assert not got_probe, f"Expected 0 cross-origin probe hits for phase={phase!r}, got {sorted(got_probe)}"


def stop_all_service_workers_and_wait(page, context, timeout_ms: int = 10_000) -> None:
    """Stop all Service Workers via CDP and wait until workerVersionUpdated reports every worker stopped."""
    cdp = context.new_cdp_session(page)
    statuses: dict[str, str] = {}

    def on_version_updated(params: dict) -> None:
        for ver in params.get("versions", []):
            vid = ver.get("versionId")
            status = ver.get("runningStatus")
            if vid and status:
                statuses[vid] = status

    cdp.on("ServiceWorker.workerVersionUpdated", on_version_updated)
    cdp.send("ServiceWorker.enable")
    page.wait_for_timeout(100)
    cdp.send("ServiceWorker.stopAllWorkers")

    deadline = time.monotonic() + timeout_ms / 1000.0
    while True:
        if statuses and all(st == "stopped" for st in statuses.values()):
            break
        if time.monotonic() >= deadline:
            raise AssertionError(f"Service Workers did not reach stopped state in time: {statuses}")
        page.wait_for_timeout(50)
    cdp.detach()


def save_failure_artifacts(
    artifacts_dir: Path,
    page,
    console_log: list[dict],
    page_errors: list[str],
    failed_requests: list[dict],
    app_server: AppServer,
    probe_server: ProbeServer,
) -> None:
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    try:
        if page and not page.is_closed():
            page.screenshot(path=str(artifacts_dir / "failure.png"), full_page=True)
    except Exception:
        pass
    (artifacts_dir / "console.json").write_text(json.dumps(console_log, indent=2), encoding="utf-8")
    (artifacts_dir / "page_errors.json").write_text(json.dumps(page_errors, indent=2), encoding="utf-8")
    (artifacts_dir / "failed_requests.json").write_text(json.dumps(failed_requests, indent=2), encoding="utf-8")
    (artifacts_dir / "app_hits.json").write_text(json.dumps(app_server.hits_snapshot(), indent=2), encoding="utf-8")
    (artifacts_dir / "probe_hits.json").write_text(
        json.dumps(probe_server.hits_snapshot(), indent=2), encoding="utf-8"
    )
    print(f"[INFO] Saved failure diagnostics to {artifacts_dir}", file=sys.stderr)


def run_browser_checks(
    app_server: AppServer,
    probe_server: ProbeServer,
    model_hashes: dict[str, str],
    green_pdf: bytes,
    first_boot_timeout_ms: int,
    cached_boot_timeout_ms: int,
    artifacts_dir: Path,
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit(
            "error: playwright is not installed (pip install -r requirements-test.txt). "
            "Pass --skip-browser to run static checks only."
        ) from exc

    app_base = app_server.base_url
    sw_url = f"{app_base}sw.js"

    all_console_log: list[dict] = []
    stage_console_errors: list[dict] = []
    stage_page_errors: list[str] = []
    stage_failed_requests: list[dict] = []
    current_stage = ["init"]

    with sync_playwright() as p:
        browser = launch_browser(p, headless=True)
        context = browser.new_context(
            viewport={"width": 1280, "height": 720},
            device_scale_factor=1,
            color_scheme="light",
            reduced_motion="reduce",
        )
        decoder_page = context.new_page()
        decoder_page.goto("about:blank")

        page = context.new_page()
        pill = page.get_by_role("switch", name="Offline-only mode")

        def on_pageerror(err) -> None:
            stage_page_errors.append(str(err))

        def on_crash() -> None:
            stage_page_errors.append(f"Renderer process crashed during {current_stage[0]}")

        def on_console(msg) -> None:
            loc = msg.location or {}
            entry = {
                "stage": current_stage[0],
                "type": msg.type,
                "text": msg.text,
                "url": loc.get("url", ""),
            }
            all_console_log.append(entry)
            if msg.type == "error":
                stage_console_errors.append(entry)

        def on_requestfailed(req) -> None:
            stage_failed_requests.append(
                {
                    "stage": current_stage[0],
                    "url": req.url,
                    "failure": req.failure,
                }
            )

        page.on("pageerror", on_pageerror)
        page.on("crash", on_crash)
        page.on("console", on_console)
        page.on("requestfailed", on_requestfailed)

        def reset_stage(name: str) -> None:
            current_stage[0] = name
            app_server.set_phase(name)
            stage_console_errors.clear()
            stage_page_errors.clear()
            stage_failed_requests.clear()

        try:
            # --- Stage 1: First boot of plain /WebPdfCraft/ (no ?control) ---
            reset_stage("stage1-boot")
            print(f"[1/4] Booting plain {MOUNT_PREFIX} (Chromium {browser.version})...")
            page.goto(app_base, wait_until="domcontentloaded", timeout=first_boot_timeout_ms)
            wait_for_app_boot(page, timeout_ms=first_boot_timeout_ms)

            renderer_info = decoder_page.evaluate(
                """() => {
                    const hasWebGpu = Boolean(navigator.gpu);
                    let glRenderer = null;
                    try {
                        const probe = document.createElement('canvas');
                        const gl = probe.getContext('webgl2') || probe.getContext('webgl');
                        if (gl) {
                            const ext = gl.getExtension('WEBGL_debug_renderer_info');
                            glRenderer = ext
                                ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)
                                : gl.getParameter(gl.RENDERER);
                            const lose = gl.getExtension('WEBGL_lose_context');
                            if (lose) lose.loseContext();
                        }
                    } catch {}
                    return { hasWebGpu, glRenderer };
                }"""
            )
            print(
                f"[INFO] Browser {browser.version} | WebGPU={renderer_info['hasWebGpu']} | "
                f"WebGL={renderer_info['glRenderer']}"
            )

            home_stats = wait_visual(
                page,
                decoder_page,
                lambda s: s["distinct"] >= 16 and s["modalShare"] <= 0.97,
                "stage1-home",
                timeout_ms=30_000,
            )
            assert home_stats["magentaShare"] < 0.001 and home_stats["greenShare"] < 0.001, (
                f"Stage 1 negative color control failed: {home_stats}"
            )

            # Wait for pill to reach "Online" and become enabled.
            page.wait_for_function(
                """() => {
                    const b = document.getElementById('pdfcraft-net-pill');
                    return Boolean(b && b.textContent.trim() === 'Online' && b.getAttribute('aria-disabled') === 'false');
                }""",
                timeout=60_000,
            )
            assert pill.inner_text().strip() == "Online"

            # Wait for background OCR model warm-up using URL-only caches.match (no internal cache names).
            model_abs_urls = [urllib.parse.urljoin(app_base, rel) for rel in model_hashes]
            warm_deadline = time.monotonic() + 90.0
            models_warmed = False
            while time.monotonic() < warm_deadline:
                models_warmed = page.evaluate(
                    """async (urls) => {
                        for (const u of urls) {
                            if (!(await caches.match(u))) return false;
                        }
                        return true;
                    }""",
                    model_abs_urls,
                )
                if models_warmed:
                    break
                page.wait_for_timeout(300)
            assert models_warmed, (
                "OCR models did not finish warming in cache within 90s "
                "(note: background warm-up is skipped when incognito storage quota has < 50 MB free)"
            )

            assert page.locator("#pdfcraft-pwa-toast").count() == 0, (
                "Unexpected update toast shown on fresh first boot"
            )
            assert not stage_page_errors, f"Stage 1 page errors: {stage_page_errors}"
            assert not stage_console_errors, f"Stage 1 console errors: {stage_console_errors}"
            print(
                f"[OK] Stage 1: booted {MOUNT_PREFIX}, painted UI "
                f"(distinct={home_stats['distinct']}, modal={home_stats['modalShare']:.2f}), "
                f"pill='Online', {len(model_abs_urls)} OCR models warmed"
            )

            # --- Stage 2: Open magenta PDF via documented ?file= ---
            reset_stage("stage2-file")
            print("[2/4] Opening magenta test PDF via ?file= and verifying painted output...")
            pdf_url = f"{app_base}__smoke_test.pdf"
            pdf_before = app_server.pdf_completed_count()
            page.goto(
                f"{app_base}?file={urllib.parse.quote(pdf_url, safe='')}",
                wait_until="domcontentloaded",
                timeout=cached_boot_timeout_ms,
            )
            wait_for_app_boot(page, timeout_ms=cached_boot_timeout_ms)

            # Do not wiggle mouse until the PDF GET finishes (per HOSTING.md, input opens in a background tab).
            dl_deadline = time.monotonic() + 15.0
            while app_server.pdf_completed_count() <= pdf_before:
                if time.monotonic() >= dl_deadline:
                    raise AssertionError("Timed out waiting for __smoke_test.pdf download to complete")
                page.wait_for_timeout(100)

            magenta_stats = wait_visual(
                page,
                decoder_page,
                lambda s: s["magentaShare"] >= 0.02,
                "stage2-magenta-pdf",
                timeout_ms=30_000,
            )
            assert not stage_page_errors, f"Stage 2 page errors: {stage_page_errors}"
            assert not stage_console_errors, f"Stage 2 console errors: {stage_console_errors}"
            print(
                f"[OK] Stage 2: ?file= rendered magenta PDF (magenta={magenta_stats['magentaShare'] * 100:.1f}%)"
            )

            # --- Stage 3: Full offline reload + offline OCR fetch + offline drag-and-drop green PDF ---
            reset_stage("stage3-offline")
            print("[3/4] Going offline (Playwright + server kill switch), reloading, and dropping green PDF...")
            app_server.set_offline(True)
            context.set_offline(True)
            page.goto(app_base, wait_until="domcontentloaded", timeout=cached_boot_timeout_ms)
            wait_for_app_boot(page, timeout_ms=cached_boot_timeout_ms)
            offline_home_stats = wait_visual(
                page,
                decoder_page,
                lambda s: s["distinct"] >= 16 and s["modalShare"] <= 0.97,
                "stage3-offline-home",
                timeout_ms=30_000,
            )
            assert offline_home_stats["greenShare"] < 0.001, (
                f"Stage 3 pre-drop negative control failed: {offline_home_stats}"
            )

            page.wait_for_function(
                "() => document.getElementById('pdfcraft-net-pill')?.textContent.trim() === 'Offline'",
                timeout=10_000,
            )
            assert pill.inner_text().strip() == "Offline"
            assert "No internet detected" in get_pill_description(page), (
                f"Unexpected offline pill description: {get_pill_description(page)!r}"
            )

            verify_models_via_fetch(page, model_hashes, "stage3-offline")

            # Drag-and-drop a green PDF onto #pdfcraft (retry once if dropped before egui settles).
            green_stats = None
            for attempt in range(2):
                dispatch_pdf_drop(page, green_pdf, "dropped-green.pdf")
                try:
                    green_stats = wait_visual(
                        page,
                        decoder_page,
                        lambda s: s["greenShare"] >= 0.02,
                        f"stage3-green-drop-attempt-{attempt + 1}",
                        timeout_ms=15_000,
                    )
                    break
                except AssertionError:
                    if attempt == 1:
                        raise
                    print("[INFO] Retrying offline PDF drag-and-drop once...")
                    page.wait_for_timeout(500)

            offline_hits = [
                h for h in app_server.hits_snapshot() if h["phase"] == "stage3-offline"
            ]
            disallowed_hits = [
                h for h in offline_hits if not (h["method"] == "GET" and h["path"] == f"{MOUNT_PREFIX}sw.js")
            ]
            assert not disallowed_hits, f"Unexpected server hits while offline: {disallowed_hits}"

            sw_update_err_re = re.compile(
                r"Failed to update a ServiceWorker"
                r"|An unknown error occurred when fetching the script"
                r"|ERR_INTERNET_DISCONNECTED"
                r"|ERR_EMPTY_RESPONSE"
                r"|ERR_CONNECTION"
            )
            unexpected_console = [
                e
                for e in stage_console_errors
                if not (
                    (e["url"] == sw_url or "sw.js" in e["text"])
                    and sw_update_err_re.search(e["text"])
                    and "FetchEvent" not in e["text"]
                )
            ]
            unexpected_failed = [r for r in stage_failed_requests if r["url"] != sw_url]
            assert not stage_page_errors, f"Stage 3 page errors: {stage_page_errors}"
            assert not unexpected_console, f"Stage 3 unexpected console errors: {unexpected_console}"
            assert not unexpected_failed, f"Stage 3 unexpected failed requests: {unexpected_failed}"
            print(
                f"[OK] Stage 3: offline boot, {len(model_hashes)} OCR models verified by SHA-256, "
                f"and dropped green PDF rendered offline (green={green_stats['greenShare'] * 100:.1f}%)"
            )

            # --- Stage 4: Offline-only mode while online + local cross-origin probe server ---
            reset_stage("stage4-offline-only")
            print("[4/4] Testing Offline-only toggle, cold SW eviction, reload persistence, unlock, and pill drag...")
            app_server.set_offline(False)
            context.set_offline(False)
            page.goto(app_base, wait_until="domcontentloaded", timeout=cached_boot_timeout_ms)
            wait_for_app_boot(page, timeout_ms=cached_boot_timeout_ms)
            page.wait_for_function(
                """() => {
                    const b = document.getElementById('pdfcraft-net-pill');
                    return Boolean(b && b.textContent.trim() === 'Online' && b.getAttribute('aria-disabled') === 'false');
                }""",
                timeout=15_000,
            )

            # 4.1 Positive control: all 7 vectors reach the local servers before locking.
            fire_probes(page, app_base, probe_server, "pre")
            assert_probe_hits(page, app_server, probe_server, "pre")

            # 4.2 Click pill -> Offline only, hover -> verify tooltip refreshes and confirms OCR models saved.
            pill.click()
            page.wait_for_function(
                """() => {
                    const b = document.getElementById('pdfcraft-net-pill');
                    return Boolean(b && b.textContent.trim() === 'Offline only' && b.getAttribute('aria-checked') === 'true');
                }""",
                timeout=10_000,
            )
            pill.hover()
            tip_deadline = time.monotonic() + 10.0
            tip_text = ""
            while time.monotonic() < tip_deadline:
                tip_text = get_pill_description(page)
                if "App network requests are blocked" in tip_text and "OCR files are still saving" not in tip_text:
                    break
                page.wait_for_timeout(200)
            assert "App network requests are blocked" in tip_text and "OCR files are still saving" not in tip_text, (
                f"Unexpected Offline-only tooltip text: {tip_text!r}"
            )

            # 4.3 Warm locked probes -> 0 hits; cached OCR models still verify.
            fire_probes(page, app_base, probe_server, "warm")
            assert_no_probe_hits(page, app_server, probe_server, "warm")
            verify_models_via_fetch(page, model_hashes, "stage4-warm-locked")

            # 4.4 Cold SW stop (wait for workerVersionUpdated 'stopped') -> 0 hits.
            stop_all_service_workers_and_wait(page, context)
            fire_probes(page, app_base, probe_server, "cold")
            assert_no_probe_hits(page, app_server, probe_server, "cold")

            # 4.5 Reload while online -> stays Offline only, paints cleanly, 0 hits.
            page.goto(app_base, wait_until="domcontentloaded", timeout=cached_boot_timeout_ms)
            wait_for_app_boot(page, timeout_ms=cached_boot_timeout_ms)
            wait_visual(
                page,
                decoder_page,
                lambda s: s["distinct"] >= 16 and s["modalShare"] <= 0.97,
                "stage4-reloaded-locked",
                timeout_ms=30_000,
            )
            page.wait_for_function(
                """() => {
                    const b = document.getElementById('pdfcraft-net-pill');
                    return Boolean(b && b.textContent.trim() === 'Offline only' && b.getAttribute('aria-checked') === 'true');
                }""",
                timeout=10_000,
            )
            fire_probes(page, app_base, probe_server, "reload")
            assert_no_probe_hits(page, app_server, probe_server, "reload")

            # 4.6 Hard reload (Page.reload ignoreCache=true) bypasses SW -> "Reload to lock", CSP still blocks probe origin.
            cdp = context.new_cdp_session(page)
            with page.expect_navigation(wait_until="domcontentloaded", timeout=cached_boot_timeout_ms):
                cdp.send("Page.reload", {"ignoreCache": True})
            cdp.detach()
            wait_for_app_boot(page, timeout_ms=cached_boot_timeout_ms)
            wait_visual(
                page,
                decoder_page,
                lambda s: s["distinct"] >= 16 and s["modalShare"] <= 0.97,
                "stage4-bypass-uncontrolled",
                timeout_ms=30_000,
            )
            page.wait_for_function(
                """() => {
                    const b = document.getElementById('pdfcraft-net-pill');
                    return Boolean(b && b.textContent.trim() === 'Reload to lock' && b.getAttribute('aria-disabled') === 'false');
                }""",
                timeout=10_000,
            )
            fire_probes(page, app_base, probe_server, "bypass")
            assert_no_probe_hits(page, app_server, probe_server, "bypass", check_app=False, check_probe=True)
            bypass_app_hits, _ = collect_phase_hits(app_server, probe_server, "bypass")
            print(f"[INFO] Hard-reload bypass phase: same-origin hits={sorted(bypass_app_hits)} (expected under 'self'), cross-origin hits=0")
            with page.expect_navigation(wait_until="domcontentloaded", timeout=cached_boot_timeout_ms):
                pill.click()
            wait_for_app_boot(page, timeout_ms=cached_boot_timeout_ms)
            page.wait_for_function(
                """() => {
                    const b = document.getElementById('pdfcraft-net-pill');
                    return Boolean(b && b.textContent.trim() === 'Offline only' && b.getAttribute('aria-checked') === 'true');
                }""",
                timeout=10_000,
            )

            # 4.7 Unlock -> pill says "Online" + tooltip explains reload needed to lift boot CSP -> reload -> probes succeed.
            pill.click()
            page.wait_for_function(
                """() => {
                    const b = document.getElementById('pdfcraft-net-pill');
                    return Boolean(b && b.textContent.trim() === 'Online' && b.getAttribute('aria-checked') === 'false');
                }""",
                timeout=10_000,
            )
            assert "Reload to restore full network access" in get_pill_description(page), (
                f"Expected post-unlock CSP reload notice, got: {get_pill_description(page)!r}"
            )
            page.goto(app_base, wait_until="domcontentloaded", timeout=cached_boot_timeout_ms)
            wait_for_app_boot(page, timeout_ms=cached_boot_timeout_ms)
            page.wait_for_function(
                """() => {
                    const b = document.getElementById('pdfcraft-net-pill');
                    return Boolean(b && b.textContent.trim() === 'Online' && b.getAttribute('aria-disabled') === 'false');
                }""",
                timeout=15_000,
            )
            fire_probes(page, app_base, probe_server, "post")
            assert_probe_hits(page, app_server, probe_server, "post")

            # 4.8 Drag pill, verify drag does not toggle, and verify position persists across reload.
            before_box = pill.bounding_box()
            assert before_box, "Pill bounding box missing"
            cx = before_box["x"] + before_box["width"] / 2.0
            cy = before_box["y"] + before_box["height"] / 2.0
            page.mouse.move(cx, cy)
            page.mouse.down()
            page.mouse.move(cx + 160, cy - 120, steps=8)
            page.mouse.up()
            after_drag = pill.bounding_box()
            assert after_drag and abs(after_drag["x"] - (before_box["x"] + 160)) < 10, (
                f"Pill did not move as expected: before={before_box}, after={after_drag}"
            )
            assert pill.inner_text().strip() == "Online" and pill.get_attribute("aria-checked") == "false", (
                f"Dragging the pill should not toggle Offline-only mode: "
                f"label={pill.inner_text()!r}, checked={pill.get_attribute('aria-checked')!r}"
            )

            page.goto(app_base, wait_until="domcontentloaded", timeout=cached_boot_timeout_ms)
            wait_for_app_boot(page, timeout_ms=cached_boot_timeout_ms)
            pill.wait_for(state="visible", timeout=10_000)
            after_reload = pill.bounding_box()
            assert (
                after_reload
                and abs(after_reload["x"] - after_drag["x"]) < 5
                and abs(after_reload["y"] - after_drag["y"]) < 5
            ), f"Pill position did not persist across reload: dragged={after_drag}, reloaded={after_reload}"

            # Stage 4 console check: fail on any console error not referencing __probe or the probe origin.
            probe_http_prefix = f"{probe_server.origin}/"
            probe_ws_prefix = f"{probe_server.ws_origin}/"
            unexpected_stage4_console = [
                e
                for e in stage_console_errors
                if "__probe" not in e["text"]
                and "__probe" not in e["url"]
                and probe_http_prefix not in e["text"]
                and probe_http_prefix not in e["url"]
                and probe_ws_prefix not in e["text"]
                and probe_ws_prefix not in e["url"]
            ]
            assert not stage_page_errors, f"Stage 4 page errors: {stage_page_errors}"
            assert not unexpected_stage4_console, (
                f"Stage 4 unexpected console errors (including non-probe CSP violations): {unexpected_stage4_console}"
            )

            # Global subpath check: zero requests outside /WebPdfCraft/ for the entire run.
            outside_hits = [
                h for h in app_server.hits_snapshot() if not h["path"].split("?", 1)[0].startswith(MOUNT_PREFIX)
            ]
            assert not outside_hits, f"Detected requests outside {MOUNT_PREFIX}: {outside_hits}"

            print(
                "[OK] Stage 4: all 7 probe vectors verified pre/warm/cold/reload/bypass/post, "
                "pill drag persisted, and 0 requests escaped subpath"
            )
        except Exception:
            save_failure_artifacts(
                artifacts_dir,
                page,
                all_console_log,
                stage_page_errors,
                stage_failed_requests,
                app_server,
                probe_server,
            )
            raise
        finally:
            browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke-test a built PdfCraft PWA dist/ directory.")
    parser.add_argument("--dist", type=Path, default=Path("dist"), help="Built dist directory")
    parser.add_argument(
        "--skip-browser",
        action="store_true",
        help="Run static, MIME, and SRI checks only without launching Chromium",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=60_000,
        help="First-boot timeout in milliseconds (default: 60000)",
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("smoke-artifacts"),
        help="Directory for failure diagnostics (default: smoke-artifacts)",
    )
    args = parser.parse_args()

    dist_dir = args.dist.resolve()
    if not dist_dir.is_dir():
        raise SystemExit(f"error: dist directory not found: {dist_dir}")

    magenta_pdf = make_solid_color_pdf((1.0, 0.0, 1.0))
    green_pdf = make_solid_color_pdf((0.0, 1.0, 0.0))

    app_server, probe_server = start_servers(dist_dir, magenta_pdf)
    try:
        _, model_hashes = run_static_checks(dist_dir, app_server.base_url)
        if not args.skip_browser:
            run_browser_checks(
                app_server=app_server,
                probe_server=probe_server,
                model_hashes=model_hashes,
                green_pdf=green_pdf,
                first_boot_timeout_ms=args.timeout_ms,
                cached_boot_timeout_ms=min(args.timeout_ms, 30_000),
                artifacts_dir=args.artifacts_dir,
            )
    finally:
        app_server.shutdown()
        app_server.server_close()
        probe_server.shutdown()
        probe_server.server_close()

    print("ALL SMOKE TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
