#!/usr/bin/env python3
"""
test_v7.py - checks of what v7.0.0 added: frame descriptions in the logs, settings.txt, log export, and the analysis
program on a simulated two-node run (tools/sim_v7_logs.py).

    python3 tools/test_v7.py            (about 30-60 s)
"""
import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import epy_harness as H  # noqa: E402
import numpy as np  # noqa: E402
import pmt  # noqa: E402

sys.path.insert(0, str(ROOT))
FAILS = []


def check(ok, what, info=""):
    print(("PASS " if ok else "FAIL ") + what + (f"  ({info})" if info != "" else ""), flush=True)
    if not ok:
        FAILS.append(what)


def frame_round_trip():
    """framer -> bits -> deframer: phy_tx and phy_rx describe every frame the same way (h, MAC, bridge fields)"""
    H.new_bus()
    D = H.load("epy_block_0_0_0")
    M = H.load("epy_csma", fast=False)
    G = M.__init__.__globals__
    fr = H.make_framer(1)
    out = []
    fr.route("pdu_out", out.append)
    seg = struct.pack(">BIHHQ", 0x53, 77, 3, 9, 1234567) + b"x" * 50
    pl = [G["data_header"](65534, 0.01, 65530, 65533, 1, 4, 0.02, True) + seg,
          G["ba_frame"](12, 8, 4, 0b0101),
          G["data_header"](5, 0.0, 5, 5, 0, 1, 0.0, False, noack=True) + struct.pack(">BHQ", 0x55, 42, 99) + b"v" * 9]
    if "wba_frame" in G:
        pl.append(G["wba_frame"](65533, 65530, 16, 0b1011))
    for p in pl:
        fr._handlers["msg_in"](pmt.cons(pmt.make_dict(), pmt.init_u8vector(len(p), list(p))))
    bits = np.concatenate([np.zeros(3000, np.uint8)] + [np.concatenate((np.unpackbits(np.frombuffer(
        bytes(pmt.u8vector_elements(pmt.cdr(m))), np.uint8)), np.zeros(500, np.uint8))) for m in out])
    d = H.make_deframer(D, my_id=2)
    with contextlib.redirect_stdout(io.StringIO()):
        d.start()
        H.run_sync(d, bits)
    tx = H.bus_events({("framer", "frame")})
    rx = H.bus_events({("deframer", "frame")})
    keys = ["h", "mt", "sn", "bsn", "idx", "cnt", "retry", "noack", "ws", "bitmap", "svc", "mid", "seg", "segs",
            "useq"]
    same = len(tx) == len(rx) == len(pl) and all(all(a.get(k) == b.get(k) for k in keys) for a, b in zip(tx, rx))
    check(same, f"{len(pl)} frames: phy_tx and phy_rx fields equal (h, MAC header, bridge header)",
          [(a.get("mt"), a.get("h")) for a in tx])
    check(tx[0]["mt"] == "D" and tx[0]["sn"] == 65534 and tx[0]["retry"] == 1 and tx[0]["mid"] == 77
          and tx[0]["seg"] == 3 and tx[0]["segs"] == 9, "DATA frame: SN, retry flag, bridge mid / seg / segs")
    check(tx[1]["mt"] == "BA" and tx[1]["bitmap"] == "1010", "v6.9.1 Block ACK: bitmap of the burst")
    check(tx[2]["svc"] == "U" and tx[2]["useq"] == 42 and tx[2]["noack"] == 1, "datagram: useq, no-ACK flag")
    check(all(r.get("cbits", 0) > 0 for r in rx), "phy_rx has the coded bit count (pre-FEC BER = fec / cbits)")


def settings_and_export():
    import cdp_settings as S
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "settings.txt"
        S.write({"CDP_MAC_P": "0.3", "CDP_TX_ATT": "15", "CDP_RUN_NOTE": "hall # 2"}, path=p)
        v = S.read(p)
        check(v.get("CDP_MAC_P") == "0.3" and v.get("CDP_TX_ATT") == "15" and "CDP_MAC_SLOT" not in v,
              "settings.txt: written values read back, unset keys stay commented out", v)
        env = {"CDP_MAC_P": "0.9", "CDP_MAC_SLOT": "0.003"}
        eff = S.apply(p, env=env, argv=["--set", "CDP_TX_ATT=10"])
        check(env["CDP_MAC_P"] == "0.3" and env["CDP_MAC_SLOT"] == "0.003" and env["CDP_TX_ATT"] == "10"
              and eff["CDP_TX_ATT"][1] == "--set" and eff["CDP_MAC_SLOT"][1] == "env",
              "precedence: default < environment < settings.txt < --set", {k: eff[k] for k in
                                                                            ("CDP_MAC_P", "CDP_MAC_SLOT", "CDP_TX_ATT")})
        check("CDP_VERSION" in env, "the version goes into the environment (flowgraph.json records it)",
              env.get("CDP_VERSION"))
        import cdp_daemon
        sd = Path(t) / "20261124_120000_node1_v7.0.0-X"
        sd.mkdir()
        (sd / "chat.csv").write_text("t\n")
        (sd / "phy_tx.csv").write_text("t\n")
        z = cdp_daemon.export_logs(sd, Path(t) / "exports")
        names = zipfile.ZipFile(z).namelist()
        check(z.exists() and f"{sd.name}/chat.csv" in names and f"{sd.name}/phy_tx.csv" in names,
              "📦 Export logs: the session folder as one zip", names)


def logger_restart():
    """v7.0.1: a second flowgraph start in the same session folder appends instead of overwriting"""
    import time as _t
    with tempfile.TemporaryDirectory() as t:
        H.new_bus()
        L = H.load("epy_logger")
        rows = []
        for k in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                lg = L(my_id=1, log_dir=t, flush_s=0.5, idle_every_s=10.0)
                lg.threaded = False
                lg.start()
            L.__init__.__globals__["_emit"]("framer", "frame", msg_id=k, dst=2, plen=10, flen=384, h=f"0000000{k}", mt="D", sn=k)
            lg._drain()
            with contextlib.redirect_stdout(io.StringIO()):
                lg.stop()
            _t.sleep(0.05)
        import pandas as pd
        tx = pd.read_csv(Path(t) / "phy_tx.csv")
        fg = json.loads((Path(t) / "flowgraph.json").read_text())
        check(len(tx) == 2 and list(tx["sn"]) == [0, 1] and len(fg.get("starts", [])) == 2,
              "flowgraph restarted in the same session: logs appended, both starts in flowgraph.json",
              (len(tx), fg.get("starts")))


def sim_and_analyze():
    import sim_v7_logs
    import cdp_analyze as A
    with tempfile.TemporaryDirectory() as t:
        with contextlib.redirect_stdout(io.StringIO()):
            dirs, done = sim_v7_logs.run(Path(t) / "logs", seconds=45, seed=3, offset=0.8)
        check(all(Path(d, f).exists() for d in dirs for f in ("phy_tx.csv", "phy_rx.csv", "chat.csv", "msgs.csv",
                                                               "session.json", "flowgraph.json")),
              "simulation writes a complete session folder per node")
        s = [A.Session(d) for d in dirs]
        off, lat, how, n = A.estimate_offset(s[0], s[1])
        check(abs(off - 0.8) < 0.005, "clock offset of the PCs estimated from the frames (true 800 ms)",
              f"{1e3 * off:.1f} ms, {how}")
        # zip one node, keep the other as a folder: the analyzer takes both
        zp = Path(t) / "node2.zip"
        with zipfile.ZipFile(zp, "w") as z:
            for f in Path(dirs[1]).iterdir():
                z.write(f, f"{Path(dirs[1]).name}/{f.name}")
        out = Path(t) / "ana"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = A.analyze([dirs[0], zp], out)
        check(rc == 0 and (out / "report.html").exists() and (out / "frames.csv").exists(),
              "cdp_analyze.py: report.html, runs.csv, frames.csv, items.csv from a folder + a zip")
        import pandas as pd
        fr = pd.read_csv(out / "frames.csv")
        rx2 = pd.read_csv(Path(dirs[1]) / "phy_rx.csv")
        n_ok_rx = int(((rx2["res"] == "ok") & (rx2["src"] == 1)).sum())
        n_ok_m = int(((fr["from"] == 1) & (fr["outcome"] == "ok")).sum())
        check(n_ok_rx == n_ok_m, "every frame node 2 decoded from node 1 is matched to the frame node 1 sent",
              f"{n_ok_m} of {n_ok_rx}")
        n_crc = int(((rx2["res"] == "crc_fail") & (rx2["src"] == 1)).sum())
        m_crc = int(((fr["from"] == 1) & (fr["outcome"] == "crc")).sum())
        check(m_crc >= 0.9 * n_crc, "CRC failures matched by (sender, msg_id, length, time)", f"{m_crc} of {n_crc}")
        runs = pd.read_csv(out / "runs.csv")
        check(len(runs) == 2 and set(runs["dir"]) == {"1→2", "2→1"}, "one row per direction", list(runs["dir"]))
        it = pd.read_csv(out / "items.csv")
        chat = it[(it["level"] == "chat") & (it["from"] == 1)]
        c2 = pd.read_csv(Path(dirs[1]) / "chat.csv")
        n_rx = int(((c2["dir"] == "rx") & (c2["peer"] == 1)).sum())
        check(len(chat) and int(chat["delivered"].astype(bool).sum()) == n_rx,
              "every chat item node 2 received is matched to the item node 1 sent (same chat id)",
              f"{n_rx} received, {int(chat['delivered'].astype(bool).sum())} matched, {len(chat)} sent")
        lat_ok = fr[fr["outcome"] == "ok"]["latency_ms"]
        check(lat_ok.between(0, 50).mean() > 0.95, "after the clock correction, frame latency is 0..50 ms",
              f"median {lat_ok.median():.1f} ms")


def main():
    frame_round_trip()
    settings_and_export()
    logger_restart()
    sim_and_analyze()
    print("ALL PASS" if not FAILS else f"FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
