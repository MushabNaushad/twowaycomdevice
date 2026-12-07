#!/usr/bin/env python3
"""
sim_v7_logs.py - two nodes of THIS package (real MAC, real framer, real Session Logger from the .grc) on a simulated
half-duplex channel, writing the same session folders a real test run writes. Use it to try cdp_analyze.py without
radios, or to see how a settings change acts on the MAC/ARQ logic.

    python3 tools/sim_v7_logs.py --out sim_logs                 # ~60 s of traffic, both directions
    python3 tools/sim_v7_logs.py --out sim_logs --set CDP_MAC_P=0.3 --seconds 90
    python3 cdp_analyze.py sim_logs

What is real: epy_csma (MAC + ARQ), epy_block_0_0_1 (framer), epy_logger (the CSV files), the frame descriptions
(h, MAC and bridge fields) and the deframer event format. What is simulated:
  - the radio channel (loss pattern of the 19 Oct session: acquisition in the first preamble, mean 3.73 ms;
    10 % loss in burst position 2, 6 % later; half duplex; RX blanking after the own burst), see test_arq_v692.py
  - the deframer (a lost frame is either missed - no row - or a CRC failure row, as on the radio)
  - the socket bridge and the chat app (segments 'S' with mid / seg / segs, chat items with an id, datagrams 'U')
  - the PC clocks: node 2's clock is set off by --offset seconds (default 0.8), as two unsynchronised PCs are
"""
import argparse
import collections
import contextlib
import io
import json
import os
import shutil
import struct
import sys
import time
import types
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import epy_harness as H  # noqa: E402  (puts grstub first on sys.path)
import pmt  # noqa: E402

sys.path.insert(0, str(ROOT))
import cdp_settings  # noqa: E402

SR = 1e6
SPB = 32
TX_LAT, DEC_LAT, GATE_GUARD, ACQ_MEAN = 0.0073, 0.001, 0.0132, 0.00373
P_POS, P_LATER = {1: 0.10}, 0.06
P_CRC_OF_NOISE = 0.8          # a frame lost to noise after acquisition shows up as a CRC failure (else: missed)
CHUNK = 1024
EPOCH = 1795000000.0          # simulated wall clock (Nov 2026)
MSS = 1000
CHAT_COLS = ["t", "dir", "peer", "id", "kind", "name", "bytes", "ref", "dur_s", "kBps", "age_s", "res", "size",
             "xz", "enc"]


class Sim:
    now = 0.0


class Clock:
    """the time module as one node's blocks see it: simulated time + this PC's clock offset"""

    def __init__(self, offset):
        self.offset = offset

    def time(self):
        return EPOCH + Sim.now + self.offset

    def strftime(self, fmt, t=None):
        return time.strftime(fmt, time.localtime(self.time() if t is None else t))

    def __getattr__(self, n):
        return getattr(time, n)


def node_classes(clock, bus):
    """fresh MAC / framer / logger classes whose debug bus and clock belong to one node"""
    out = []
    for name, fast in (("epy_csma", False), ("epy_block_0_0_1", None), ("epy_logger", None),
                       ("epy_block_0_0_0", None)):
        cls = H.load(name, fast=fast)
        g = cls.__init__.__globals__
        g["_bus"] = lambda b=bus: b
        g["_time"] = clock
        out.append(cls)
    return out


def setting(k, cast=float):
    return cast(float(os.environ.get(k) or cdp_settings.DEFAULT[k]))


class Node:
    def __init__(self, nid, peer, chan, folder, offset, rng):
        self.id, self.peer, self.chan, self.dir, self.rng = nid, peer, chan, folder, rng
        self.clock = Clock(offset)
        self.bus = types.SimpleNamespace(events=collections.deque(), sources={})
        MAC, FR, LOG, DEF = node_classes(self.clock, self.bus)
        self.frame_info = DEF.__init__.__globals__["_frame_info"]
        self._emit_deframer = DEF.__init__.__globals__["_emit"]
        kw = dict(samp_rate=SR, samples_per_byte=SPB, my_id=nid, dest_id=255, burst_m=setting("CDP_ARQ_M", int),
                  window_n=setting("CDP_ARQ_N", int), txop_limit_s=setting("CDP_MAC_TXOP"),
                  p_persist=setting("CDP_MAC_P"), slot_s=setting("CDP_MAC_SLOT"), sifs_s=setting("CDP_MAC_SIFS"),
                  turnaround_s=setting("CDP_MAC_TURN"), difs_s=setting("CDP_MAC_DIFS"),
                  cw_min=setting("CDP_MAC_CWMIN", int), cw_max=setting("CDP_MAC_CWMAX", int),
                  k_max=setting("CDP_MAC_KMAX", int), retry_limit=setting("CDP_MAC_RETRY", int),
                  ba_timeout_s=setting("CDP_MAC_BA_TO"), phy_preamble_len=128, phy_fec=31, phy_buffer_size=4096,
                  phy_max_payload=2048, tx_mute=0, iio_uri="none", gate_guard_s=GATE_GUARD, verbose=0,
                  stats_every_s=0, udp_queue=setting("CDP_UDP_QUEUE", int))
        if "first_pre_len" in MAC.__init__.__code__.co_varnames:          # v6.9.2+ MAC (B): from the settings
            kw.update(first_pre_len=-1, dup_after=-1, window_ba=-1, pre_in=-1)
        with contextlib.redirect_stdout(io.StringIO()):
            self.mac = MAC(**kw)
            self.fr = FR(src_id=nid, dest_id=255, preamble_len=128, max_payload_len=2048, buffer_size=4096, fec=31,
                         interleave=1, samples_per_byte=SPB, verbose=0)
            self.log = LOG(my_id=nid, log_dir=str(folder), flush_s=0.5, idle_every_s=10.0)
            self.log.threaded = False
        self.last_payload, self._pend = {}, b""
        self.mac.route("to_phy", self._to_framer)
        self.fr.route("pdu_out", self._from_framer)
        self.mac.route("pdu_out", lambda m: chan.on_air(self, m))
        self.mac.route("app_out", self._app_out)
        self.mac.route("tx_status", self._status)
        self.on_air, self.blank, self.pos = [], [], 0
        # emulated socket bridge + chat app
        self.mid = int(rng.integers(1, 1 << 30))
        self.ref = 0
        self.tx_msgs = {}         # mid -> record
        self.rx_msgs = {}         # (src, mid) -> record
        self.useq = 0
        self.last_udp = None
        self.chat_rows = []
        self.t0_session = None

    def _to_framer(self, msg):
        self._pend = bytes(pmt.u8vector_elements(pmt.cdr(msg)))           # the MAC frame (PHY payload)
        self.fr._handlers["msg_in"](msg)

    def _from_framer(self, msg):
        g = lambda k: pmt.to_long(pmt.dict_ref(pmt.car(msg), pmt.intern(k), pmt.from_long(0)))
        self.last_payload[(g("msg_id"), g("plen"))] = self._pend          # the channel delivers these bytes
        self.mac._handlers["phy_in"](msg)

    # ---- start / logs
    def start(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.mac.start()
            self.log.start()
        self.t0_session = self.clock.time() - 3.0             # the daemon started ~3 s before the flowgraph

    def emit(self, blk, k, **kw):
        self._emit_deframer(blk, k, **kw)

    def chat(self, **kw):
        kw["t"] = round(self.clock.time() - self.t0_session, 3)
        self.chat_rows.append([kw.get(c, "") for c in CHAT_COLS])

    def now_us(self):
        return int(self.clock.time() * 1e6)

    # ---- app side: send a chat item / datagram
    def send_item(self, kind, name, size):
        cid = "%010x" % int(self.rng.integers(0, 1 << 40))
        hdr = json.dumps({"id": cid, "kind": kind, "name": name, "size": size}).encode() + b"\n"
        data = hdr + bytes(self.rng.integers(0, 256, size, dtype=np.uint8))
        self.mid = (self.mid + 1) & 0xFFFFFFFF
        self.ref += 1
        mid, ref, n = self.mid, self.ref, -(-len(data) // MSS)
        self.tx_msgs[mid] = {"ref": ref, "cid": cid, "kind": kind, "name": name, "size": size, "bytes": len(data),
                             "n": n, "acked": set(), "t0": self.clock.time(), "data": data, "sent": collections.Counter(),
                             "resent": 0, "done": False}
        self.chat(dir="tx", peer=self.peer, id=cid, kind=kind, name=name, bytes=len(data), ref=ref, res="queued",
                  size=size, enc=0)
        self.emit("bridge", "msg_submit", mid=mid, ref=ref, dst=self.peer, bytes=len(data), segs=n, queued_segs=n)
        for i in range(n):
            self._send_seg(mid, i)

    def _send_seg(self, mid, i):
        m = self.tx_msgs[mid]
        body = struct.pack(">BIHHQ", 0x53, mid, i, m["n"], self.now_us()) + m["data"][i * MSS:(i + 1) * MSS]
        m["sent"][i] += 1
        meta = pmt.make_dict()
        for k, v in (("dest_id", self.peer), ("app_ref", mid & 0x7FFFFFFF), ("app_seg", i)):
            meta = pmt.dict_add(meta, pmt.intern(k), pmt.from_long(v))
        self.mac._handlers["app_in"](pmt.cons(meta, pmt.init_u8vector(len(body), list(body))))

    def send_datagram(self, size):
        self.useq = (self.useq + 1) & 0xFFFF
        body = struct.pack(">BHQ", 0x55, self.useq, self.now_us()) + bytes(size)
        meta = pmt.dict_add(pmt.dict_add(pmt.make_dict(), pmt.intern("dest_id"), pmt.from_long(self.peer)),
                            pmt.intern("noack"), pmt.from_long(1))
        self.emit("bridge", "udp_tx", dst=self.peer, useq=self.useq, bytes=size, tx_us=self.now_us())
        self.mac._handlers["app_in"](pmt.cons(meta, pmt.init_u8vector(len(body), list(body))))

    def _status(self, d):
        g = lambda k: pmt.to_long(pmt.dict_ref(d, pmt.intern(k), pmt.from_long(-1)))
        st = pmt.symbol_to_string(pmt.dict_ref(d, pmt.intern("status"), pmt.PMT_NIL))
        mid = next((x for x in self.tx_msgs if x & 0x7FFFFFFF == g("app_ref")), None)
        if mid is None:
            return
        m, seg = self.tx_msgs[mid], g("app_seg")
        if st == "acked":
            m["acked"].add(seg)
            if len(m["acked"]) == m["n"] and not m["done"]:
                m["done"] = True
                dur = self.clock.time() - m["t0"]
                self.emit("bridge", "msg_tx", mid=mid, ref=m["ref"], dst=self.peer, bytes=m["bytes"], segs=m["n"],
                          acked=m["n"], frames_tx=sum(m["sent"].values()), resent=m["resent"], dur_s=round(dur, 3),
                          kBps=round(m["bytes"] / max(dur, 1e-3) / 1e3, 2), res="ok")
                self.chat(dir="tx", peer=self.peer, id=m["cid"], kind=m["kind"], name=m["name"], bytes=m["bytes"],
                          ref=m["ref"], dur_s=round(dur, 3), kBps=round(m["bytes"] / max(dur, 1e-3) / 1e3, 2),
                          res="sent", size=m["size"], enc=0)
        elif st == "dropped" and not m["done"]:           # the bridge sends a dropped segment again
            m["resent"] += 1
            self.emit("bridge", "seg_resend", mid=mid, seg=seg, why="dropped", resent=m["resent"])
            self._send_seg(mid, seg)

    def _app_out(self, msg):
        meta, body = pmt.car(msg), bytes(pmt.u8vector_elements(pmt.cdr(msg)))
        src = pmt.to_long(pmt.dict_ref(meta, pmt.intern("src_id"), pmt.from_long(-1)))
        now = self.clock.time()
        if body[:1] == b"U":
            _, useq, tx_us = struct.unpack(">BHQ", body[:11])
            iat = None if self.last_udp is None else round(1e3 * (now - self.last_udp[1]), 2)
            gap = 0 if self.last_udp is None else ((useq - self.last_udp[0]) & 0xFFFF) - 1
            self.last_udp = (useq, now)
            self.emit("bridge", "udp_rx", src=src, useq=useq, bytes=len(body) - 11, tx_us=tx_us,
                      owd_ms=round(1e3 * now - tx_us / 1e3, 2), iat_ms=iat, gap=gap,
                      mac_sn=pmt.to_long(pmt.dict_ref(meta, pmt.intern("mac_seq"), pmt.from_long(-1))))
            return
        if body[:1] != b"S":
            return
        _, mid, idx, cnt, tx_us = struct.unpack(">BIHHQ", body[:17])
        r = self.rx_msgs.setdefault((src, mid), {"parts": {}, "t0": now, "done": False, "dups": 0, "owd": []})
        if idx in r["parts"]:
            r["dups"] += 1
            return
        r["parts"][idx] = body[17:]
        r["owd"].append(1e3 * now - tx_us / 1e3)
        if len(r["parts"]) == cnt and not r["done"]:
            r["done"] = True
            data = b"".join(r["parts"][i] for i in range(cnt))
            h = json.loads(data.split(b"\n", 1)[0])
            dur = now - r["t0"]
            self.emit("bridge", "msg_rx", src=src, mid=mid, bytes=len(data), segs=cnt, got=cnt, dups=r["dups"],
                      dur_s=round(dur, 3), kBps=round(len(data) / max(dur, 1e-3) / 1e3, 2),
                      owd_first_ms=round(r["owd"][0], 2), owd_max_ms=round(max(r["owd"]), 2), res="ok")
            self.chat(dir="rx", peer=src, id=h["id"], kind=h["kind"], name=h["name"], bytes=len(data),
                      res="received", size=h["size"], enc=0, age_s=round(now - r["t0"], 3))

    # ---- RX blanking bookkeeping (as test_arq_v692.py)
    def blanked_at(self, t):
        return any(a <= t < b for a, b in self.blank[-50:])

    def rx_on_since(self, t0, t1):
        if self.blanked_at(t1):
            return None
        last = t0
        for a, b in self.blank[-50:]:
            if b > t0 and a < t1:
                last = max(last, b)
        return last

    def transmitting(self, a, b):
        return any(x < b and a < y for x, y in self.on_air[-50:])

    def finish(self, session_info):
        with contextlib.redirect_stdout(io.StringIO()):
            self.log.stop()
        with open(self.dir / "chat.csv", "w") as f:
            import csv
            w = csv.writer(f)
            w.writerow(CHAT_COLS)
            w.writerows(self.chat_rows)
        info = {"t0": round(self.t0_session, 3), "started": self.clock.strftime("%Y-%m-%d %H:%M:%S",
                                                                                 self.t0_session),
                "host": f"sim-pc{self.id}", "node": self.id, **session_info}
        (self.dir / "session.json").write_text(json.dumps(info, indent=1))
        for f in ("settings.txt", "VERSION"):
            if (ROOT / f).exists():
                shutil.copy2(ROOT / f, self.dir / f)
        (self.dir / "daemon.log").write_text("simulated session (tools/sim_v7_logs.py)\n")


class Channel:
    def __init__(self, rng):
        self.rng, self.pending, self.air, self.nodes = rng, [], [], []

    def on_air(self, node, msg):
        meta = pmt.car(msg)
        raw = bytes(pmt.u8vector_elements(pmt.cdr(msg)))
        g = lambda k: pmt.to_long(pmt.dict_ref(meta, pmt.intern(k), pmt.from_long(0)))
        pre = len(raw) - len(raw.lstrip(b"\xff"))
        now = node.mac._t
        if node.on_air and node.on_air[-1][1] > now:
            start, first = node.on_air[-1][1], False
        else:
            start, first = now + TX_LAT, True
            node.pos = 0
        end = start + len(raw) * SPB / SR
        node.on_air.append((start, end))
        pos = node.pos
        node.pos += 1
        peer = next(n for n in self.nodes if n is not node)
        self.air.append((end, node, peer, start, end, start + pre * SPB / SR, first, pos, g("msg_id"), g("plen"),
                         g("dest_id"), None, raw))

    def _judge(self, node, peer, start, end, sync_t, first, pos, msg_id, plen, dst, _, raw):
        payload = node.last_payload.get((msg_id, plen))
        why = None
        if peer.transmitting(start, end):
            why = "half duplex"
        elif first:
            on = peer.rx_on_since(start, sync_t)
            if self.rng.exponential(ACQ_MEAN) > (0.0 if on is None else sync_t - on):
                why = "acquisition"
        elif self.rng.random() < P_POS.get(pos, P_LATER):
            why = "noise"
        hdr_bits = 3 * 31
        cbits = hdr_bits + -(-((plen + 4) * 8) // 26) * 31
        t_rx = end + DEC_LAT
        if why == "noise" and self.rng.random() < P_CRC_OF_NOISE:
            self.pending.append((t_rx, peer, ("crc_fail", dict(len=plen, src=node.id, dst=dst, msg_id=msg_id,
                                                              fec=int(self.rng.integers(8, 40)), cbits=cbits))))
            return
        if why:
            return
        fec = int(self.rng.binomial(cbits, 3e-4))
        self.pending.append((t_rx, peer, ("ok", dict(len=plen, src=node.id, dst=dst, msg_id=msg_id, fec=fec,
                                                     cbits=cbits, payload=payload))))

    def deliver(self, t):
        done = [f for f in self.air if f[0] <= t]
        self.air = [f for f in self.air if f[0] > t]
        for f in done:
            self._judge(*f[1:])
        due = sorted([p for p in self.pending if p[0] <= t], key=lambda p: p[0])
        self.pending = [p for p in self.pending if p[0] > t]
        for t_rx, node, (res, d) in due:
            Sim.now = t_rx
            payload = d.pop("payload", None)
            info = node.frame_info(payload) if (res == "ok" and payload is not None) else {}
            node.emit("deframer", "train", rho=round(float(self.rng.uniform(0.8, 0.99)), 3), terr=0,
                      serr=0 if res == "ok" else int(self.rng.integers(0, 2)), bit=0, ok=1)
            node.emit("deframer", "frame", res=res, fec_hdr=0, cuts=0, bit=0, near_train=1, **d, **info)
            if res == "ok" and payload is not None:
                md = pmt.make_dict()
                for k, v in (("src_id", d["src"]), ("dest_id", d["dst"]), ("msg_id", d["msg_id"]),
                             ("fec_corrected", d["fec"])):
                    md = pmt.dict_add(md, pmt.intern(k), pmt.from_long(v))
                node.mac._handlers["rx_in"](pmt.cons(md, pmt.init_u8vector(len(payload), list(payload))))


def schedule(seconds):
    """(t, node index, action, arg): the traffic of a test run"""
    ev = [(1.0, 0, "item", ("text", "", 120)), (1.5, 1, "item", ("text", "", 80)),
          (3.0, 0, "item", ("image", "photo_1.jpg", 24000)), (12.0, 1, "item", ("image", "photo_2.jpg", 18000)),
          (28.0, 0, "item", ("doc", "notes.txt", 40000)), (29.0, 1, "item", ("doc", "report.csv", 30000)),
          (45.0, 0, "item", ("text", "", 60)), (46.0, 1, "item", ("image", "photo_3.jpg", 12000))]
    t = 20.0
    while t < 23.0:                                       # 3 s of voice-like datagrams node 1 -> 2
        ev.append((t, 0, "dgram", 60))
        t += 0.04
    return sorted(e for e in ev if e[0] < seconds - 8)


def run(out, seconds=60.0, seed=7, offset=0.8):
    ver, var, desc = cdp_settings.version()
    eff = cdp_settings.apply()
    rng = np.random.default_rng(seed)
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(EPOCH))
    chan = Channel(np.random.default_rng(seed + 1))
    nodes = []
    for i, (nid, peer) in enumerate(((1, 2), (2, 1))):
        d = Path(out) / f"{stamp}_node{nid}_v{ver}"
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
        n = Node(nid, peer, chan, d, offset if nid == 2 else 0.0, np.random.default_rng(seed + 10 + i))
        nodes.append(n)
    chan.nodes = nodes
    Sim.now = 0.0
    for n in nodes:
        n.start()
    todo = schedule(seconds)
    noise = (10 ** (-62 / 20)) / np.sqrt(2)
    nrng = np.random.default_rng(seed + 2)
    next_drain = 0.5
    t = 0.0
    while t < seconds:
        while todo and todo[0][0] <= t:
            _, who, act, arg = todo.pop(0)
            Sim.now = t
            if act == "item":
                nodes[who].send_item(*arg)
            else:
                nodes[who].send_datagram(arg)
        for node in nodes:
            Sim.now = node.mac._n_abs / SR
            x = ((nrng.standard_normal(CHUNK) + 1j * nrng.standard_normal(CHUNK)) * noise).astype(np.complex64)
            ts = node.mac._n_abs / SR + np.arange(CHUNK) / SR
            for other in nodes:
                for s, e in other.on_air[-8:]:
                    m = (ts >= s) & (ts < e)
                    if m.any():
                        x[m] += 10 ** (-30 / 20)
            o = np.empty_like(x)
            node.mac.work([x], [o])
            z = np.flatnonzero(o == 0)
            if z.size:
                t0, t1 = ts[z[0]], ts[z[-1]] + 1 / SR
                if node.blank and node.blank[-1][1] >= t0 - 2 / SR:
                    node.blank[-1] = (node.blank[-1][0], t1)
                else:
                    node.blank.append((t0, t1))
        t = nodes[0].mac._t
        chan.deliver(t)
        for n in nodes:                                  # the stand-in keeps every published message: forget them
            for b in (n.mac, n.fr):
                b.published.clear()
        if t >= next_drain:
            Sim.now = t
            for n in nodes:
                n.log._drain()
                if int(next_drain * 2) % 2 == 0:
                    n.log._snapshots()
            next_drain += 0.5
    Sim.now = t
    note = os.environ.get("CDP_RUN_NOTE", "") or f"simulated ({Path(__file__).name}, seed {seed})"
    for n in nodes:
        n.log._drain()
        n.finish({"version": ver, "variant": var, "version_desc": desc, "daemon": f"cdp_daemon {ver} (simulated)",
                  "settings": {k: v for k, (v, _) in eff.items()}, "run_note": note, "simulated": True})
    done = {n.id: (sum(m["done"] for m in n.tx_msgs.values()), len(n.tx_msgs)) for n in nodes}
    return [n.dir for n in nodes], done


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--out", default="sim_logs")
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--offset", type=float, default=0.8, help="node 2's clock error, s")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    a = ap.parse_args()
    t = time.time()
    dirs, done = run(a.out, a.seconds, a.seed, a.offset)
    for d in dirs:
        print(f"  {d}")
    print(f"messages delivered (node: done/sent): {done}   [{time.time() - t:.0f} s]")


if __name__ == "__main__":
    main()
