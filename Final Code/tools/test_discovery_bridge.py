"""The fake App Socket Bridge of test_discovery.py (TCP, unicast and broadcast), for other tests."""
import socket, struct, select, threading


class Bridge:
    def __init__(self, ports):        # node -> tcp port
        self.ports, self.cli, self.srv = ports, {n: [] for n in ports}, {}
        for n, p in ports.items():
            s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", p)); s.listen(4); self.srv[s] = n
        self.bufs = {}; self.sent = 0
        threading.Thread(target=self.loop, daemon=True).start()
    def fr(self, b): return len(b).to_bytes(4, "big") + b
    def loop(self):
        while True:
            r, _, _ = select.select(list(self.srv) + list(self.bufs), [], [], 0.1)
            for s in r:
                if s in self.srv:
                    n = self.srv[s]; c, _ = s.accept(); self.cli[n].append(c); self.bufs[c] = (n, bytearray())
                    c.sendall(self.fr(struct.pack(">BBHBI", 0x80, n % 1000 if n < 255 else 7, 1000, 16, 16000000)))
                    continue
                n, buf = self.bufs[s]
                try: ch = s.recv(65536)
                except OSError: ch = b""
                if not ch:
                    del self.bufs[s]; self.cli[n].remove(s); continue
                buf += ch
                while len(buf) >= 4 and len(buf) >= 4 + int.from_bytes(buf[:4], "big"):
                    k = int.from_bytes(buf[:4], "big"); body = bytes(buf[4:4 + k]); del buf[:4 + k]
                    if body[0] != 1: continue
                    ref, dest = struct.unpack(">IB", body[1:6]); data = body[6:]
                    self.sent += 1
                    src = n if n < 255 else 7
                    for m, cl in self.cli.items():
                        mid = m if m < 255 else 7
                        if m == n or (dest != 255 and dest != mid): continue
                        for c in cl: c.sendall(self.fr(bytes([0x81, src]) + data))
                    s.sendall(self.fr(struct.pack(">BIB", 0x82, ref, dest)))

