"""
Model test for sending emergency-parser commands unpacked.

Models Marlin's receive path: EMERGENCY_PARSER sees the raw (still packed) bytes in the serial ISR,
then MeatPack decodes them. Needs only pyserial. Run:  python3 tests/test_emergency_passthrough.py
"""
import os, sys, logging
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import serial, types
pkg = types.ModuleType('OctoPrint_MeatPack'); pkg.__path__ = [os.path.join(ROOT, 'OctoPrint_MeatPack')]; sys.modules['OctoPrint_MeatPack'] = pkg
serial.Serial.__init__ = lambda self, *a, **k: None
serial.Serial.isOpen = lambda self: True
serial.Serial.flushOutput = lambda self: None

import OctoPrint_MeatPack.packing_serial as ps

SENT = bytearray()
serial.Serial.write = lambda self, data: SENT.extend(data) or len(data)


class EP:
    """Condensed e_parser.cpp: N prefix, M<cmd>, EP_IGNORE to newline. Hit = token + space/newline."""
    CMDS = ("108", "112", "410", "524", "876")

    def __init__(s): s.st = "RESET"; s.buf = ""; s.hits = []

    def update(s, c):
        ch = chr(c).upper()
        if s.st == "IGNORE":
            if ch == "\n": s.st = "RESET"
            return
        if s.st == "RESET":
            if ch in " \n\r": return
            s.st = "N" if ch == "N" else "M" if ch == "M" else "IGNORE"; s.buf = ""; return
        if s.st == "N":
            if ch in "0123456789- ": return
            s.st = "M" if ch == "M" else "IGNORE"; s.buf = ""; return
        if s.st == "M":
            if ch in " \n":
                if s.buf in s.CMDS: s.hits.append("M" + s.buf)
                s.st = "RESET" if ch == "\n" else "IGNORE"
                return
            s.buf += ch
            if not any(x.startswith(s.buf) for x in s.CMDS): s.st = "IGNORE"


class FW:
    """ISR EP on raw bytes, then meatpack.cpp decode into lines."""
    TBL = list("0123456789. \nGX") + ["\0"]

    def __init__(s):
        s.ep = EP(); s.active = False; s.cmd_count = 0; s.cmd_next = False
        s.full = 0; s.second = 0; s.line = ""; s.lines = []; s.reports = []

    def out(s, c):
        ch = chr(c)
        if ch == "\n":
            if s.line: s.lines.append(s.line)   # empty lines are ignored by the queue
            s.line = ""
        else:
            s.line += ch

    def inner(s, c):
        if not s.active: return s.out(c)
        if not s.full:
            lo, hi = c & 15, (c >> 4) & 15
            lit1, lit2 = lo == 15, hi == 15
            if lit1:
                s.full += 1
                if lit2: s.full += 1
                else: s.second = ord(s.TBL[hi])
            else:
                s.out(ord(s.TBL[lo]))
                if s.TBL[lo] != "\n":
                    if lit2: s.full += 1
                    else: s.out(ord(s.TBL[hi]))
        else:
            s.out(c)
            if s.second: s.out(s.second); s.second = 0
            s.full -= 1

    def rx(s, data):
        for c in data:
            s.ep.update(c)                      # ISR: raw byte
            if c == 0xFF:
                if s.cmd_count: s.cmd_next = True; s.cmd_count = 0
                else: s.cmd_count = 1
                continue
            if s.cmd_next:
                s.cmd_next = False
                if c == 251: s.active = True
                elif c == 250: s.active = False
                if c in (251, 250, 248):
                    s.reports.append("ON" if s.active else "OFF")
                continue
            if s.cmd_count: s.inner(0xFF); s.cmd_count = 0
            s.inner(c)


def make():
    SENT.clear()
    p = ps.PackingSerial(logging.getLogger("t"))
    p._sync_pending = False; p._confirmed_sync = True; p._packing_enabled = True
    return p


def run(lines, patched=True):
    p = make()
    if not patched:
        p._wrap_emergency_line = lambda l: l
        p._process_line_bytes = lambda l: ps.mp.pack_line(l.decode())
    fw = FW(); fw.rx(bytes([255, 255, 251]))        # host enabled packing at sync
    fw.reports.clear()
    for l in lines: p.write(l)
    fw.rx(bytes(SENT))
    return p, fw


L = [b"N1 G1 X10.5 Y20 F3000*10\n", b"N2 M876 S0*99\n", b"N3 G1 X1.25 E4\n", b"M108\n",
     b"M410\n", b"N9 M117 hello\n", b"G28\n", b"M876 P1\n", b"N11 M8760\n"]

p, fw = run(L, patched=False)
print("UNPATCHED  EP hits:", fw.ep.hits)
assert fw.ep.hits == [], fw.ep.hits

p, fw = run(L)
print("PATCHED    EP hits:", fw.ep.hits)
print("decoded lines:", fw.lines)
assert fw.ep.hits == ["M876", "M108", "M410"], fw.ep.hits
assert len(fw.lines) == 9, fw.lines
assert fw.lines[1] == "N2 M876 S0*99" and fw.lines[3] == "M108" and fw.lines[5] == "N9 M117 hello"
assert fw.active, "packing must be re-enabled afterwards"
assert list(p._expected_reports) == ["OFF", "ON"] * 3   # M876 P1 and M8760 are not emergency commands

# Firmware's toggle reports are swallowed, not resynced
res = []
for r in fw.reports:
    line = f"[MP] PV01 {r} ESP\n".encode()
    serial.Serial.readline = lambda self, **k: line
    out = p.readline()
    res.append((r, out, p._sync_pending, p._confirmed_sync))
print(res)
assert all(o == b"" and not sp and cs for _, o, sp, cs in res)
assert not p._expected_reports

# Unexpected report -> falls back to the normal resync path
p = make(); p._wrap_emergency_line(b"M108\n")
serial.Serial.readline = lambda self, **k: b"[MP] PV01 ON ESP\n"
p.readline()
assert not p._expected_reports
print("ALL OK")
