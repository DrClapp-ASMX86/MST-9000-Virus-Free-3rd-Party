"""
mst_bin.py - build MST-9000 waveform .bin files without the vendor software.

Format (decoded 2026-11-29, see project doc claude/mst9000-bin-format.md):
  2048 bytes.
  [0x000]          constant header byte (HEADER, below)
  [0x001..0x383]   phase table, 1 byte per phase, phase N at offset N (max 899)
  [0x384..0x385]   end phase, 16-bit big-endian
  [0x386..0x7FF]   filler (vendor writes random bytes; we write 0xFF)
Phase byte is active-low (bit cleared = output on):
  bit0 CH1, bit1 CH2, bit2/3 CH3 +/-, bit4/5 CH4 +/-, bit6/7 CH5 +/-

Usage:
  python mst_bin.py ford64            -> ford64_crank_cam.bin  (original 6.4 engine)
  python mst_bin.py ford64 --cam-tooth 48 --out myfile.bin
  python mst_bin.py show file.bin      -> print the pattern as text
"""
import argparse
import sys

SIZE = 2048
MAX_PHASE = 899
END_OFS = 0x384
HEADER = 0xFF  # TODO confirm byte 0 from a vendor file (it never changed in tests)

BITS = {
    "CH1": 0, "CH2": 1,
    "CH3+": 2, "CH3-": 3,
    "CH4+": 4, "CH4-": 5,
    "CH5+": 6, "CH5-": 7,
}


class Pattern:
    def __init__(self, phases):
        if not 1 <= phases <= MAX_PHASE:
            raise ValueError("phases must be 1..%d" % MAX_PHASE)
        self.phases = phases
        self.on = [set() for _ in range(phases + 1)]  # index 1..phases

    def set(self, phase, *outputs):
        for o in outputs:
            self.on[phase].add(o)

    def ac_cycle(self, ch, phase):
        """One VR-style cycle on CH3/4/5: + half in `phase`, - half in `phase+1`
        (same thing the vendor editor does on one click)."""
        self.set(phase, ch + "+")
        self.set(phase + 1, ch + "-")

    def to_bytes(self):
        b = bytearray([0xFF] * SIZE)
        b[0] = HEADER
        for p in range(1, self.phases + 1):
            v = 0xFF
            for o in self.on[p]:
                v &= ~(1 << BITS[o]) & 0xFF
            b[p] = v
        b[END_OFS] = (self.phases >> 8) & 0xFF
        b[END_OFS + 1] = self.phases & 0xFF
        return bytes(b)


def from_bytes(data):
    phases = (data[END_OFS] << 8) | data[END_OFS + 1]
    p = Pattern(phases)
    for n in range(1, phases + 1):
        for name, bit in BITS.items():
            if not (data[n] >> bit) & 1:
                p.on[n].add(name)
    return p


def ford64(cam_tooth=48, crank_ch="CH3", cam_ch="CH4"):
    """Ford 6.0/6.4 diesel: 60-2 crank wheel, one cam pulse per 720 deg.
    CMP falling edge (+ to - crossing) on crank tooth `cam_tooth` of 58
    (11th tooth before the gap = 48), first crank revolution.
    Each tooth slot = 2 phases, so 720 deg = 2 x 60 x 2 = 240 phases."""
    p = Pattern(240)
    for rev in range(2):
        for tooth in range(1, 59):  # teeth 1..58, slots 59-60 are the gap
            ph = rev * 120 + (tooth - 1) * 2 + 1
            p.ac_cycle(crank_ch, ph)
    cam_ph = (cam_tooth - 1) * 2 + 1
    p.ac_cycle(cam_ch, cam_ph)
    return p


def show(p):
    names = ["CH1", "CH2", "CH3", "CH4", "CH5"]
    print("end phase:", p.phases)
    for ch in names:
        row = []
        for n in range(1, p.phases + 1):
            s = p.on[n]
            if ch in ("CH1", "CH2"):
                row.append("#" if ch in s else ".")
            else:
                row.append("+" if ch + "+" in s else ("-" if ch + "-" in s else "."))
        line = "".join(row)
        print("%s  %s" % (ch, line))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("ford64")
    f.add_argument("--cam-tooth", type=int, default=48)
    f.add_argument("--out", default="ford64_crank_cam.bin")
    s = sub.add_parser("show")
    s.add_argument("file")
    a = ap.parse_args()
    if a.cmd == "ford64":
        p = ford64(a.cam_tooth)
        open(a.out, "wb").write(p.to_bytes())
        print("wrote", a.out)
        show(p)
    else:
        show(from_bytes(open(a.file, "rb").read()))


if __name__ == "__main__":
    sys.exit(main())
