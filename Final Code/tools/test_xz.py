#!/usr/bin/env python3
"""
test_xz.py - v6.9.3 lossless compression of long files in the chat (xz / LZMA2):
  1. xz_pack / xz_unpack: text shrinks, random data and short files are left alone, damaged or oversized
     streams are refused (no decompression bomb)
  2. two real ChatCores over a fake App Socket Bridge (as test_discovery.py): a long text file, a long binary file
     that does not compress, a short file, an image - each arrives byte-identical; only the long text file went
     compressed (and in fewer bytes)
  3. the same with encryption on (compress, then seal)
    python3 tools/test_xz.py
"""
import os, sys, time, queue, tempfile, random
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["CDP_PRESENCE_S"] = "1"
import cdp_daemon as D
from pathlib import Path

ok = []
def check(name, cond, info=""):
    ok.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, info, flush=True)

# ---- 1. the functions
rng = random.Random(1)
text = ("".join(f"{i:06d} 2026-11-21 10:{i % 60:02d}:00 [MAC] Block ACKs received {rng.randint(0, 99)}, "
                f"timeouts {rng.randint(0, 9)}, queue {rng.randint(0, 30)}\n" for i in range(3000))).encode()
noise = bytes(rng.getrandbits(8) for _ in range(200_000))
z = D.xz_pack(text)
check("long text shrinks", z is not None and len(z) < 0.3 * len(text), f"{len(text)} -> {len(z) if z else None} B")
check("it unpacks to the identical bytes", z is not None and D.xz_unpack(z, len(text)) == text)
check("random data is left alone", D.xz_pack(noise) is None)
big = os.urandom(1_200_000)
t0 = time.time()
check("big incompressible file: rejected on a sample first", D.xz_pack(big) is None and time.time() - t0 < 2, f"{time.time() - t0:.2f} s")
check("only long files of kind doc/file, not images / zip / voice",
      D.xz_wanted("log.txt", "doc", 20000) and not D.xz_wanted("log.txt", "doc", 1000)
      and not D.xz_wanted("a.png", "image", 10**6) and not D.xz_wanted("a.zip", "file", 10**6)
      and not D.xz_wanted("m.cdpv", "voice", 10**6))
bad = bytearray(z); bad[len(bad) // 2] ^= 0xFF
for name, args in (("damaged stream", (bytes(bad), len(text))), ("longer than announced", (z, 1000)),
                   ("cut short", (z[:len(z) // 2], len(text)))):
    try:
        D.xz_unpack(*args); r = False
    except ValueError:
        r = True
    check(f"refused: {name}", r)
bomb = D.lzma.compress(b"\0" * (80 << 20), format=D.lzma.FORMAT_XZ)
try:
    D.xz_unpack(bomb, 0); r = False
except ValueError:
    r = True
check("refused: 80 MB of zeros in a tiny stream (decompression bomb)", r, f"{len(bomb)} B stream")

# ---- 2/3. two chat cores
import test_discovery_bridge as TB  # noqa: E402  (the fake bridge, below)


def run_pair(encrypt, base):
    os.environ["CDP_ENCRYPT"] = "1" if encrypt else "0"
    br = TB.Bridge({0: base, 1: base + 1})
    cores = {}
    for n in (0, 1):
        s = D.Session(root=tempfile.mkdtemp(prefix="cdp_xz_")); s.login(n, [], {})
        lk = D.Link(s, port=base + n); lk.start()
        ident = D.cdp_crypto.Identity() if encrypt else None
        cores[n] = (D.ChatCore(s, lk, n, identity=ident), lk, s)

    def pump(secs, until=None):
        end = time.time() + secs
        while time.time() < end:
            for c, lk, s in cores.values():
                while True:
                    try: ev = lk.events.get_nowait()
                    except queue.Empty: break
                    if ev[0] == "hello": c.on_connected(); continue
                    if ev[0] == "state": continue
                    c.on_event(ev)
                c.tick(time.time())
            if until and until(): return True
            time.sleep(0.03)
        return False
    pump(15, lambda: 1 in cores[0][0].chats and 0 in cores[1][0].chats and
         (not encrypt or (1 in cores[0][0].keys and 0 in cores[1][0].keys)))
    a, b = cores[0][0], cores[1][0]
    files = [("node1_grc.log", text, "doc"), ("capture.bin", noise, "file"), ("short.txt", b"hello " * 100, "doc"),
             ("photo.jpg", noise[:50_000], "image")]
    for name, data, kind in files:
        a.send_bytes(1, name, data)
    def arrived():                                  # all files at node 1, and node 0 has heard "sent" for each
        return (len([m for m in b.chats[0] if not m.mine and m.kind != "text"]) >= len(files)
                and all(m.status == "sent" for m in a.chats[1] if m.mine))
    pump(60, arrived)
    got = {m.name: m for m in b.chats[0] if not m.mine and m.kind != "text"}
    tag = "encrypted" if encrypt else "plain"
    for name, data, kind in files:
        m = got.get(name)
        same = m is not None and m.path and Path(m.path).read_bytes() == data
        check(f"[{tag}] {name}: arrives byte-identical", same)
    sent = {m.name: m for m in a.chats[1] if m.mine}
    check(f"[{tag}] only the long text file went compressed",
          "xz" in sent["node1_grc.log"].extra and all("xz" not in sent[n].extra for n in ("capture.bin", "short.txt",
                                                                                           "photo.jpg")),
          {n: sent[n].extra.get("xz") for n in sent})
    check(f"[{tag}] every send was delivered", all(m.status == "sent" for m in sent.values()),
          [m.status for m in sent.values()])
    log = Path(cores[0][2].dir, "chat.csv").read_text() if Path(cores[0][2].dir, "chat.csv").exists() else ""
    for c, lk, s in cores.values():
        lk.stop()


run_pair(False, 46300)
run_pair(True, 46310)
print("ALL PASS" if all(ok) else f"FAILED {ok.count(False)}")
sys.exit(0 if all(ok) else 1)
