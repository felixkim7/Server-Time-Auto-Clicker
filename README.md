# Server-Time-Auto-Clicker

Estimates a target web server's clock via HTTP `Date`-header edge detection, then fires a
real OS-level click or Enter keypress (Windows `SendInput`) at a precise server time,
against your normal default browser window. Windows only.

## Setup

```bash
pip install -r requirements.txt
```

## Run

```bash
python main.py
```

You'll be prompted for a URL, then shown the estimated server time as it ticks live.
Enter a target server time (`HH:MM:SS.mmm`), then choose Enter or click. The page opens in
your default browser; confirm once it's loaded. For click mode, hover your mouse over the
target button and press Enter in the terminal to capture that screen position. For Enter
mode, click into the field you want the keypress sent to and leave it focused. At the
target time the program sends a real OS click/keypress, indistinguishable from one you
made by hand. See [CLAUDE.md](CLAUDE.md) for the timing-accuracy design and why this
avoids browser automation (Playwright/CDP) for the action step.
