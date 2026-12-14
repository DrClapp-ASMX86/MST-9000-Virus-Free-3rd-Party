# MST-9000 Tools — Unofficial / Third-Party

> **Disclaimer:** This is an independent, third-party project. It is **not affiliated with, authorized, or endorsed by** the manufacturer or sellers of the MST-9000. It contains **no vendor software or binaries** — you supply WCH's CH341 driver yourself. Provided as-is, with no warranty.

Open replacement software for the **MST-9000 ECU signal simulator**. It writes
custom crank/cam waveforms to the unit's 24C16 EEPROM over USB (CH341) — no
vendor software, and no PC needed during playback.

## Screenshot

![MST Studio](mst_studio_screenshot.png)

*MST Studio — build and edit the crank/cam waveform, choose the output channel, pick the CH341 device, and write it to the MST over USB. (The lighter browser writer is covered in [mst_web_README.md](mst_web_README.md).)*

## What's here

| File | What it does |
|---|---|
| `mst_web.py` / `MST Web.bat` | **Local web interface** (browser) to write a pattern to the MST. See `mst_web_README.md`. |
| `mst_studio.py` / `MST Studio.bat` | Desktop GUI: read, write + verify, dump the EEPROM; waveform editor; presets; live Siglent scope readout. |
| `mst_bin.py` | Command-line builder for MST `.bin` files (`python mst_bin.py ford64`). |
| `mst_send.py` / `mst_send.bat` | Headless write + verify of `ford64_square.bin`. |
| `ford64_crank_cam.bin` | Ford 6.4 crank 60-2 on CH3 + cam on CH4 (VR/AC). **The one to use.** MD5 `7430455b658e3783b9e8170c8d0a6dc8` |
| `ford64_square.bin` | Same 60-2 + cam on CH1/CH2 (digital square). |
| `test_*.bin` | Small diagnostic patterns. |

## Requirements

- Windows, 64-bit **Python 3**.
- WCH **CH341PAR** driver installed, and **`CH341DLLA64.DLL` placed next to the scripts**. Both come from WCH and are **not** included here.

## Make the MST play a custom waveform

1. **Write the chip** — the MST can be powered **on or off**; every write is read back and verified, so a bad write is caught. (The tools pause briefly before the verify read so the 24C16 finishes its write cycle — no more false "read failed".)
2. Power the MST **ON**.
3. Press **F1** (lands on Monitor), then **READ**, then **OUT**.
4. **Turn the speed up a lot.** The MST gives no sign it is playing and defaults to ~10 Hz, where a VR signal looks flat.

Verified on a scope: 60-2 with missing-tooth gap on CH3, ~293 Hz, 20–28 V pk-pk (amplitude rises with speed, like a real VR sensor).

## .bin format (2048-byte 24C16 image)

| Offset | Meaning |
|---|---|
| `0x000` | Constant `0xFF` |
| `0x001`-`0x383` | Phase table, 1 byte per phase (phase N at offset N, max 899) |
| `0x384`-`0x385` | End phase, 16-bit big-endian |
| `0x386`-`0x7FF` | Filler (unused; written as `0xFF`) |

Phase byte is **active-low** (bit clear = output on, blank = `0xFF`): bit 0 = CH1, bit 1 = CH2 (digital); bits 2/3, 4/5, 6/7 = CH3, CH4, CH5 ± halves (VR). VR: one tooth = + half in phase N, − half in phase N+1.
