# MST Web - local browser interface to write crank/cam patterns to the MST-9000
# over USB (CH341). Same engine as mst_send.py, plus a verify-delay that fixes
# the false "read failed". Stdlib only - no pip installs.
# Open http://localhost:8765  (runs on THIS PC; it needs the USB adapter).
import ctypes, os, glob, json, time, threading, webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
SIZE, ID_24C16, PORT = 2048, 4, 8765
PREFERRED = ["ford64_crank_cam.bin", "ford64_square.bin"]

def list_bins():
    found = []
    for p in glob.glob(os.path.join(HERE, "*.bin")) + glob.glob(os.path.join(HERE, "*.BIN")):
        try:
            if os.path.getsize(p) == SIZE:   # only real 24C16 images (2048 bytes)
                found.append(os.path.basename(p))
        except OSError:
            pass
    found = sorted(set(found), key=str.lower)
    head = [f for f in PREFERRED if f in found]
    tail = [f for f in found if f not in PREFERRED]
    return head + tail

def write_mst(binname):
    if os.sep in binname or (os.altsep and os.altsep in binname):
        return False, "bad file name"
    path = os.path.join(HERE, binname)
    if not os.path.isfile(path):
        return False, "%s not found" % binname
    data = open(path, "rb").read()
    if len(data) != SIZE:
        return False, "%s is %d bytes, expected %d" % (binname, len(data), SIZE)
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
            raise RuntimeError("MST not found on USB. Is the CH341 plugged in and the MST powered OFF?")
    # WRITE
    _open()
    try:
        wbuf = (ctypes.c_ubyte * SIZE).from_buffer_copy(data)
        if not dll.CH341WriteEEPROM(0, ID_24C16, 0, SIZE, wbuf):
            raise RuntimeError("EEPROM write failed")
    finally:
        dll.CH341CloseDevice(0)
    time.sleep(0.6)   # let the 24C16 finish its write cycle before verify (kills the false 'read failed')
    # VERIFY
    _open()
    try:
        rbuf = (ctypes.c_ubyte * SIZE)()
        if not dll.CH341ReadEEPROM(0, ID_24C16, 0, SIZE, rbuf):
            raise RuntimeError("EEPROM read-back failed")
    finally:
        dll.CH341CloseDevice(0)
    if bytes(rbuf) == data:
        return True, "%s written and verified (%d bytes) to the MST 24C16." % (binname, SIZE)
    diff = sum(1 for a, b in zip(bytes(rbuf), data) if a != b)
    return False, "Verify mismatch: %d of %d bytes differ. Is the MST powered OFF and the USB solid?" % (diff, SIZE)

PAGE = """<!doctype html><html><head><meta charset=utf-8>
<title>MST Web</title><meta name=viewport content="width=device-width,initial-scale=1">
<style>
 body{font-family:Segoe UI,Arial,sans-serif;background:#0f1724;color:#e8eef7;margin:0;padding:24px}
 .card{max-width:560px;margin:0 auto;background:#17202e;border:1px solid #2a3a50;border-radius:14px;padding:24px}
 h1{font-size:22px;margin:0 0 4px} .sub{color:#9fb3c8;margin:0 0 20px;font-size:14px}
 label{display:block;font-size:14px;color:#9fb3c8;margin:0 0 6px}
 select{width:100%;font-size:18px;padding:12px;border-radius:10px;border:1px solid #2a3a50;background:#0f1724;color:#e8eef7}
 .warn{background:#3a2a12;border:1px solid #7a5a1a;color:#ffd79a;padding:12px 14px;border-radius:10px;margin:18px 0;font-size:15px}
 button{width:100%;font-size:20px;font-weight:700;padding:16px;margin-top:8px;border:0;border-radius:12px;background:#2563eb;color:#fff;cursor:pointer}
 button:disabled{background:#3a4a63;cursor:wait}
 #out{margin-top:18px;padding:14px 16px;border-radius:10px;font-size:16px;display:none;white-space:pre-wrap}
 .ok{background:#0f2e1b;border:1px solid #1f7a44;color:#b7f3cf} .bad{background:#3a1216;border:1px solid #7a1f28;color:#ffc2c8}
</style></head><body><div class=card>
 <h1>MST Web</h1>
 <p class=sub>Write a crank/cam pattern to the MST-9000 over USB.</p>
 <label for=f>Pattern file</label>
 <select id=f>__OPTIONS__</select>
 <div class=warn><b>Before you click:</b> power the MST <b>OFF</b>. Writing only works with the MST off (its chip shares the USB bus). After it says done, turn the MST on &rarr; F1 &rarr; READ &rarr; OUT &rarr; turn the speed up.</div>
 <button id=go onclick=go()>WRITE TO MST</button>
 <div id=out></div>
</div><script>
function go(){
 var b=document.getElementById('go'),o=document.getElementById('out'),f=document.getElementById('f').value;
 b.disabled=true;b.textContent='WRITING...';o.style.display='none';
 fetch('/write',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:'file='+encodeURIComponent(f)})
 .then(r=>r.json()).then(j=>{o.style.display='block';o.className=j.ok?'ok':'bad';o.textContent=(j.ok?'\u2713 ':'\u2717 ')+j.msg;})
 .catch(e=>{o.style.display='block';o.className='bad';o.textContent='\u2717 '+e;})
 .finally(()=>{b.disabled=false;b.textContent='WRITE TO MST';});
}
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path.split("?")[0] != "/":
            self._send(404, "not found"); return
        opts = "".join("<option value=\"%s\"%s>%s</option>" % (f, (" selected" if i == 0 else ""), f)
                       for i, f in enumerate(list_bins())) or "<option>(no .bin files here)</option>"
        self._send(200, PAGE.replace("__OPTIONS__", opts))
    def do_POST(self):
        if self.path != "/write":
            self._send(404, "not found"); return
        n = int(self.headers.get("Content-Length", 0))
        q = parse_qs(self.rfile.read(n).decode("utf-8"))
        name = (q.get("file", [""])[0]).strip()
        try:
            ok, msg = write_mst(name)
        except Exception as e:
            ok, msg = False, repr(e)
        self._send(200, json.dumps({"ok": ok, "msg": msg}), "application/json")

if __name__ == "__main__":
    srv = HTTPServer(("127.0.0.1", PORT), H)
    url = "http://localhost:%d" % PORT
    print("MST Web running at", url, "- close this window to stop.")
    try:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    except Exception:
        pass
    srv.serve_forever()
