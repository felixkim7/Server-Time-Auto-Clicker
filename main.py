"""
Server-Time Auto-Clicker

Synchronizes an estimate of a target web server's clock (via HTTP Date-header
edge detection), then fires a real OS-level click or Enter keypress (Windows
SendInput) at a precise SERVER time, against a normal browser window the user
opened and interacts with themselves. See CLAUDE.md ("Why OS-level input") for
why this does not use Playwright/CDP browser automation for the action step.

Run: python main.py
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import random
import re
import statistics
import time
import webbrowser
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import truststore

# Must run before httpx (or anything else) creates an SSL context. Some real
# servers - observed on a university SAP login endpoint - send an incomplete
# certificate chain (missing intermediate CA) that Python's bundled certifi
# store then rejects with SSLCertVerificationError, even though the OS's own
# trust store (what browsers use) verifies it fine. This delegates TLS
# verification to that OS trust store instead of Python's bundled one.
truststore.inject_into_ssl()

import httpx
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("server-clicker")

# ---------------------------------------------------------------------------
# Tunables (per CLAUDE.md algorithm)
# ---------------------------------------------------------------------------

WARMUP_REQUESTS = 3
EDGE_PROBE_INTERVAL = 0.05        # 50 ms between probes during edge detection
EDGE_WINDOW_SECONDS = 1.3         # how long to hunt for a boundary each round
EDGE_ROUNDS = 7                   # independent edge detections to aggregate
MAX_PROBES_PER_SECOND = 20        # politeness cap
MAD_WARN_THRESHOLD_MS = 30.0      # above this, warn the estimate is unreliable


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class ProbeResult:
    t_send: float
    t_recv: float
    server_date: float  # epoch seconds (fractional allowed, but Date header is whole seconds)
    age: int | None
    rtt: float


@dataclass
class ServerClock:
    mono_anchor: float    # time.monotonic() at sync
    server_anchor: float  # estimated server epoch time at that moment
    uncertainty_ms: float

    def now(self) -> float:
        return self.server_anchor + (time.monotonic() - self.mono_anchor)


@dataclass
class RenderedTimestampConfig:
    """Fallback extraction config for servers with no Date header (see CLAUDE.md)."""
    selector: str
    datetime_format: str = "%Y.%m.%d %H:%M:%S"
    pattern: str = r"\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}:\d{2}"


# ---------------------------------------------------------------------------
# Windows SendInput (real OS-level mouse/keyboard input; see CLAUDE.md)
# ---------------------------------------------------------------------------

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

KEYEVENTF_KEYUP = 0x0002
VK_RETURN = 0x0D

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _INPUTUnion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUnion)]


def _make_dpi_aware() -> None:
    """
    Without this, GetSystemMetrics/GetCursorPos report virtualized (DPI-scaled)
    coordinates while SendInput's absolute mouse coordinates are always mapped
    against real physical pixels - causing captured and fired click positions
    to disagree on scaled displays. Must be called once, before any coordinate
    capture or SendInput call.
    """
    try:
        DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except OSError:
        pass


def _send_input(*inputs: INPUT) -> None:
    n = len(inputs)
    arr = (INPUT * n)(*inputs)
    sent = ctypes.windll.user32.SendInput(n, arr, ctypes.sizeof(INPUT))
    if sent != n:
        raise ctypes.WinError(ctypes.get_last_error())


def get_cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def _screen_to_absolute(x: int, y: int) -> tuple[int, int]:
    screen_w = ctypes.windll.user32.GetSystemMetrics(0)
    screen_h = ctypes.windll.user32.GetSystemMetrics(1)
    return (
        int(x * 65535 / max(screen_w - 1, 1)),
        int(y * 65535 / max(screen_h - 1, 1)),
    )


def send_click(x: int, y: int) -> None:
    """Move the real OS cursor to (x, y) and fire a real left click there."""
    abs_x, abs_y = _screen_to_absolute(x, y)
    move = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(abs_x, abs_y, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, 0, 0))
    down = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, 0))
    up = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, 0))
    _send_input(move)
    _send_input(down, up)


def send_enter() -> None:
    """Fire a real Enter keydown/keyup at whatever currently has OS keyboard focus."""
    down = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(VK_RETURN, 0, 0, 0, 0))
    up = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(VK_RETURN, 0, KEYEVENTF_KEYUP, 0, 0))
    _send_input(down, up)


# ---------------------------------------------------------------------------
# Server time synchronization
# ---------------------------------------------------------------------------

def _parse_date_header(headers) -> float | None:
    raw = headers.get("date")
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_age_header(headers) -> int | None:
    raw = headers.get("age")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _cache_busted_url(url: str) -> str:
    bust = random.randint(0, 1_000_000_000)
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}_ts={bust}"


async def _probe_header(client: httpx.AsyncClient, url: str) -> ProbeResult | None:
    """Single cache-busted HEAD probe using the Date response header. Returns None on
    failure or a stale/unparseable response."""
    probe_url = _cache_busted_url(url)
    headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}

    t_send = time.time()
    try:
        resp = await client.head(probe_url, headers=headers)
        if resp.status_code == 405 or resp.status_code >= 400:
            # Some servers reject HEAD; fall back to ranged GET.
            resp = await client.get(probe_url, headers={**headers, "Range": "bytes=0-0"})
    except httpx.HTTPError as exc:
        log.debug("probe failed: %s", exc)
        return None
    t_recv = time.time()

    if resp.status_code == 429 or resp.status_code == 503:
        log.warning("Server responded %s - backing off.", resp.status_code)
        await asyncio.sleep(1.0)
        return None

    server_date = _parse_date_header(resp.headers)
    if server_date is None:
        return None

    age = _parse_age_header(resp.headers)
    if age and age > 0:
        return None  # stale cached response - discard

    return ProbeResult(t_send=t_send, t_recv=t_recv, server_date=server_date, age=age, rtt=t_recv - t_send)


async def _probe_rendered(
    client: httpx.AsyncClient, url: str, config: RenderedTimestampConfig
) -> ProbeResult | None:
    """
    Single cache-busted GET probe for servers with no Date header. Extracts a
    server-rendered timestamp from the element matched by config.selector.
    Returns None on failure, a missing element, or an unparseable timestamp.
    """
    probe_url = _cache_busted_url(url)
    headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}

    t_send = time.time()
    try:
        resp = await client.get(probe_url, headers=headers)
    except httpx.HTTPError as exc:
        log.debug("probe failed: %s", exc)
        return None
    t_recv = time.time()

    if resp.status_code == 429 or resp.status_code == 503:
        log.warning("Server responded %s - backing off.", resp.status_code)
        await asyncio.sleep(1.0)
        return None
    if resp.status_code >= 400:
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    element = soup.select_one(config.selector)
    if element is None:
        return None

    match = re.search(config.pattern, element.get_text())
    if match is None:
        return None

    try:
        dt = datetime.strptime(match.group(0), config.datetime_format)
    except ValueError:
        return None
    server_date = dt.timestamp()

    return ProbeResult(t_send=t_send, t_recv=t_recv, server_date=server_date, age=None, rtt=t_recv - t_send)


async def _edge_detect_once(client: httpx.AsyncClient, url: str, probe_fn) -> tuple[float, float] | None:
    """
    Poll rapidly to catch the extracted server second incrementing by one.
    probe_fn(client, url) -> ProbeResult | None supplies each probe, so the same
    bracketing logic works whether the source is the Date header or a rendered
    timestamp (see CLAUDE.md: only the extraction step differs).
    Returns (boundary_epoch_estimate, bracket_width_seconds) or None if no edge was found.
    """
    probes: list[ProbeResult] = []
    deadline = time.monotonic() + EDGE_WINDOW_SECONDS
    min_interval = 1.0 / MAX_PROBES_PER_SECOND

    while time.monotonic() < deadline:
        loop_start = time.monotonic()
        result = await probe_fn(client, url)
        if result is not None:
            probes.append(result)
            if len(probes) >= 2 and probes[-1].server_date > probes[-2].server_date:
                prev, cur = probes[-2], probes[-1]
                lower = prev.t_send + prev.rtt / 2
                upper = cur.t_send + cur.rtt / 2
                if upper <= lower:
                    # Degenerate bracket (e.g. clock jumped); skip this edge.
                    pass
                else:
                    boundary = (lower + upper) / 2
                    width = upper - lower
                    return boundary, width

        elapsed = time.monotonic() - loop_start
        sleep_for = max(EDGE_PROBE_INTERVAL, min_interval) - elapsed
        if sleep_for > 0:
            await asyncio.sleep(sleep_for)

    return None


async def sync_server_clock(url: str, rendered_config: RenderedTimestampConfig | None = None) -> ServerClock:
    """
    Implements Phases 0-3 from CLAUDE.md: warm-up, coarse offset, repeated edge
    detection, and median aggregation with MAD-based confidence reporting.

    If rendered_config is given, probes use the rendered-timestamp fallback
    (GET + CSS selector + regex extraction) instead of the Date header - for
    servers that never send a Date header at all.
    """
    if rendered_config is not None:
        async def probe_fn(client: httpx.AsyncClient, u: str) -> ProbeResult | None:
            return await _probe_rendered(client, u, rendered_config)
    else:
        probe_fn = _probe_header

    async with httpx.AsyncClient(http2=False, timeout=5.0, follow_redirects=True) as client:
        log.info("Warming up connection...")
        for _ in range(WARMUP_REQUESTS):
            await probe_fn(client, url)

        log.info("Taking coarse offset probe...")
        coarse = await probe_fn(client, url)
        if coarse is None:
            if rendered_config is None:
                probe_check = await client.head(url)
                if _parse_date_header(probe_check.headers) is None:
                    raise RuntimeError(
                        "The server's responses have no Date header, so its clock can't be "
                        "estimated with this method. Try a different URL on the same server "
                        "(e.g. a static asset), or provide a CSS selector for a rendered "
                        "server-time element instead."
                    )
            raise RuntimeError(
                "Could not reach server for initial time probe, or the configured "
                "selector/pattern did not match anything on the page."
            )
        coarse_offset = coarse.server_date - coarse.t_recv

        log.info("Running edge detection (this takes a few seconds)...")
        boundaries: list[float] = []
        widths: list[float] = []
        for i in range(EDGE_ROUNDS):
            edge = await _edge_detect_once(client, url, probe_fn)
            if edge is not None:
                boundary, width = edge
                boundaries.append(boundary)
                widths.append(width)
                log.info("  round %d/%d: bracket width %.1f ms", i + 1, EDGE_ROUNDS, width * 1000)
            else:
                log.info("  round %d/%d: no edge caught", i + 1, EDGE_ROUNDS)

        if not boundaries:
            raise RuntimeError(
                "Could not detect any second-boundary edges. The server may be "
                "unreachable, blocking rapid requests, or not sending a Date header."
            )

        # Each boundary corresponds to the moment the server's clock rolled
        # over to some integer second. Recover that integer second using the
        # coarse offset (accurate to ±1s), then express the boundary as an
        # offset from local time so all rounds are directly comparable.
        offsets = []
        for boundary, width in zip(boundaries, widths):
            approx_server_time_at_boundary = boundary + coarse_offset
            server_second = round(approx_server_time_at_boundary)
            offset = server_second - boundary
            offsets.append(offset)

        median_offset = statistics.median(offsets)
        mad = statistics.median([abs(o - median_offset) for o in offsets]) if len(offsets) > 1 else 0.0
        uncertainty_ms = mad * 1000

        if uncertainty_ms > MAD_WARN_THRESHOLD_MS:
            log.warning(
                "Estimate uncertainty is high (MAD = %.1f ms). Timing accuracy may be poor.",
                uncertainty_ms,
            )
        else:
            log.info("Sync complete. Estimated uncertainty (MAD): %.1f ms", uncertainty_ms)

        mono_anchor = time.monotonic()
        server_anchor = mono_anchor_local_time_to_server(mono_anchor, median_offset)

        return ServerClock(mono_anchor=mono_anchor, server_anchor=server_anchor, uncertainty_ms=uncertainty_ms)


def mono_anchor_local_time_to_server(mono_anchor: float, median_offset: float) -> float:
    """
    Convert a time.monotonic() anchor into an estimated server epoch time,
    using the fact that time.monotonic() and time.time() advance at the same
    rate (just different epochs). We need the time.time()-equivalent of the
    monotonic anchor to apply the offset.
    """
    # time.monotonic() has no fixed epoch, so we bridge via a paired time.time()
    # reading taken at the same instant.
    now_wall = time.time()
    now_mono = time.monotonic()
    wall_at_anchor = now_wall - (now_mono - mono_anchor)
    return wall_at_anchor + median_offset


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------

async def wait_until_server_time(clock: ServerClock, target_epoch: float) -> float:
    """
    Sleep until the server clock estimate reaches target_epoch.
    Coarse async sleep while far away, then a short high-resolution spin near
    the deadline. Returns the estimated server time when we actually fired.
    """
    while True:
        remaining = target_epoch - clock.now()
        if remaining <= 0:
            break
        if remaining > 2.0:
            await asyncio.sleep(remaining - 1.5)
        elif remaining > 0.05:
            await asyncio.sleep(remaining / 2)
        else:
            # Final high-resolution spin - bounded to well under a second.
            while clock.now() < target_epoch:
                pass
            break

    return clock.now()


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------

def format_server_time(epoch: float) -> str:
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone()
    return dt.strftime("%H:%M:%S.") + f"{int(dt.microsecond / 1000):03d}"


def parse_target_time(text: str, reference_epoch: float) -> float:
    """
    Parse HH:MM:SS.mmm and resolve it to a full epoch timestamp using the same
    calendar date as reference_epoch (in local timezone). If the resulting
    time is already in the past relative to reference_epoch, roll to the next day.
    """
    text = text.strip()
    time_part, _, ms_part = text.partition(".")
    h, m, s = (int(x) for x in time_part.split(":"))
    ms = int(ms_part.ljust(3, "0")[:3]) if ms_part else 0

    ref_dt = datetime.fromtimestamp(reference_epoch).astimezone()
    target_dt = ref_dt.replace(hour=h, minute=m, second=s, microsecond=ms * 1000)

    target_epoch = target_dt.timestamp()
    if target_epoch <= reference_epoch:
        target_epoch += 86400  # next day

    return target_epoch


async def display_live_server_time(clock: ServerClock, seconds: float = 3.0) -> None:
    """Briefly display the ticking estimated server time so the user can see it's live."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        print(f"\r  Estimated server time: {format_server_time(clock.now())}", end="", flush=True)
        await asyncio.sleep(0.05)
    print(f"\r  Estimated server time: {format_server_time(clock.now())}")


async def _check_date_header(url: str) -> bool:
    """Quick check: does this server send a Date header at all?"""
    async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
        try:
            resp = await client.head(url)
        except (httpx.HTTPError, OSError):
            return False
        return _parse_date_header(resp.headers) is not None


# ---------------------------------------------------------------------------
# Main workflow
# ---------------------------------------------------------------------------

async def main() -> None:
    _make_dpi_aware()
    print("=== Server-Time Auto-Clicker ===\n")

    url = input("Target URL: ").strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    print()
    rendered_config = None
    if not await _check_date_header(url):
        print("This server does not send a Date header, so the standard sync method won't work.")
        print("Falling back to a rendered server-time string on the page instead.")
        print("(Find it in your browser's devtools - right-click the time on the page -> Inspect.)")
        selector = input("CSS selector for the element containing the server time: ").strip()
        fmt = input("Datetime format of that text [default %Y.%m.%d %H:%M:%S]: ").strip()
        rendered_config = RenderedTimestampConfig(selector=selector, datetime_format=fmt or "%Y.%m.%d %H:%M:%S")
        print()

    clock = await sync_server_clock(url, rendered_config)
    print()
    print("Live estimated server time (watch it tick):")
    await display_live_server_time(clock)
    print()

    target_str = input("Target server time (HH:MM:SS.mmm): ").strip()
    target_epoch = parse_target_time(target_str, clock.now())
    print(f"  -> Resolved to server time: {format_server_time(target_epoch)}")

    print("\nAction on trigger:")
    print("  1) Press Enter")
    print("  2) Click at a screen position")
    action_choice = input("Choose 1 or 2: ").strip()

    print(f"\nOpening {url} in your default browser...")
    webbrowser.open(url)
    input("Press Enter here once the page has finished loading and you're ready to proceed...")

    click_pos: tuple[int, int] | None = None
    if action_choice == "2":
        input(
            "\nMove your mouse over the button you want clicked, then press Enter here "
            "(don't move the mouse again until it fires)..."
        )
        click_pos = get_cursor_pos()
        print(f"Captured click position: {click_pos}")
    else:
        print("\nClick into the field you want the Enter key sent to, and leave it focused.")

    remaining = target_epoch - clock.now()
    print(f"\nWaiting for target time (~{remaining:.1f}s away)...")
    fired_at = await wait_until_server_time(clock, target_epoch)

    if action_choice == "2":
        send_click(*click_pos)
        print("Clicked.")
    else:
        send_enter()
        print("Pressed Enter.")

    diff_ms = (fired_at - target_epoch) * 1000
    print("\n=== Result ===")
    print(f"Requested server time:  {format_server_time(target_epoch)}")
    print(f"Fired at server time:   {format_server_time(fired_at)}")
    print(f"Timing difference:      {diff_ms:+.1f} ms")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted.")
    except Exception as exc:
        print(f"\nError: {exc}")
        input("Press Enter to close...")
