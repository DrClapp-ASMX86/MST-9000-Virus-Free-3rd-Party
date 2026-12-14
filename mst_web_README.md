# MST Web

A tiny **local web interface** for writing crank/cam patterns to the
**MST-9000** ECU signal simulator over USB (CH341). It is the browser
front-end to the same job `mst_send.py` does on the command line, using the
identical CH341 write + verify engine — plus a short delay before verify that
eliminates the false "EEPROM read failed" message.

> **It runs on the PC that has the MST plugged in.** The tool talks to the MST
> through the CH341 USB adapter, so it cannot be hosted on the internet — the
> page is served at `http://localhost:8765` on the local machine only.

![MST Web interface](mst_web_screenshot.png)

## Files

| File | Purpose |
|---|---|
| `mst_web.py` | The whole app: a stdlib HTTP server + the write/verify engine. No third-party packages. |
| `MST Web.bat` | Double-click launcher (Windows). Starts the server and opens the browser. |

It reuses the same support files the other tools use, expected in the **same folder**:

- `CH341DLLA64.DLL` — the WCH CH341 library (not included; from WCH).
- The pattern files, e.g. `ford64_crank_cam.bin`, `ford64_square.bin`.

## Requirements

- Windows with the **CH341PAR** driver installed and **`CH341DLLA64.DLL` next to `mst_web.py`**.
- 64-bit **Python 3** (same interpreter the other scripts use). No `pip install` needed — the app uses only the Python standard library.

## Run it

1. Double-click **`MST Web.bat`** (or run `python mst_web.py`).
2. A browser tab opens at **http://localhost:8765**.
3. Pick a pattern from the dropdown.
4. Click **WRITE TO MST** (works with the MST powered on or off).
5. When it says *written and verified*, turn the MST **ON** → **F1 → READ → OUT** → **turn the speed up**.

Keep the console window open while you use it; closing it stops the server.

## How it works

- **Server:** Python's built-in `http.server` listens on `127.0.0.1:8765` (localhost only — not exposed to the network).
- **`GET /`** serves one self-contained HTML page. The pattern dropdown is filled by scanning the script's folder for **2048-byte** `.bin` files (a 24C16 image is exactly 2048 bytes, so oversized files like BIOS dumps are ignored). `ford64_crank_cam.bin` and `ford64_square.bin` are listed first.
- **`POST /write`** (body `file=<name>`) runs the write:
  1. Load `CH341DLLA64.DLL` via `ctypes`.
  2. `CH341OpenDevice` → `CH341WriteEEPROM(0, ID_24C16=4, addr 0, 2048 bytes)` → `CH341CloseDevice`.
  3. **Wait 0.6 s** so the 24C16 finishes its write cycle. *(This is the fix for the false "read failed" — the old immediate read-back raced the chip's write cycle.)*
  4. Re-open, `CH341ReadEEPROM` the 2048 bytes back, and compare byte-for-byte.
  5. Return JSON `{ok, msg}`; the page shows green on pass, red with a byte-diff count on mismatch.

### MST power during writes

The 24C16 sits on an I²C bus shared by the CH341 (USB) and the MST's ATmega.
In practice, writing works with the MST powered **on or off**, and every write
is read back and verified so a write that didn't take is caught. (We originally
expected the MST to have to be off; bench testing showed it works either way.)

### Endpoints

| Method | Path | Returns |
|---|---|---|
| GET | `/` | the HTML page |
| POST | `/write` | `{"ok": bool, "msg": str}` |

## .bin format

See the main project README — a 2048-byte 24C16 image: a 1-byte-per-phase table
(`0x001`–`0x383`), 16-bit big-endian end phase at `0x384`, active-low phase bytes
(bits 0–1 = CH1/CH2 digital, bits 2–7 = CH3/CH4/CH5 VR ± halves).
