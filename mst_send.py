# Headless MST writer: write + verify ford64_square.bin to the MST 24C16 via CH341.
# Uses the same CH341 calls as MST Studio. Run with Windows Python (see mst_send.bat).
import ctypes, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
SIZE, ID_24C16 = 2048, 4
BIN = os.path.join(HERE, "ford64_square.bin")
LOG = os.path.join(HERE, "mst_write_result.txt")

def log(m):
    print(m)
    with open(LOG, "a") as f:
        f.write(m + "\n")

open(LOG, "w").close()
try:
    data = open(BIN, "rb").read()
    if len(data) != SIZE:
        log("FAIL: %s is %d bytes, expected %d" % (BIN, len(data), SIZE)); sys.exit(1)
    dll = ctypes.WinDLL(os.path.join(HERE, "CH341DLLA64.DLL"))
    dll.CH341OpenDevice.restype = ctypes.c_void_p
    dll.CH341OpenDevice.argtypes = [ctypes.c_ulong]
    dll.CH341CloseDevice.argtypes = [ctypes.c_ulong]
    for fn in (dll.CH341ReadEEPROM, dll.CH341WriteEEPROM):
        fn.restype = ctypes.c_int
        fn.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ubyte)]
    def _open():
        h = dll.CH341OpenDevice(0)
        if h is None or h == ctypes.c_void_p(-1).value:
            raise RuntimeError("MST not found on USB. Is the CH341 plugged into the MST, and the MST powered OFF?")
    # WRITE
    _open()
    try:
        wbuf = (ctypes.c_ubyte * SIZE).from_buffer_copy(data)
        if not dll.CH341WriteEEPROM(0, ID_24C16, 0, SIZE, wbuf):
            raise RuntimeError("EEPROM write failed")
    finally:
        dll.CH341CloseDevice(0)
    # VERIFY
    _open()
    try:
        rbuf = (ctypes.c_ubyte * SIZE)()
        if not dll.CH341ReadEEPROM(0, ID_24C16, 0, SIZE, rbuf):
            raise RuntimeError("EEPROM read-back failed")
    finally:
        dll.CH341CloseDevice(0)
    if bytes(rbuf) == data:
        log("PASS: ford64_square.bin written + verified (%d bytes) to the MST 24C16 EEPROM." % SIZE)
    else:
        diff = sum(1 for a, b in zip(bytes(rbuf), data) if a != b)
        log("FAIL: verify mismatch - %d of %d bytes differ (MST powered off? solid USB?)." % (diff, SIZE)); sys.exit(1)
except Exception as e:
    log("FAIL: %r" % e); sys.exit(1)
