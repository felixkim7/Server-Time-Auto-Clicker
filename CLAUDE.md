# CLAUDE.md

## Project Overview

Build a small local application that performs precisely timed input actions, based on the
clock of a target web server, against a normal browser window the user opens and interacts
with themselves.

The program should:

1. Accept a target URL from the user.
2. Determine or estimate the target server's current time.
3. Calculate the offset between the local computer clock and the server clock.
4. Continuously display estimated server time with millisecond resolution.
5. Allow the user to specify a target server time such as:

   `20:00:00.000`

6. Open the target webpage before the target time, in the user's normal default browser —
   not a browser instance under automation control (see "Why OS-level input" below).
7. At the requested server time, perform one of:
   - click a configured login/submit button, at a screen position the user pointed out beforehand
   - press Enter, wherever OS keyboard focus currently is
8. Record timing information so the user can see how close the action was to the intended server time.

This is intended as a local automation utility for normal browser interaction. Do not implement CAPTCHA bypassing, anti-bot circumvention, credential theft, or mechanisms designed to bypass website security controls.

### Why OS-level input, not browser automation

An earlier version drove the browser via Playwright (CDP-controlled Chromium, DOM
locators, `page.keyboard.press`). Against a real target — a university SAP-based login
page — this reproducibly caused the page to reload instead of submitting, on **both**
the automated action and a fully manual click/Enter performed by the user while the
program was running. The failure reproduced regardless of which HTTP client issued the
clock-sync probe traffic (a separate `httpx` client vs. the browser's own
`page.request`, which shares cookies/session), which rules out a simple session/cookie
mismatch as the sole cause.

Because the exact mechanism was never conclusively isolated (candidates include
CDP/automation detection, and/or SAP ICF-level rate-limiting or session invalidation
triggered by the sync probe burst itself), the project moved to controlling the real
OS mouse/keyboard instead of driving a CDP-attached browser. This removes any
automation-attached `Page`/CDP session from the picture for the action itself: the
browser window is one the user opened and used normally, and the click/keypress that
lands on it is indistinguishable at the OS level from one the user made by hand.

This does **not** guarantee the original failure is fixed — if the true cause was
server-side rate-limiting from probe volume rather than automation detection, that
traffic pattern is unchanged by this redesign. It is a deliberate, acknowledged bet,
not a confirmed fix.


# Primary Goal

The most important requirement is timing accuracy.

The application should attempt to trigger the browser action as close as reasonably possible to the specified **server time**, preferably within tens of milliseconds when the environment and target server make that possible.

However, never claim guaranteed millisecond accuracy because network latency, browser scheduling, operating-system scheduling, JavaScript execution, and server processing introduce unavoidable uncertainty.


# Technology Stack

Use:

- Python 3.11+
- `webbrowser` (stdlib) to open the target URL in the user's normal default browser —
  no automation attachment, no CDP session
- `ctypes` (stdlib) calling the Windows `SendInput` API for the actual click/keypress —
  the same low-level path real hardware input goes through, so it is not a
  CDP/automation-driven synthetic event
- asyncio for asynchronous timing/network operations
- httpx for HTTP requests (clock-sync probing only — there is no browser automation
  context left to share a session with, so this is back to a standalone client)
- beautifulsoup4 for the rendered-timestamp fallback (see below)
- statistics module for latency/offset estimation
- dataclasses for internal models
- logging for diagnostic information

Recommended installation:

```bash
pip install httpx beautifulsoup4
```

Playwright is **not** used for the action step. Do not reintroduce a CDP-attached
browser (Playwright, Selenium, etc.) for clicking or pressing Enter without revisiting
the reasoning in "Why OS-level input" above.

## The core problem

HTTP `Date` (RFC 9110) has **one-second resolution**. A single probe therefore gives you
the server time to only ±1s, which is useless here.

The fix is **edge detection**: poll rapidly and find the instant the `Date` value rolls
over to the next second. That rollover is a known point on the server's clock, and you've
bracketed it between two local timestamps.

### Algorithm

**Phase 0 — connection warm-up.** Open the connection and issue 2–3 throwaway requests
before measuring. TLS handshake and TCP slow-start inflate the RTT of the first request
and will skew the estimate.

**Phase 1 — coarse offset.** One probe. `offset ≈ server_date - local_recv_time`.
Accurate to ±1s. Use this only to know roughly where the next second boundary sits.

**Phase 2 — edge detection.** Probe repeatedly at ~40–60 ms intervals through a window
that straddles the expected boundary. Record for each probe:

```python
@dataclass
class ProbeResult:
    t_send: float      # time.time() immediately before send
    t_recv: float      # time.time() immediately after headers received
    server_date: int   # parsed Date header, epoch seconds
    age: int | None    # Age header, if present
    rtt: float         # t_recv - t_send
```

When `server_date` increments between probe `i-1` and probe `i`, the server's second
boundary occurred in the interval:

```
lower = probes[i-1].t_send + probes[i-1].rtt / 2
upper = probes[i].t_send   + probes[i].rtt   / 2
```

Estimate the boundary at the midpoint, and weight the estimate by the bracket width —
narrow brackets are far more informative than wide ones.

The `rtt / 2` term assumes a symmetric network path. It is the largest source of residual
error. Prefer probes with the **lowest** RTT in the batch; a low-RTT probe has less room
for asymmetry. Discarding the slowest ~50% of probes measurably improves the estimate.

**Phase 3 — aggregation.** Collect 5–10 independent edge detections across several
seconds. Take the **median** offset, not the mean — a single retransmission or GC pause
will wreck a mean. Report the median absolute deviation as the confidence interval and
surface it in the UI. If MAD exceeds ~30 ms, tell the user the estimate is unreliable
rather than displaying false precision.

**Phase 4 — drift.** Re-sync periodically (default every 60 s). If two syncs more than
30 s apart disagree by more than a few ms, the local clock is drifting; fit a linear
correction rather than jumping the displayed time.

## Hard rules

**Use `time.monotonic()` for the countdown.** `time.time()` can jump backwards when NTP
adjusts the system clock — which is exactly what happens on a machine that has been idle
and then wakes up before a big event. Store the sync result as an anchor:

```python
@dataclass
class ServerClock:
    mono_anchor: float   # time.monotonic() at sync
    server_anchor: float # estimated server epoch time at that moment
    uncertainty_ms: float

    def now(self) -> float:
        return self.server_anchor + (time.monotonic() - self.mono_anchor)
```

`time.time()` is used **only** inside offset estimation, never for the countdown itself.

**Cache-bust every probe.** A CDN will happily hand you a cached `Date` header that is
minutes stale. Send `Cache-Control: no-cache` and `Pragma: no-cache`, append a random
query parameter, and **discard any response with `Age` > 0**. A stale probe silently
poisons the median.

**Use `HEAD`, not `GET`.** Smaller responses, less server load, faster and more consistent
RTT. Fall back to `GET` with `Range: bytes=0-0` only if the server rejects `HEAD`.

**Rate-limit politely.** Cap at 20 requests/second during an edge-detection burst, and
keep bursts under 2 seconds. Back off immediately on 429 or 503. This is a measurement
tool, not a load generator — if a server pushes back, respect it.

**Parse `Date` strictly.** Use `email.utils.parsedate_to_datetime`. Servers occasionally
emit non-conforming dates; on a parse failure discard that probe rather than guessing.

## Fallback: servers with no `Date` header (rendered-timestamp extraction)

Some servers — observed on an SAP-based university login/registration system — omit the
`Date` header entirely on every response (`HEAD` and `GET` alike), but render a live,
second-resolution server-time string directly into the page body (e.g. a login page
showing "현재 서버 시간 | 2026.08.19 14:09:45"). When the coarse probe in Phase 1 confirms
`Date` is absent, fall back to this method instead of failing outright.

This is **site-specific by nature** — unlike the `Date` header, there is no standard
location for a rendered timestamp. Treat it as an opt-in path the user configures for a
specific target, not something auto-detected.

### Mechanics

- **User supplies a CSS selector** pointing at the element containing the server-time
  text (found via browser devtools, the same way the click-target selector is found).
- **Request method is `GET`**, not `HEAD` — the timestamp lives in rendered body content,
  so the full page must be fetched. Apply the same cache-busting headers and query-param
  strategy as the header method.
- **Extraction is two-step, not a single datetime parse:** use an HTML parser to scope
  the response down to the element matched by the selector, then run a digit-pattern
  regex (e.g. `\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}:\d{2}`) over that element's text to pull
  the timestamp out. Do not parse the element's full text as a datetime string directly —
  surrounding label text may be present, and if the server's declared charset is wrong or
  missing, non-ASCII label text (e.g. Korean) can be decoded incorrectly while the ASCII
  digits/punctuation of the timestamp itself remain intact regardless of encoding. Scoping
  to the element first (not just regexing the whole page) avoids accidentally matching an
  unrelated digit sequence elsewhere in the document.
- **Resolution is still whole seconds.** This is not a downgrade from the header method —
  `Date` was already second-resolution — but it means edge detection is just as necessary
  here as it is for the header, and no sub-second precision should ever be implied from
  the extracted string itself.
- **Edge detection, aggregation, and drift correction are unchanged.** Once a per-probe
  integer-second value is extracted, everything from Phase 2 onward (bracketing between
  `t_send + rtt/2` on either side of the rollover, median + MAD aggregation, periodic
  re-sync) applies exactly as written above — only the extraction step differs.
- **Rate limit is unchanged at 20 requests/second, bursts under 2 seconds** — the same
  politeness ceiling as the header method. This still applies even though the target may
  be a login/registration endpoint doing more per-request work than a static `HEAD`; back
  off immediately on 429/503 exactly as before, and do not treat an auth-adjacent page as
  license for a higher rate.

## Action execution: real OS input, not browser automation

The action step (click or Enter) fires through the Windows `SendInput` API via `ctypes`,
against whatever is currently on screen — not through a Playwright/CDP-controlled page.
See "Why OS-level input" above for the reasoning.

### Opening the page

Use `webbrowser.open(url)` (stdlib) to open the target URL in the user's normal default
browser. There is no `page.goto()`-style completion signal available for a
non-automated browser, so the program must ask the user to confirm the page has finished
loading before proceeding (e.g. "press Enter once the page is loaded and ready").

### Click-mode targeting: hover-and-confirm capture

There is no DOM to query, so there is no CSS selector for the click target. Instead:

1. Ask the user to move their real mouse over the target button.
2. On a confirm keypress in the terminal, read the current OS cursor position (e.g. via
   `ctypes.windll.user32.GetCursorPos`) and store those screen coordinates.
3. Echo the captured coordinates back to the user so they can sanity-check them before
   committing to the schedule.
4. At the target server time, move the cursor to that position and fire a real
   mouse-down/mouse-up through `SendInput`.

This satisfies the existing "locate the element before the target time, don't search at
the last second" rule from a prior section — the capture step is the OS-input equivalent
of pre-locating a Playwright locator. It is inherently more fragile than a DOM selector:
it breaks if the window moves, resizes, or the page's layout shifts between capture and
fire time. That fragility is a known, accepted tradeoff of this approach — do not try to
compensate for it with image recognition, OCR, or other "smart" re-detection, which would
be a form of automatic selector detection the project has already ruled out.

### Enter-mode targeting: no capture needed, but no focus guarantee either

Enter-mode has no coordinate to capture — `SendInput` for a keypress goes to whatever
currently holds OS keyboard focus, exactly like a real keypress would. The user must
manually click into the relevant field themselves before the target time, the same way
they would for an entirely manual login. There is no way to verify at fire time that the
right control still has focus; if the user alt-tabs away or focus otherwise shifts
between preparation and the target time, the keypress goes wherever focus currently is.
Do not add focus-checking/window-activation logic to compensate — this mirrors exactly
how an unattended real keypress would behave, and adding smarter focus management would
reintroduce the kind of automation surface this redesign is meant to avoid.

### What this does not change

Clock sync, edge detection, aggregation, and the `time.monotonic()`-anchored scheduler
(`wait_until_server_time`) are unaffected by this section — they operate purely on
timestamps and have no dependency on how the eventual action is delivered.