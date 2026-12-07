#!/usr/bin/env python3
"""
cdp_analyze.py - v7.0.0 analysis of CDP link test runs: matches what one PC sent with what the other PC received
(chat items, bridge messages, MAC frames, Block ACKs, datagrams), estimates the clock offset between the PCs, and
compares runs (e.g. 7.0.0-A against 7.0.0-B, or one setting against another).

    python3 cdp_analyze.py logs/                        # every session folder / exported zip below logs/
    python3 cdp_analyze.py a1.zip a2.zip b1.zip b2.zip -o report_nov24
    python3 cdp_analyze.py debug/ --list                # only list the sessions and how they pair into runs

Input: session folders debug/<date>_<time>_node<N>_v<version>/ (or the zips "📦 Export logs" writes) from BOTH PCs.
A run = the sessions of different nodes that overlap in time (same version). One PC alone still gives the MAC/app
figures of that PC; the frame-by-frame match needs both.

Output folder (default analysis_<date>_<time>/):
  report.html     the report: one section per run + comparison of all runs (open in a browser)
  runs.csv        one row per run and direction with every figure of the report
  frames.csv      every frame sent, with what became of it at the other node (ok / crc / missed), when, and the likely cause of a loss
  items.csv       every chat item / bridge message, sent and received side by side
  summary.txt     the comparison table as text (also printed)

How frames are matched (logs of v7.0.0): phy_tx.csv of the sender and phy_rx.csv of the receiver both carry h, the
CRC-32 of the frame's bytes. Equal h = the same frame. A retransmission is a different frame (retry flag, timing
fields), so a frame and its retransmission are told apart; identical bytes sent twice are told apart by time.
A CRC failure has no h (the bytes are wrong): it is matched by the PHY header (sender, msg_id, length) and time.
Clock offset: the time from "framed" (sender clock) to "decoded" (receiver clock) is measured both ways; the path
takes the same time both ways, so offset = (d_ab - d_ba) / 2, as NTP does (robust low percentile, airtime removed).
"""
import argparse
import datetime
import html
import io
import json
import math
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

TOOL_VERSION = "7.0.3"
SPB = 32                       # samples per byte on the air: 8 bits x 4 samples/symbol (BPSK)
SLACK = 0.5                    # s: a receive may be logged this much before its send (clock steps, early framing)
COL = {"A": "#2a78d6", "B": "#eb6834", "dir0": "#2a78d6", "dir1": "#eb6834", "ok": "#2a78d6", "crc": "#eda100",
       "miss": "#e34948", "ink": "#0b0b0b", "ink2": "#52514e", "grid": "#e4e3df", "extra": ["#1baf7a", "#6250d6",
                                                                                         "#e87ba4", "#008300"]}


# ======================================================================================== loading
def find_sessions(paths, tmp):
    """-> list of session folders (zips are unpacked into tmp)"""
    out, seen = [], set()

    def add(d):
        d = d.resolve()
        if d not in seen and any((d / f).exists() for f in ("flowgraph.json", "session.json", "chat.csv",
                                                            "csma_txop.csv")):
            seen.add(d)
            out.append(d)

    def walk(p):
        p = Path(p)
        if p.is_file() and p.suffix.lower() == ".zip":
            dst = Path(tmp) / f"z{len(list(Path(tmp).iterdir()))}_{p.stem}"
            with zipfile.ZipFile(p) as z:
                z.extractall(dst)
            walk(dst)
        elif p.is_dir():
            add(p)
            for q in sorted(p.iterdir()):
                if q.is_dir() or q.suffix.lower() == ".zip":
                    walk(q)
    for p in paths:
        walk(p)
    return out


def read_csv(path):
    try:
        if path.exists() and path.stat().st_size > 0:
            return pd.read_csv(path, low_memory=False)
    except Exception as e:
        print(f"  ! {path}: {e}", file=sys.stderr)
    return pd.DataFrame()


def read_json(path):
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


class Session:
    """One PC's logs of one run (one session folder)."""

    def __init__(self, d):
        self.dir = Path(d)
        self.fg = read_json(self.dir / "flowgraph.json")
        self.info = read_json(self.dir / "session.json")
        self._t = {}
        m = re.search(r"_node(\d+)", self.dir.name)
        self.node = int(self.info.get("node", self.fg.get("node", m.group(1) if m else -1)))
        env = self.fg.get("env", {})
        self.version = (self.info.get("version") or self.fg.get("version") or env.get("CDP_VERSION")
                        or (re.search(r"_v([\w.\-]+)$", self.dir.name).group(1) if "_v" in self.dir.name else None))
        old = self.version in (None, "?")
        if old:
            self.version = "6.9.x" + ("-" + self.info.get("mod", env.get("CDP_MOD", "bpsk")) if
                                      (self.info.get("mod") or env.get("CDP_MOD")) else "")
        self.old_format = old or self.fg.get("log_format", 0) < 7
        self.variant = self.info.get("variant") or (self.version.rsplit("-", 1)[-1] if "-" in self.version else "?")
        self.mod = (self.info.get("mod") or env.get("CDP_MOD") or "bpsk").lower()
        self.settings = dict(self.info.get("settings") or {})
        for k, v in env.items():                       # old logs: only what the environment said
            self.settings.setdefault(k, v)
        self.note = self.info.get("run_note", "")
        self.host = self.info.get("host", self.fg.get("host", "?"))
        self.t0_fg = float(self.fg.get("t0", self.info.get("t0", 0.0)) or 0.0)
        self.t0_s = float(self.info.get("t0", self.t0_fg) or self.t0_fg)
        self.sr = float(self.settings.get("CDP_SAMP_RATE", 1e6) or 1e6)
        self.simulated = bool(self.info.get("simulated"))
        span = []
        for name, t0 in (("csma_txop.csv", self.t0_fg), ("phy_tx.csv", self.t0_fg), ("phy_rx.csv", self.t0_fg),
                         ("chat.csv", self.t0_s), ("csma_1s.csv", self.t0_fg)):
            df = self.t(name)
            if len(df) and "t" in df:
                span += [t0 + df["t"].min(), t0 + df["t"].max()]
        self.start = min(span) if span else self.t0_fg
        self.end = max(span) if span else self.t0_fg
        self.fg_windows = self._fg_windows()
        self.health = self._health()

    FG_TABLES = ("csma_1s.csv", "csma_txop.csv", "phy_tx.csv", "phy_rx.csv", "phy_1s.csv", "arq_tx.csv", "arq_rx.csv")

    def _fg_windows(self, gap=20.0):
        """[(start, end)] in this PC's clock while its flowgraph was running and logging (gaps > 20 s split)"""
        ts = np.sort(np.concatenate([self.t(n)["ta"].to_numpy() for n in self.FG_TABLES if len(self.t(n))]
                                    or [np.array([])]))
        if not len(ts):
            return []
        cut = np.flatnonzero(np.diff(ts) > gap)
        starts = np.concatenate(([ts[0]], ts[cut + 1]))
        ends = np.concatenate((ts[cut], [ts[-1]]))
        return list(zip(starts, ends))

    def _health(self):
        """flowgraph crashes / restarts / sample overflows seen in grc.log and daemon.log"""
        h = {"starts": len(self.fg.get("starts", [])) or None}
        g = ""
        for name in ("grc.log", "flowgraph.log"):            # GRC's output, or the flowgraph run directly
            try:
                g += (self.dir / name).read_text(errors="replace") + "\n"
            except OSError:
                pass
        try:
            dl = (self.dir / "daemon.log").read_text(errors="replace")
        except OSError:
            dl = ""
        m = re.search(r"session folder (/home|/Users)/([^/\s]+)/", dl)
        self.user = m.group(2) if m else ""
        m = re.search(r"fingerprint ([0-9A-F]{4}(?:-[0-9A-F]{4}){3})", dl)
        self.key = m.group(1) if m else ""
        self.fg_connected = "connected to the flowgraph" in dl or not dl
        h["grc_runs"] = len(re.findall(r"(?m)^Executing", g))
        h["crashes"] = max(len(re.findall(r"return code -\d+", g)), len(re.findall(r"stopped flowgraph \(exit -\d+\)", dl)))
        h["no_gnuradio"] = g.count("No module named 'gnuradio'")
        h["slow"] = len(re.findall(r"only [\d.]+ % of the samples arrive", g))
        h["no_pluto"] = g.count("Unable to create context")
        h["pluto_lost"] = g.count("Unable to refill buffer") + g.count("Broken pipe")
        h["overflows"] = len(re.findall(r"(?m)^O+|O\[", g))
        h["underflows"] = len(re.findall(r"(?m)^U+", g))
        h["link_closed"] = dl.count("flowgraph connection closed")
        return h

    def health_text(self):
        h, out = self.health, []
        if h.get("crashes"):
            out.append(f"flowgraph crashed {h['crashes']}x")
        if h.get("pluto_lost"):
            out.append(f"Pluto connection lost {h['pluto_lost']}x ('Unable to refill buffer: Broken pipe')")
        if h.get("no_pluto"):
            out.append(f"{h['no_pluto']} start(s) failed: Pluto not reachable ('Unable to create context')")
        if h.get("no_gnuradio"):
            out.append("flowgraph could not start: Python has no GNU Radio ('No module named gnuradio' - wrong "
                       "python/conda environment)")
        if h.get("slow"):
            out.append(f"PC not keeping up with the radio {h['slow']}x ('only .. % of the samples arrive')")
        if h.get("link_closed"):
            out.append(f"daemon lost the flowgraph {h['link_closed']}x")
        if h.get("overflows"):
            out.append(f"{h['overflows']} RX sample overflow(s) 'O' (PC fell behind)")
        if len(self.fg_windows) > 1:
            out.append(f"flowgraph logged in {len(self.fg_windows)} separate periods")
        return "; ".join(out)

    def t(self, name):
        """table `name` (cached); adds 'ta' = absolute time in this PC's clock"""
        if name not in self._t:
            df = read_csv(self.dir / name)
            if len(df) and "t" in df:
                df["t"] = pd.to_numeric(df["t"], errors="coerce")
                df = df.dropna(subset=["t"])
                df["ta"] = df["t"] + (self.t0_s if name == "chat.csv" else self.t0_fg)
            self._t[name] = df
        return self._t[name]

    def has(self, name):
        return len(self.t(name)) > 0

    @property
    def label(self):
        who = f"{self.user}@{self.host}" if getattr(self, "user", "") else self.host
        return f"node {self.node} ({who})"

    def events(self):
        p = self.dir / "events.log"
        out = {}
        try:
            for line in p.read_text(errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[1] in ("csma", "bridge", "deframer", "framer", "logger"):
                    k = f"{parts[1]} {parts[2]}"
                    out[k] = out.get(k, 0) + 1
        except OSError:
            pass
        return out


# ======================================================================================== runs
class Run:
    def __init__(self, sessions):
        self.s = {x.node: x for x in sorted(sessions, key=lambda x: x.node)}
        self.nodes = sorted(self.s)
        ref = self.s[self.nodes[0]]
        self.version, self.variant, self.mod = ref.version, ref.variant, ref.mod
        self.start = min(x.start for x in sessions)
        self.end = max(x.end for x in sessions)
        self.offset = {self.nodes[0]: 0.0}           # node -> its clock minus the reference node's clock (median)
        self.track = {}                              # node -> (parent node, times in parent clock, offset to parent)
        self.offset_how = {}
        self.latency = {}
        self.settings = dict(ref.settings)
        self.settings_mismatch = {}                  # key -> "node 1: x / node 4: y" (values that differ)

        def norm(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return v
        keys = set().union(*(set(x.settings) for x in self.s.values()))
        for k in sorted(keys):
            if k.startswith(("CDP_MY_ID", "CDP_DEBUG_DIR", "CDP_HOME", "CDP_PEERS", "CDP_NODE")):
                continue
            vals = {n: self.s[n].settings.get(k) for n in self.nodes}
            if len({norm(v) for v in vals.values()}) > 1:
                self.settings_mismatch[k] = " / ".join(f"node {n}: {v}" for n, v in vals.items())
        self.note = " / ".join(sorted({x.note for x in sessions if x.note}))
        when = datetime.datetime.fromtimestamp(self.start).strftime("%Y-%m-%d %H:%M")
        self.name = f"{self.version} · {when} · nodes {','.join(map(str, self.nodes))}"
        self.id = f"{self.version}_{datetime.datetime.fromtimestamp(self.start).strftime('%Y%m%d_%H%M%S')}"
        self.simulated = any(x.simulated for x in sessions)
        self.old_format = any(x.old_format for x in sessions)
        self.windows = []                            # reference clock: every node's flowgraph running

    def _ref_windows(self, n):
        return [(float(self.corr(n, a)), float(self.corr(n, b))) for a, b in self.s[n].fg_windows]

    @staticmethod
    def _intersect(w1, w2):
        out = []
        for a1, b1 in w1:
            for a2, b2 in w2:
                a, b = max(a1, a2), min(b1, b2)
                if b - a > 2.0:
                    out.append((a, b))
        return out

    def compute_windows(self):
        """per pair of nodes: the periods when BOTH flowgraphs ran, in the reference clock (after the offsets).
        With 3+ nodes a PC may join late or leave early, so this is done pair by pair."""
        self.pair_win = {}
        for a in self.nodes:
            for b in self.nodes:
                if a < b:
                    self.pair_win[(a, b)] = self.pair_win[(b, a)] = self._intersect(self._ref_windows(a),
                                                                                    self._ref_windows(b))
        if len(self.nodes) == 1:
            self.windows = self._ref_windows(self.nodes[0])
        else:
            self.windows = sorted({w for k, v in self.pair_win.items() for w in v})
        return self.windows

    def pair_windows(self, a, b=None):
        if b is None or b not in self.s or a not in self.s:
            return self._ref_windows(a) if a in self.s else []
        return self.pair_win.get((a, b), [])

    def inside(self, node, ta, other=None, margin=0.5):
        """mask: times `ta` of `node`'s clock fall inside the periods when `node` and `other` both ran"""
        t = np.asarray(self.corr(node, np.asarray(ta, dtype=float)))
        m = np.zeros(len(t), bool)
        for a, b in self.pair_windows(node, other):
            m |= (t >= a + margin) & (t <= b - margin)
        return m

    def window_s_pair(self, a, b=None):
        return sum(y - x for x, y in self.pair_windows(a, b))

    @property
    def window_s(self):
        return sum(b - a for a, b in self.windows)

    def tx_on_air(self, node):
        """(start, end) of every frame `node` sent, reference clock, sorted by start (cached)"""
        if not hasattr(self, "_air"):
            self._air = {}
        if node not in self._air:
            tx = tx_frames(self.s[node]) if self.s[node].has("phy_tx.csv") else pd.DataFrame()
            if len(tx):
                e = np.asarray(self.corr(node, tx["air_end"].to_numpy(dtype=float)))
                st = e - tx["air_s"].to_numpy(dtype=float)
                o = np.argsort(st)
                self._air[node] = (st[o], e[o])
            else:
                self._air[node] = (np.array([]), np.array([]))
        return self._air[node]

    def busy(self, node, qs, qe, guard=0.005):
        """mask: `node` had a frame on the air overlapping [qs, qe] (reference clock)"""
        st, en = self.tx_on_air(node)
        if not len(st):
            return np.zeros(len(qs), bool)
        j = np.searchsorted(st, np.asarray(qe) + guard) - 1
        jc = np.clip(j, 0, None)
        return (j >= 0) & (en[jc] > np.asarray(qs) - guard)

    def off_at(self, node, ta):
        """offset of `node`'s clock to the reference clock at its own times `ta`. The PC clocks are not fixed:
        NTP steps or slews them during a run, so the offset is tracked over time (30 s bins) and chained
        through the node it was measured against."""
        ta = np.asarray(ta, dtype=float)
        if node not in self.track:
            return np.full(ta.shape, self.offset.get(node, 0.0))
        parent, tk, th = self.track[node]
        own = np.interp(ta, tk + th, th)                 # bin centres moved into this node's clock
        return own + self.off_at(parent, ta - own)

    def corr(self, node, ta):
        """time of `node`'s clock -> reference clock"""
        if node in self.track:
            r = np.asarray(ta, dtype=float) - self.off_at(node, ta)
            return pd.Series(r, index=ta.index) if isinstance(ta, pd.Series) else r
        return ta - self.offset.get(node, 0.0)


def group_runs(sessions, slack=30.0):
    """sessions of different nodes, same version, whose flowgraphs ran at the same time -> one run. A session
    joins the run it overlaps MOST (a PC that joins late belongs with the sessions that were running then).
    Times: the flowgraph periods (a daemon can sit at the login screen for minutes before the radio runs)."""
    def span(x):
        return (x.fg_windows[0][0], x.fg_windows[-1][1]) if x.fg_windows else (x.start, x.end)
    out = []
    for s in sorted(sessions, key=lambda x: span(x)[0]):
        a, b = span(s)
        best, best_ov = None, None
        for grp in out:
            if s.version != grp[0].version or s.node in {x.node for x in grp}:
                continue
            lo, hi = min(span(x)[0] for x in grp), max(span(x)[1] for x in grp)
            ov = min(b, hi) - max(a, lo)
            if ov < -slack:
                continue
            if best is None or ov > best_ov:
                best, best_ov = grp, ov
        if best is None:
            out.append([s])
        else:
            best.append(s)
    return [Run(g) for g in out]


def tx_frames(s):
    """phy_tx.csv of a session + estimated end of each frame on the air (sender clock)"""
    tx = s.t("phy_tx.csv").copy()
    if not len(tx):
        return tx
    tx = tx.sort_values("t", kind="stable").reset_index(drop=True)
    tx["air_s"] = tx["flen"].astype(float) * SPB / s.sr
    # one transmission = consecutive DATA frames of the same BSN framed within 0.5 s (the framer handles the
    # frames of a burst one after the other, so their times differ by a few ms); a Block ACK is a burst of its own
    isd = (tx.get("mt") == "D") if "mt" in tx else pd.Series(False, index=tx.index)
    bsn = pd.to_numeric(tx.get("bsn"), errors="coerce") if "bsn" in tx else pd.Series(np.nan, index=tx.index)
    same = isd & isd.shift(fill_value=False) & (bsn == bsn.shift()) & (tx["t"].diff() < 0.5)
    tx["burst"] = (~same).cumsum()
    t_start = tx.groupby("burst")["ta"].transform("min")
    tx["air_end"] = t_start + tx.groupby("burst")["air_s"].cumsum()
    idx = pd.to_numeric(tx.get("idx"), errors="coerce") if "idx" in tx else pd.Series(np.nan, index=tx.index)
    tx["first"] = np.where(isd & idx.notna(), idx == 0, ~same)
    tx["pos"] = tx.groupby("burst").cumcount()
    tx["node"] = s.node
    return tx


def rx_frames(s):
    rx = s.t("phy_rx.csv").copy()
    if len(rx):
        rx["node"] = s.node
    return rx


def estimate_offset(sa, sb):
    """-> (offset of b's clock minus a's clock, one-way pipeline latency, how, n)"""
    ta, tb, ra, rb = tx_frames(sa), tx_frames(sb), rx_frames(sa), rx_frames(sb)

    def delays(tx, rx, src):
        if not len(tx) or not len(rx) or "h" not in rx:
            return np.array([])
        r = rx[(rx["res"] == "ok") & (rx["src"] == src) & rx["h"].notna()]
        once_tx = tx["h"].value_counts()
        once_rx = r["h"].value_counts()
        uniq = set(once_tx[once_tx == 1].index) & set(once_rx[once_rx == 1].index)
        m = r[r["h"].isin(uniq)].merge(tx[tx["h"].isin(uniq)][["h", "air_end"]], on="h")
        return (m["ta"] - m["air_end"]).to_numpy()
    dab = delays(ta, rb, sa.node)
    dba = delays(tb, ra, sb.node)
    estimate_offset.step = clock_step(ta, rb, sa.node, tb, ra, sb.node)
    if len(dab) >= 3 and len(dba) >= 3:
        qa, qb = np.percentile(dab, 20), np.percentile(dba, 20)
        return (qa - qb) / 2, (qa + qb) / 2, f"two-way, {len(dab)}+{len(dba)} frames", len(dab) + len(dba)
    if len(dab) >= 3 or len(dba) >= 3:                 # one way only: assume 20 ms pipeline
        lat = 0.020
        if len(dab) >= 3:
            return np.percentile(dab, 20) - lat, lat, f"one-way ({len(dab)} frames), 20 ms assumed", len(dab)
        return -(np.percentile(dba, 20) - lat), lat, f"one-way ({len(dba)} frames), 20 ms assumed", len(dba)
    # no frame logs (old format): bridge one-way delays of datagrams / segments
    owd = []
    for s, other in ((sb, sa), (sa, sb)):
        u = s.t("udp.csv")
        if len(u) and "owd_ms" in u:
            v = pd.to_numeric(u[u["dir"] == "rx"]["owd_ms"], errors="coerce").dropna()
            if len(v):
                owd.append((s is sb, np.percentile(v, 20) / 1e3))
    if len(owd) == 2:
        x = dict(owd)
        return (x[True] - x[False]) / 2, (x[True] + x[False]) / 2, "two-way from datagram delays", 0
    return 0.0, None, "not measurable (clocks assumed equal)", 0


def clock_step(ta, rb, na, tb, ra, nb, bin_s=60.0):
    """largest change of the clock offset between 1-minute bins (ms), from DATA frames both ways; None if unknown"""
    def per_bin(tx, rx, src):
        if not len(tx) or not len(rx) or "h" not in rx or "mt" not in tx:
            return pd.Series(dtype=float)
        r = rx[(rx["res"] == "ok") & (rx["src"] == src)]
        m = r.merge(tx[tx["mt"] == "D"][["h", "air_end"]], on="h")
        if not len(m):
            return pd.Series(dtype=float)
        return (m["ta"] - m["air_end"]).groupby((m["ta"] // bin_s).astype(int)).quantile(0.2)
    x, y = per_bin(ta, rb, na), per_bin(tb, ra, nb)
    th = ((x - y) / 2).dropna()
    if len(th) < 2:
        return None
    return round(1e3 * float(th.max() - th.min()), 1)


def offset_track(sa, sb, lat, bin_s=30.0, min_n=3):
    """offset of b's clock minus a's clock in bins of a's clock -> (bin centres, offsets) or None.
    Two-way bins: (d_ab - d_ba)/2. One-way bins: the run's pipeline latency `lat` is subtracted."""
    ta, tb, ra, rb = tx_frames(sa), tx_frames(sb), rx_frames(sa), rx_frames(sb)
    if lat is None or lat < 0:
        lat = 0.010

    def d(tx, rx, src, clock_of_a):
        if not len(tx) or not len(rx) or "h" not in rx:
            return pd.Series(dtype=float)
        r = rx[(rx["res"] == "ok") & (rx["src"] == src)]
        m = r.merge(tx[["h", "air_end"]].drop_duplicates("h", keep=False), on="h")
        if not len(m):
            return pd.Series(dtype=float)
        t = m["air_end"] if clock_of_a else m["ta"]
        g = (m["ta"] - m["air_end"]).groupby((t // bin_s).astype(int))
        x = g.quantile(0.2)
        return x[g.count() >= min_n]
    dab, dba = d(ta, rb, sa.node, True), d(tb, ra, sb.node, False)
    both = sorted(set(dab.index) & set(dba.index))
    if both:                                         # pipeline latency from the two-way bins only
        lat = float(np.median([(dab[k] + dba[k]) / 2 for k in both]))
    th = {}
    for k in set(dab.index) | set(dba.index):
        if k in dab.index and k in dba.index:
            th[k] = (dab[k] - dba[k]) / 2
        elif k in dab.index:
            th[k] = dab[k] - lat
        else:
            th[k] = lat - dba[k]
    if len(th) < 2:
        return None
    k = np.array(sorted(th))
    return (k + 0.5) * bin_s, np.array([th[i] for i in k])


def match_frames(run, a, b):
    """every frame a sent that b could hear, with its fate at b. -> DataFrame"""
    sa, sb = run.s[a], run.s[b]
    tx = tx_frames(sa)
    if not len(tx):
        return pd.DataFrame()
    tx = tx[(tx["dst"] == b) | (tx["dst"] == 255)].copy()
    rx = rx_frames(sb)
    tx["t_ref"] = run.corr(a, tx["air_end"])
    tx["outcome"] = "miss"
    tx["t_rx"] = np.nan
    tx["fec"] = np.nan
    tx["cbits"] = np.nan
    tx["cuts"] = np.nan
    if len(rx):
        rx = rx[rx["src"] == a].copy()
        rx["t_ref"] = run.corr(b, rx["ta"])
        ok = rx[(rx["res"] == "ok") & rx["h"].notna()].sort_values("t_ref")
        txs = tx.reset_index().rename(columns={"index": "tx_i"}).sort_values("t_ref")
        # SLACK: a receive may appear up to 0.5 s *before* the send after the clock correction - the PC clocks can
        # step during a run (NTP), and a Block ACK is framed before it is released. Same h + nearest earlier send.
        txs["t_key"] = txs["t_ref"] - SLACK
        txs = txs.sort_values("t_key")
        if len(ok):
            m = pd.merge_asof(ok[["t_ref", "h", "fec", "cbits", "cuts"]], txs[["t_key", "h", "tx_i", "t_ref"]].rename(
                columns={"t_ref": "t_tx"}), left_on="t_ref", right_on="t_key", by="h", direction="backward",
                tolerance=3.0 + SLACK)
            m = m.dropna(subset=["tx_i"]).drop_duplicates("tx_i")
            idx = m["tx_i"].astype(int).to_numpy()
            tx.loc[idx, "outcome"] = "ok"
            tx.loc[idx, "t_rx"] = m["t_ref"].to_numpy()
            tx.loc[idx, "fec"] = m["fec"].to_numpy()
            tx.loc[idx, "cbits"] = m["cbits"].to_numpy()
            tx.loc[idx, "cuts"] = m["cuts"].to_numpy()
        bad = rx[rx["res"] == "crc_fail"].sort_values("t_ref")
        if len(bad):
            left = txs[~txs["tx_i"].isin(tx.index[tx["outcome"] == "ok"])].copy()
            left["key"] = left["msg_id"].astype(int) * 4096 + left["plen"].astype(int)
            bad = bad.copy()
            bad["key"] = bad["msg_id"].astype(int) * 4096 + bad["len"].astype(int)
            m = pd.merge_asof(bad[["t_ref", "key"]], left[["t_key", "key", "tx_i"]], left_on="t_ref",
                              right_on="t_key", by="key", direction="backward", tolerance=1.5 + SLACK)
            m = m.dropna(subset=["tx_i"]).drop_duplicates("tx_i")
            idx = m["tx_i"].astype(int).to_numpy()
            tx.loc[idx, "outcome"] = "crc"
            tx.loc[idx, "t_rx"] = m["t_ref"].to_numpy()
    # frames sent while either flowgraph was not running / logging cannot be judged (crash, restart, before start)
    ok_t = run.inside(a, tx["air_end"], other=b)
    tx.loc[~ok_t & (tx["outcome"] == "miss"), "outcome"] = "n/a"
    tx["latency_ms"] = 1e3 * (tx["t_rx"] - tx["t_ref"])
    # why a frame could be lost: the receiver itself was on the air (half duplex: it hears nothing), or a third
    # node's frame overlapped it (collision: carrier sense too slow / hidden node), or neither (channel clear)
    qe = tx["t_ref"].to_numpy(dtype=float)
    qs = qe - tx["air_s"].to_numpy(dtype=float)
    rx_tx = run.busy(b, qs, qe) if b in run.s else np.zeros(len(tx), bool)
    third = np.zeros(len(tx), bool)
    for n in run.nodes:
        if n not in (a, b):
            third |= run.busy(n, qs, qe)
    tx["cause"] = np.where(rx_tx, "rx_tx", np.where(third, "overlap", "clear"))
    tx["from"], tx["to"] = a, b
    return tx


def count_ranges(v):
    """'3-5 9' -> 4 (the loggers write lists of sequence numbers as ranges)"""
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return 0
    n = 0
    for part in str(v).split():
        a, _, b = part.partition("-")
        try:
            n += (int(b) - int(a) + 1) if b else 1
        except ValueError:
            pass
    return n


def pct(n, d):
    return round(100.0 * n / d, 1) if d else None


def q(v, p):
    v = pd.to_numeric(pd.Series(v), errors="coerce").dropna()
    return round(float(np.percentile(v, p)), 2) if len(v) else None


# ======================================================================================== items / messages
def match_items(run, a, b):
    """chat items a sent to b, with the matching row at b (same chat id)"""
    ca = run.s[a].t("chat.csv")
    cb = run.s[b].t("chat.csv") if b in run.s else pd.DataFrame()
    if not len(ca):
        return pd.DataFrame()
    tx = ca[(ca["dir"] == "tx") & (ca["peer"] == b)]
    if not len(tx):
        return pd.DataFrame()
    first = tx.groupby("id").first()
    last = tx.groupby("id").last()
    out = pd.DataFrame({"id": first.index, "kind": first["kind"].to_numpy(), "name": first["name"].to_numpy(),
                        "bytes": pd.to_numeric(last["bytes"], errors="coerce").to_numpy(),
                        "t_queued": run.corr(a, first["ta"]).to_numpy(), "res_tx": last["res"].to_numpy(),
                        "dur_s": pd.to_numeric(last.get("dur_s"), errors="coerce").to_numpy(),
                        "kBps_tx": pd.to_numeric(last.get("kBps"), errors="coerce").to_numpy()})
    if "size" in last:
        out["size"] = pd.to_numeric(last["size"], errors="coerce").to_numpy()
    out["from"], out["to"] = a, b
    out["delivered"] = False
    out["t_rx"] = np.nan
    if len(cb):
        rx = cb[(cb["dir"] == "rx") & (cb["peer"] == a)].groupby("id").first()
        hit = out["id"].isin(rx.index)
        out.loc[hit, "delivered"] = True
        out.loc[hit, "t_rx"] = run.corr(b, rx.loc[out.loc[hit, "id"], "ta"]).to_numpy()
        # an item sent while the other flowgraph was not running/logging (its logs are not here) cannot be judged
        keep = run.inside(a, first["ta"].to_numpy(), other=b, margin=0) | out["delivered"].to_numpy()
        out = out[keep].reset_index(drop=True)
    out["e2e_s"] = out["t_rx"] - out["t_queued"]
    out["sent_ok"] = out["res_tx"].astype(str).str.startswith("sent")
    return out


def match_msgs(run, a, b):
    """bridge messages (msgs.csv) a -> b and b's msg_rx with the same mid"""
    ma = run.s[a].t("msgs.csv")
    if not len(ma):
        return pd.DataFrame()
    tx = ma[(ma["dir"] == "tx") & (ma["peer"] == b)].copy()
    if b in run.s and len(run.s[b].t("msgs.csv")):
        mb = run.s[b].t("msgs.csv")
        rx = mb[(mb["dir"] == "rx") & (mb["peer"] == a)].drop_duplicates("mid").set_index("mid")
        tx["delivered"] = tx["mid"].isin(rx.index)
        tx["t_rx"] = np.where(tx["delivered"], run.corr(b, rx["ta"].reindex(tx["mid"]).to_numpy()), np.nan)
        tx = tx[run.inside(a, tx["ta"].to_numpy(), other=b, margin=0) | tx["delivered"].to_numpy()].copy()
    else:
        tx["delivered"] = np.nan
        tx["t_rx"] = np.nan
    tx["from"], tx["to"] = a, b
    return tx


# ======================================================================================== metrics
def direction(run, a, b, frames):
    """every figure for the direction a -> b"""
    sa = run.s[a]
    sb = run.s.get(b)
    m = {"run": run.name, "run_id": run.id, "version": run.version, "variant": run.variant, "dir": f"{a}→{b}",
         "from": a, "to": b, "two_sided": sb is not None}
    # ---- app (chat items)
    it = match_items(run, a, b)
    m["items_sent"] = len(it)
    if len(it):
        m["items_ok_sender"] = int(it["sent_ok"].sum())
        m["items_failed"] = int(it["res_tx"].astype(str).str.startswith("fail").sum())
        if sb is not None:
            m["items_delivered"] = int(it["delivered"].sum())
            m["items_delivered_pct"] = pct(m["items_delivered"], len(it))
        big = it[(it["bytes"] >= 5000) & it["sent_ok"]]
        m["file_goodput_kBps_med"] = q(big["kBps_tx"], 50)
        m["file_goodput_kBps_best"] = q(big["kBps_tx"], 100)
        m["file_bytes_sent"] = int(big["bytes"].sum()) if len(big) else 0
        m["file_time_s"] = round(float(big["dur_s"].sum()), 2) if len(big) else None
        m["file_goodput_kBps_total"] = round(big["bytes"].sum() / big["dur_s"].sum() / 1e3, 2) \
            if len(big) and big["dur_s"].sum() > 0 else None
        txt = it[it["kind"] == "text"]
        m["text_e2e_s_med"] = q(txt["e2e_s"], 50) if sb is not None else None
        m["text_ack_s_med"] = q(txt["dur_s"], 50)
    # ---- bridge
    mm = match_msgs(run, a, b)
    if len(mm):
        m["bridge_msgs"] = len(mm)
        m["bridge_resent_segs"] = int(pd.to_numeric(mm.get("resent"), errors="coerce").fillna(0).sum())
        if sb is not None:
            m["bridge_delivered_pct"] = pct(int(mm["delivered"].fillna(False).sum()), len(mm))
    # ---- MAC (sender side): only while both flowgraphs ran (otherwise the receiver could not answer)
    def win(df, node):
        if not len(df) or "ta" not in df:
            return df
        return df[run.inside(node, df["ta"], other=b if node == a else a, margin=0.0)]
    m["window_s"] = round(run.window_s_pair(a, b), 1)
    tx = win(sa.t("csma_txop.csv"), a)
    if len(tx):
        d = tx[(tx["kind"] == "R") & (tx["dst"] == b)]
        m["data_txops"] = len(d)
        nba, nto = int((d["res"] == "ba").sum()), int((d["res"] == "timeout").sum())
        m["ba_back_pct"] = pct(nba, nba + nto)
        m["ba_rtt_ms_med"] = q(d["rtt_ms"], 50)
        m["access_wait_ms_med"] = q(d["att_ms"], 50)          # contention: start of access -> release
        m["access_wait_ms_p90"] = q(d["att_ms"], 90)
        m["queue_wait_ms_med"] = q(d["wait_ms"], 50)          # oldest frame of the burst: queued -> release
        m["p_wait_ms_med"] = q(d.get("p_ms"), 50)
        m["frames_per_burst"] = q(d["n"], 50) if "n" in d else None
        m["retx_in_bursts_pct"] = pct(pd.to_numeric(d["retx"], errors="coerce").sum(),
                                      pd.to_numeric(d["n"], errors="coerce").sum())
        m["defer_per_txop"] = round(float(pd.to_numeric(d["defer"], errors="coerce").mean()), 2) if len(d) else None
        m["airtime_s"] = round(float(pd.to_numeric(tx["air_ms"], errors="coerce").sum()) / 1e3, 2)
        ba_owed = tx[tx["kind"] == "A"]
        m["ba_sent_by_me"] = len(ba_owed)
    at = win(sa.t("arq_tx.csv"), a)
    if len(at):
        at = at[at["dst"] == b]
        m["retry_drops"] = int(sum(count_ranges(x) for x in at["dropped"])) if "dropped" in at else None
    if sb is not None:
        ar = win(sb.t("arq_rx.csv"), b)
        if len(ar):
            ar = ar[ar["src"] == a]
            m["rx_frames_reliable"] = len(ar)
            m["rx_dup_pct"] = pct(int(pd.to_numeric(ar["dup"], errors="coerce").fillna(0).astype(bool).sum()), len(ar))
            m["unique_sn_delivered"] = int(ar.loc[~pd.to_numeric(ar["dup"], errors="coerce").fillna(0)
                                           .astype(bool), "sn"].nunique())
    # ---- PHY (frame by frame)
    f = frames
    if len(f):
        f = f[f["outcome"] != "n/a"]
        data = f[(f["mt"] == "D") & (pd.to_numeric(f["noack"], errors="coerce") != 1)]
        bas = f[f["mt"].isin(["BA", "WBA"])]
        m["data_frames_sent"] = len(data)
        m["frames_judged"] = len(f)
        if sb is not None and len(f):
            for name, sub in (("data", data), ("ba", bas), ("dgram", f[(f["mt"] == "D") & (f["noack"] == 1)])):
                if len(sub):
                    m[f"{name}_ok_pct"] = pct((sub["outcome"] == "ok").sum(), len(sub))
                    m[f"{name}_crc_pct"] = pct((sub["outcome"] == "crc").sum(), len(sub))
                    m[f"{name}_miss_pct"] = pct((sub["outcome"] == "miss").sum(), len(sub))
            for p in range(4):
                sub = data[data["idx"] == p]
                if len(sub):
                    m[f"data_ok_pct_pos{p + 1}"] = pct((sub["outcome"] == "ok").sum(), len(sub))
            if "cause" in f:
                lost = f["outcome"] != "ok"
                m["lost_rx_tx_pct"] = pct((lost & (f["cause"] == "rx_tx")).sum(), len(f))
                m["lost_overlap_pct"] = pct((lost & (f["cause"] == "overlap")).sum(), len(f))
                m["lost_clear_pct"] = pct((lost & (f["cause"] == "clear")).sum(), len(f))
                clear = f[f["cause"] == "clear"]
                if len(clear):
                    m["clear_ok_pct"] = pct((clear["outcome"] == "ok").sum(), len(clear))
            first = f[f["first"]]
            inside = f[~f["first"]]
            m["first_frame_ok_pct"] = pct((first["outcome"] == "ok").sum(), len(first))
            m["inside_frame_ok_pct"] = pct((inside["outcome"] == "ok").sum(), len(inside))
            for pre in sorted(pd.to_numeric(f["pre"], errors="coerce").dropna().unique()):
                sub = f[pd.to_numeric(f["pre"], errors="coerce") == pre]
                if len(sub) >= 5:
                    m[f"ok_pct_pre{int(pre)}"] = pct((sub["outcome"] == "ok").sum(), len(sub))
            ok = f[f["outcome"] == "ok"]
            if len(ok):
                ber = pd.to_numeric(ok["fec"], errors="coerce") / pd.to_numeric(ok["cbits"], errors="coerce")
                m["prefec_ber_mean"] = float(f"{ber.mean():.2e}") if ber.notna().any() else None
                m["fec_frames_pct"] = pct((pd.to_numeric(ok["fec"], errors="coerce") > 0).sum(), len(ok))
                m["frame_latency_ms_med"] = q(ok["latency_ms"], 50)
            crc_of_found = (f["outcome"] == "crc").sum()
            m["crc_of_detected_pct"] = pct(crc_of_found, crc_of_found + (f["outcome"] == "ok").sum())
            if len(data) and "unique_sn_delivered" in m and m["unique_sn_delivered"]:
                m["frames_per_delivered_sn"] = round(len(data) / m["unique_sn_delivered"], 2)
        fl = pd.to_numeric(f["flen"], errors="coerce").sum()
        m["payload_efficiency_pct"] = pct(pd.to_numeric(f["plen"], errors="coerce").sum(), fl)
    # ---- datagrams
    u = win(sa.t("udp.csv"), a)
    if len(u):
        ut = u[(u["dir"] == "tx") & (u["peer"] == b)]
        if len(ut):
            m["dgrams_sent"] = len(ut)
            if sb is not None:
                ur = win(sb.t("udp.csv"), b)
                ur = ur[(ur["dir"] == "rx") & (ur["peer"] == a)] if len(ur) else ur
                m["dgrams_lost_pct"] = round(100 - pct(ur["useq"].isin(ut["useq"]).sum(), len(ut)), 1) if len(ur) \
                    else 100.0
                if len(ur) and "owd_ms" in ur:
                    t = ur["ta"].to_numpy(dtype=float)
                    off_ms = 1e3 * (run.off_at(b, t) - run.off_at(a, t))
                    owd = pd.to_numeric(ur["owd_ms"], errors="coerce").to_numpy() - off_ms
                    m["dgram_delay_ms_med"] = q(owd, 50)
                    m["dgram_delay_ms_p95"] = q(owd, 95)
                    m["dgram_jitter_ms"] = round(float(pd.to_numeric(ur["iat_ms"], errors="coerce").std()), 2) \
                        if len(ur) > 2 else None
    # ---- channel as the sender saw it
    c1 = win(sa.t("csma_1s.csv"), a)
    if len(c1):
        m["busy_pct_med"] = q(c1["busy_pct"], 50)
        m["noise_floor_db_med"] = q(c1.get("floor_db"), 50)
    p1 = win(sb.t("phy_1s.csv"), b) if sb is not None else pd.DataFrame()
    if len(p1):
        crc = pd.to_numeric(p1["crc_fail"], errors="coerce").sum()
        ok = pd.to_numeric(p1["ok"], errors="coerce").sum()
        m["rx_crc_fail_pct_counters"] = pct(crc, crc + ok)
        tr = pd.to_numeric(p1["train"], errors="coerce").sum()
        m["rx_train_clean_pct"] = pct(pd.to_numeric(p1["train_ok"], errors="coerce").sum(), tr)
    return m, it, mm


# ======================================================================================== charts (SVG, inline)
def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.size": 9, "axes.edgecolor": COL["grid"], "axes.labelcolor": COL["ink2"],
                         "xtick.color": COL["ink2"], "ytick.color": COL["ink2"], "axes.grid": True,
                         "grid.color": COL["grid"], "grid.linewidth": 0.6, "axes.spines.top": False,
                         "axes.spines.right": False, "svg.fonttype": "none", "font.family": "sans-serif",
                         "legend.frameon": False})
    return plt


def svg(fig):
    plt = _plt()
    buf = io.StringIO()
    fig.savefig(buf, format="svg", bbox_inches="tight")
    plt.close(fig)
    s = buf.getvalue()
    return s[s.index("<svg"):]


def chart_timeline(run, frames_by_dir, items_by_dir):
    """top: application bytes delivered (cumulative); bottom: fate of every frame over time"""
    plt = _plt()
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9.5, 4.6), sharex=True, gridspec_kw={"height_ratios": [1.3, 1]})
    t0 = run.start
    any_line = False
    for k, ((a, b), it) in enumerate(items_by_dir.items()):
        if not len(it):
            continue
        d = it[it["delivered"] == True].sort_values("t_rx") if "delivered" in it else it.iloc[0:0]  # noqa: E712
        if len(d):
            ax1.step(d["t_rx"] - t0, d["bytes"].cumsum() / 1e3, where="post", lw=2, color=COL[f"dir{k % 2}"],
                     label=f"{a}→{b}")
            any_line = True
    ax1.set_ylabel("chat bytes delivered (kB)")
    if any_line:
        ax1.legend(loc="upper left")
    lanes = []
    for k, ((a, b), f) in enumerate(frames_by_dir.items()):
        if not len(f):
            continue
        f = f[f["outcome"] != "n/a"]
        y0 = 2 * k
        lanes += [(y0 + 0.5, f"{a}→{b} data"), (y0 + 1.5, f"{a}→{b} ACK")]
        for oc in ("ok", "crc", "miss"):
            sub = f[f["outcome"] == oc]
            y = y0 + np.where(sub["mt"].isin(["BA", "WBA"]), 1.5, 0.5) + np.random.default_rng(1).uniform(
                -0.3, 0.3, len(sub))
            ax2.scatter(sub["t_ref"] - t0, y, s=9 if oc == "ok" else 14, color=COL[oc], linewidths=0,
                        label={"ok": "decoded", "crc": "CRC failed", "miss": "missed"}[oc] if k == 0 else None,
                        alpha=0.55 if oc == "ok" else 0.9)
    if lanes:
        ax2.set_yticks([y for y, _ in lanes], [n for _, n in lanes])
        ax2.legend(loc="upper center", bbox_to_anchor=(0.5, -0.28), ncol=3)
    ax2.set_xlabel("time since the run started (s)")
    ax2.grid(axis="y", visible=False)
    return svg(fig)


def chart_positions(dirs):
    """decoded % by position in the burst, per direction"""
    plt = _plt()
    fig, ax = plt.subplots(figsize=(5.2, 2.8))
    labels = ["pos 1", "pos 2", "pos 3", "pos 4", "Block ACK"]
    x = np.arange(len(labels))
    w = 0.8 / max(1, len(dirs))
    for k, m in enumerate(dirs):
        vals = [m.get(f"data_ok_pct_pos{p}") for p in range(1, 5)] + [m.get("ack_return_ok_pct")]
        v = [np.nan if x_ is None else x_ for x_ in vals]
        bars = ax.bar(x + (k - (len(dirs) - 1) / 2) * w, v, w * 0.92, color=COL[f"dir{k % 2}"], label=m["dir"])
        for r, val in zip(bars, v):
            if not np.isnan(val):
                ax.text(r.get_x() + r.get_width() / 2, val + 1, f"{val:.0f}", ha="center", fontsize=7,
                        color=COL["ink2"])
    ax.set_xticks(x, labels)
    ax.set_ylim(0, 110)
    ax.set_ylabel("decoded at the other PC (%)")
    ax.legend(loc="lower right")
    return svg(fig)


def chart_wait(run, dirs_sessions):
    plt = _plt()
    fig, ax = plt.subplots(figsize=(4.4, 2.8))
    for k, (a, b) in enumerate(dirs_sessions):
        tx = run.s[a].t("csma_txop.csv")
        if not len(tx):
            continue
        v = np.sort(pd.to_numeric(tx[(tx["kind"] == "R") & (tx["dst"] == b)]["att_ms"], errors="coerce").dropna())
        if len(v):
            ax.plot(v, np.arange(1, len(v) + 1) / len(v) * 100, lw=2, color=COL[f"dir{k % 2}"], label=f"{a}→{b}")
    ax.set_xlabel("channel access wait of a data burst (ms)")
    ax.set_ylabel("% of bursts ≤ x")
    ax.legend(loc="lower right")
    return svg(fig)


def chart_compare(rows, keys):
    """grouped bars: one group per figure, one bar per run+direction"""
    plt = _plt()
    labels = [lab for _, lab, _ in keys]
    fig, axes = plt.subplots(1, len(keys), figsize=(min(11, 2.2 * len(keys)), 2.9))
    axes = np.atleast_1d(axes)
    for ax, (key, lab, unit) in zip(axes, keys):
        vals = [(r.get(key) if r.get(key) is not None else np.nan) for r in rows]
        cols = [COL.get(r["variant"], COL["extra"][i % 4]) for i, r in enumerate(rows)]
        bars = ax.bar(np.arange(len(rows)), vals, 0.75, color=cols)
        for b_, v in zip(bars, vals):
            if not np.isnan(v):
                ax.text(b_.get_x() + b_.get_width() / 2, v, f"{v:.3g}", ha="center", va="bottom", fontsize=7,
                        color=COL["ink"])
        ax.set_title(f"{lab}" + (f" ({unit})" if unit else ""), fontsize=8, color=COL["ink"])
        ax.set_xticks(np.arange(len(rows)), [f"{r['variant']} {r['dir']}" for r in rows], rotation=60, fontsize=7)
        ax.grid(axis="x", visible=False)
    fig.tight_layout()
    return svg(fig)


# ======================================================================================== report
FIGS = [  # (key, label, unit, better: +1 higher / -1 lower / 0)
    ("window_s", "time both flowgraphs ran (s)", "", 0),
    ("items_sent", "chat items sent", "", 0),
    ("items_delivered_pct", "chat items delivered", "%", 1),
    ("file_goodput_kBps_total", "file / image goodput (all files)", "kB/s", 1),
    ("file_goodput_kBps_med", "file / image goodput (median file)", "kB/s", 1),
    ("text_e2e_s_med", "text: typed → shown at the other PC (median)", "s", -1),
    ("bridge_delivered_pct", "bridge messages delivered", "%", 1),
    ("bridge_resent_segs", "segments resent by the bridge", "", -1),
    ("data_txops", "data bursts", "", 0),
    ("frames_per_burst", "frames per burst (median)", "", 1),
    ("ba_back_pct", "Block ACK came back", "%", 1),
    ("ba_rtt_ms_med", "burst → Block ACK (median)", "ms", -1),
    ("access_wait_ms_med", "channel access wait (median)", "ms", -1),
    ("access_wait_ms_p90", "channel access wait (90 %)", "ms", -1),
    ("p_wait_ms_med", "  of it in p-persistence (median)", "ms", -1),
    ("queue_wait_ms_med", "queueing delay of a burst's oldest frame (median)", "ms", -1),
    ("retx_in_bursts_pct", "retransmissions among frames sent", "%", -1),
    ("frames_per_delivered_sn", "frames sent per frame delivered", "", -1),
    ("retry_drops", "frames dropped after all retries", "", -1),
    ("rx_dup_pct", "needless resends seen by the receiver", "%", -1),
    ("data_ok_pct", "data frames decoded", "%", 1),
    ("data_crc_pct", "data frames: CRC failed", "%", -1),
    ("data_miss_pct", "data frames: missed (no sync)", "%", -1),
    ("data_ok_pct_pos1", "  decoded, position 1 of the burst", "%", 1),
    ("data_ok_pct_pos2", "  decoded, position 2", "%", 1),
    ("data_ok_pct_pos3", "  decoded, position 3", "%", 1),
    ("data_ok_pct_pos4", "  decoded, position 4", "%", 1),
    ("ack_return_ok_pct", "Block ACK frames of the receiver decoded by the sender", "%", 1),
    ("lost_rx_tx_pct", "frames lost: receiver was itself transmitting", "%", -1),
    ("lost_overlap_pct", "frames lost: a third node's frame overlapped", "%", -1),
    ("lost_clear_pct", "frames lost on a clear channel (receiver deaf)", "%", -1),
    ("clear_ok_pct", "decoded when the channel was clear", "%", 1),
    ("first_frame_ok_pct", "first frame of a transmission decoded", "%", 1),
    ("inside_frame_ok_pct", "later frames of a transmission decoded", "%", 1),
    ("crc_of_detected_pct", "CRC failures among frames found", "%", -1),
    ("prefec_ber_mean", "pre-FEC bit error rate (decoded frames)", "", -1),
    ("fec_frames_pct", "decoded frames that needed FEC", "%", -1),
    ("frame_latency_ms_med", "frame end on air → decoded (median)", "ms", -1),
    ("payload_efficiency_pct", "payload / bytes on the air", "%", 1),
    ("airtime_s", "airtime of this sender", "s", 0),
    ("dgrams_sent", "datagrams sent", "", 0),
    ("dgrams_lost_pct", "datagrams lost", "%", -1),
    ("dgram_delay_ms_med", "datagram delay (median, clock-corrected)", "ms", -1),
    ("dgram_jitter_ms", "datagram inter-arrival jitter (std)", "ms", -1),
    ("busy_pct_med", "channel busy (sender's carrier sense, median)", "%", 0),
    ("rx_crc_fail_pct_counters", "receiver CRC failures (all frames, 1 s counters)", "%", -1),
    ("rx_train_clean_pct", "training words decoded clean at the receiver", "%", 1),
]
KEY_FIGS = [("file_goodput_kBps_total", "file goodput", "kB/s"), ("ba_back_pct", "Block ACK back", "%"),
            ("data_ok_pct", "data decoded", "%"), ("retx_in_bursts_pct", "retransmitted", "%"),
            ("access_wait_ms_med", "access wait", "ms")]

CSS = """
body{font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#0b0b0b;background:#fcfcfb;margin:0}
main{max-width:1100px;margin:0 auto;padding:24px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:18px;margin:32px 0 6px;border-top:1px solid #e4e3df;padding-top:18px}
h3{font-size:15px;margin:18px 0 6px} .muted{color:#52514e} .small{font-size:12px}
table{border-collapse:collapse;margin:8px 0;font-size:12.5px} th,td{padding:4px 8px;border-bottom:1px solid #eeede9;
text-align:right;vertical-align:top} th:first-child,td:first-child{text-align:left} th{color:#52514e;font-weight:600}
td.best{font-weight:700} .tag{display:inline-block;padding:1px 7px;border-radius:9px;font-size:11px;color:#fff}
.chart{margin:8px 0;overflow-x:auto} .grid{display:flex;gap:16px;flex-wrap:wrap} .warn{color:#a35200}
code{font-size:12px;background:#f0efec;padding:1px 4px;border-radius:3px}
details{margin:6px 0} summary{cursor:pointer;color:#52514e}
"""


def fmt(v):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "–"
    if isinstance(v, float):
        return f"{v:.2e}" if (v != 0 and abs(v) < 0.01) else f"{v:g}"
    return html.escape(str(v))


def table(rows, cols, head=None, best=None):
    h = "<table><tr>" + "".join(f"<th>{html.escape(c)}</th>" for c in (head or cols)) + "</tr>"
    for r in rows:
        h += "<tr>" + "".join(f"<td>{fmt(r.get(c))}</td>" for c in cols) + "</tr>"
    return h + "</table>"


def comparison_table(rows):
    """figures down, run+direction across; the best value of a row in bold"""
    h = "<table><tr><th>figure</th>" + "".join(
        f"<th><span class='tag' style='background:{COL.get(r['variant'], '#888')}'>{html.escape(r['variant'])}</span>"
        f"<br>{html.escape(r['dir'])}<br><span class='small muted'>{html.escape(r['run'].split(' · ')[1])}</span></th>"
        for r in rows) + "</tr>"
    for key, lab, unit, better in FIGS:
        vals = [r.get(key) for r in rows]
        if all(v is None for v in vals):
            continue
        nums = [v for v in vals if isinstance(v, (int, float)) and v is not None and not
                (isinstance(v, float) and math.isnan(v))]
        b = (max(nums) if better > 0 else min(nums)) if (better and len(nums) > 1 and len(set(nums)) > 1) else None
        h += f"<tr><td>{html.escape(lab)}{' (' + unit + ')' if unit else ''}</td>" + "".join(
            f"<td class='{'best' if (b is not None and v == b) else ''}'>{fmt(v)}</td>" for v in vals) + "</tr>"
    return h + "</table>"


def text_table(rows):
    w = max(len(lab) + len(unit) + 3 for _, lab, unit, _ in FIGS)
    cols = [f"{r['variant']} {r['dir']}" for r in rows]
    out = [" " * w + "".join(f"{c:>14s}" for c in cols)]
    for key, lab, unit, _ in FIGS:
        vals = [r.get(key) for r in rows]
        if all(v is None for v in vals):
            continue
        name = f"{lab} ({unit})" if unit else lab
        out.append(f"{name:{w}s}" + "".join(f"{fmt(v):>14s}" for v in vals))
    return "\n".join(out)


def settings_table(runs):
    keys = sorted({k for r in runs for k in r.settings if k.startswith(("CDP_", "TL_")) and k not in
                   ("CDP_MY_ID", "CDP_DEBUG_DIR", "CDP_HOME", "CDP_PEERS", "CDP_DEST", "CDP_ARQ_PORT",
                    "CDP_UDP_PORT", "CDP_UDP_OUT_PORT", "CDP_CTL_PORT")})
    diff = [k for k in keys if len({str(r.settings.get(k, "")) for r in runs}) > 1]
    same = [k for k in keys if k not in diff]
    h = "<table><tr><th>setting</th>" + "".join(f"<th>{html.escape(r.name)}</th>" for r in runs) + "</tr>"
    for k in diff:
        h += f"<tr><td><b>{k}</b></td>" + "".join(f"<td><b>{fmt(r.settings.get(k))}</b></td>" for r in runs) + "</tr>"
    h += "</table>"
    if same:
        h += "<details><summary>settings equal in every run</summary>" + table(
            [{"k": k, "v": runs[0].settings.get(k)} for k in same], ["k", "v"], ["setting", "value"]) + "</details>"
    return h


def analyze(paths, out, only_list=False):
    tmp = tempfile.mkdtemp(prefix="cdp_analyze_")
    try:
        sess = []
        for d in find_sessions(paths, tmp):
            try:
                sess.append(Session(d))
            except Exception as e:
                print(f"  ! {d}: {e}", file=sys.stderr)
        if not sess:
            print("no session folders found (they contain flowgraph.json / session.json / chat.csv)")
            return 1
        uniq = {}
        for x in sess:                                   # the same session given twice (zip + folder, two copies)
            uniq.setdefault((x.node, round(x.t0_s, 1), x.dir.name), x)
        if len(uniq) < len(sess):
            print(f"  {len(sess) - len(uniq)} duplicate session(s) ignored")
        sess = list(uniq.values())
        dead = [x for x in sess if not x.fg_windows and not x.fg_connected]
        for x in dead:
            print(f"  {x.label} {x.dir.name}: the flowgraph never ran - not analysed"
                  + (f" ({x.health_text()})" if x.health_text() else ""))
        sess = [x for x in sess if x not in dead] or sess
        keys = {}
        for x in sess:
            if getattr(x, "key", ""):
                keys.setdefault(x.key, set()).add(x.node)
        for k, ns in keys.items():
            if len(ns) > 1:
                print(f"  note: node IDs {sorted(ns)} are the same PC (key {k})")
        runs = group_runs(sess)
        print(f"{len(sess)} session(s) -> {len(runs)} run(s)")
        for r in runs:
            print(f"  {r.name}: " + ", ".join(f"{s.label} {s.dir.name}" for s in r.s.values())
                  + ("  [old log format: no frame matching]" if r.old_format else ""))
            for s in r.s.values():
                if s.health_text():
                    print(f"      ! node {s.node}: {s.health_text()}")
            for k, v in r.settings_mismatch.items():
                print(f"      ! settings differ: {k}: {v}")
        if only_list:
            return 0
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        all_rows, all_frames, all_items, sections = [], [], [], []
        for r in runs:
            # clock offsets: each node against a node it actually exchanged frames with (chained from the reference)
            known, todo = [r.nodes[0]], list(r.nodes[1:])
            while todo:
                best = None
                for n in todo:
                    for k in known:
                        estimate_offset.step = None
                        off, lat, how, cnt = estimate_offset(r.s[k], r.s[n])
                        two = how.startswith("two-way")
                        cand = (two, cnt, n, k, off, lat, how, getattr(estimate_offset, "step", None))
                        if best is None or cand[:2] > best[:2]:
                            best = cand
                two, cnt, n, k, off, lat, how, st = best
                if k != r.nodes[0]:
                    how += f" (via node {k})"
                tr = offset_track(r.s[k], r.s[n], lat)
                if tr is not None:
                    r.track[n] = (k, tr[0], tr[1])
                    st = 1e3 * float(tr[1].max() - tr[1].min())
                    off = float(np.median(tr[1]))
                if st is not None and st > 20:
                    how += f"; offset moved {st:.0f} ms during the run (clock step/slew, e.g. NTP) - tracked"
                    print(f"      ! {r.name}: node {n}'s clock moved {st:.0f} ms against node {k} during the run "
                          f"(tracked in 30 s steps)")
                r.offset[n] = r.offset.get(k, 0.0) + off
                r.offset_how[n], r.latency[n] = how, lat
                known.append(n)
                todo.remove(n)
            r.compute_windows()
            for x in r.nodes:
                for y in r.nodes:
                    if x < y:
                        print(f"  {r.name}: nodes {x} and {y} running together {r.window_s_pair(x, y):.0f} s")
            dirs = [(a, b) for a in r.nodes for b in r.nodes if a != b]
            if len(r.nodes) == 1:                           # one PC only: its peers from the logs
                s = r.s[r.nodes[0]]
                peers = set()
                for name, col in (("chat.csv", "peer"), ("csma_txop.csv", "dst")):
                    df = s.t(name)
                    if len(df) and col in df:
                        peers |= {int(x) for x in pd.to_numeric(df[col], errors="coerce").dropna() if x != 255}
                dirs = [(r.nodes[0], p) for p in sorted(peers)]
            fr, rows, its = {}, [], {}
            for a, b in dirs:
                f = match_frames(r, a, b) if b in r.s else tx_frames(r.s[a]).assign(outcome="n/a") \
                    if r.s[a].has("phy_tx.csv") else pd.DataFrame()
                if len(f) and b not in r.s:
                    f = f[(f["dst"] == b) | (f["dst"] == 255)].assign(t_ref=lambda x: x["air_end"])
                fr[(a, b)] = f
                m, it, mm = direction(r, a, b, f)
                rows.append(m)
                its[(a, b)] = it
                if len(f):
                    all_frames.append(f.assign(run=r.id))
                if len(it):
                    all_items.append(it.assign(run=r.id, level="chat"))
                if len(mm):
                    all_items.append(mm.assign(run=r.id, level="bridge"))
            for m in rows:                                  # the Block ACKs that answer a -> b travel b -> a
                back = next((x for x in rows if x["from"] == m["to"] and x["to"] == m["from"]), None)
                m["ack_return_ok_pct"] = back.get("ba_ok_pct") if back else None
            all_rows += rows
            sections.append(run_section(r, rows, fr, its))
        # ---- files
        pd.DataFrame(all_rows).to_csv(out / "runs.csv", index=False)
        if all_frames:
            cols = ["run", "from", "to", "ta", "t_ref", "air_end", "h", "msg_id", "dst", "plen", "flen", "pre", "mt",
                    "sn", "bsn", "idx", "cnt", "retry", "noack", "svc", "mid", "seg", "segs", "useq", "first",
                    "outcome", "cause", "t_rx", "latency_ms", "fec", "cbits", "cuts"]
            fa = pd.concat(all_frames, ignore_index=True)
            fa[[c for c in cols if c in fa]].to_csv(out / "frames.csv", index=False)
        if all_items:
            pd.concat(all_items, ignore_index=True).to_csv(out / "items.csv", index=False)
        txt = text_table(all_rows)
        (out / "summary.txt").write_text(txt + "\n")
        (out / "report.html").write_text(report_html(runs, all_rows, sections))
        print()
        print(txt)
        print(f"\nreport: {out / 'report.html'}")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_section(r, rows, fr, its):
    h = f"<h2 id='{html.escape(r.id)}'>Run {html.escape(r.name)}</h2>"
    h += f"<p class='muted'>{html.escape(r.version)}"
    if r.simulated:
        h += " · <b>simulated</b> (tools/sim_v7_logs.py)"
    if r.note:
        h += f" · note: {html.escape(r.note)}"
    h += f" · {r.end - r.start:.0f} s of logs</p>"
    srows = [{"node": n, "host": s.host, "folder": s.dir.name, "start": datetime.datetime.fromtimestamp(s.start)
              .strftime("%H:%M:%S"), "dur": f"{s.end - s.start:.0f} s",
              "clock": ("reference" if n == r.nodes[0] else f"{1e3 * r.offset[n]:+.1f} ms ({r.offset_how[n]})"),
              "fmt": "v7 (frames)" if not s.old_format else "old (no frame logs)"} for n, s in r.s.items()]
    h += table(srows, ["node", "host", "folder", "start", "dur", "clock", "fmt"],
               ["node", "host", "session folder", "start", "logged", "clock vs reference", "log format"])
    for n, s in r.s.items():
        if s.health_text():
            h += f"<p class='warn'>Node {n}: {html.escape(s.health_text())}.</p>"
    if len(r.nodes) > 1:
        fmtw = lambda t: datetime.datetime.fromtimestamp(t).strftime("%H:%M:%S")
        h += "<p class='muted'>Periods when both flowgraphs of a pair ran (MAC, ARQ and frame figures use only these):"
        for x in r.nodes:
            for y in r.nodes:
                if x < y:
                    w = r.pair_windows(x, y)
                    h += (f"<br>nodes {x} &amp; {y}: " + (", ".join(f"{fmtw(a)}–{fmtw(b)}" for a, b in w)
                                                          or "<b>never at the same time</b>")
                          + f" = {r.window_s_pair(x, y):.0f} s")
        h += "</p>"
    if r.settings_mismatch:
        h += "<p class='warn'>Settings differ between the PCs of this run: " + ", ".join(
            f"{k}: {html.escape(v)}" for k, v in r.settings_mismatch.items()) + "</p>"
    if len(r.nodes) < 2:
        h += "<p class='warn'>Only one PC's logs: figures of the sender only (no frame-by-frame match).</p>"
    if r.old_format:
        h += ("<p class='warn'>Old log format (before v7.0.0): no phy_tx / phy_rx, so frames cannot be matched; "
              "MAC and app figures only.</p>")
    if any(len(f) for f in fr.values()) or any(len(i) for i in its.values()):
        h += "<div class='chart'>" + chart_timeline(r, fr, its) + "</div>"
    g = ""
    if any(m.get("data_ok_pct_pos1") is not None for m in rows):
        g += "<div class='chart'>" + chart_positions(rows) + "</div>"
    if any(r.s[a].has("csma_txop.csv") for a, _ in fr):
        g += "<div class='chart'>" + chart_wait(r, list(fr)) + "</div>"
    if g:
        h += f"<div class='grid'>{g}</div>"
    h += comparison_table(rows)
    # items detail
    for (a, b), it in its.items():
        if len(it):
            it2 = it.assign(e2e=lambda x: x["e2e_s"].round(2), t=lambda x: (x["t_queued"] - r.start).round(1))
            h += f"<details><summary>chat items {a}→{b} ({len(it)})</summary>" + table(
                it2.to_dict("records"), ["t", "id", "kind", "name", "bytes", "res_tx", "dur_s", "kBps_tx",
                                         "delivered", "e2e"],
                ["t (s)", "id", "kind", "name", "bytes on link", "sender result", "send time (s)", "kB/s",
                 "arrived", "typed→shown (s)"]) + "</details>"
    ev = {n: s.events() for n, s in r.s.items()}
    if any(ev.values()):
        h += "<details><summary>events.log counts</summary>" + table(
            [{"node": n, "kind": k, "n": v} for n, e in ev.items() for k, v in sorted(e.items())],
            ["node", "kind", "n"]) + "</details>"
    return h


def report_html(runs, rows, sections):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    h = (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>CDP link analysis {now}</title>"
         f"<style>{CSS}</style></head><body><main>")
    h += (f"<h1>CDP link analysis</h1><p class='muted'>cdp_analyze.py {TOOL_VERSION} · {now} · {len(runs)} run(s). "
          "Directions are written sender→receiver. Bold = best value of a row. Figures are explained in the "
          "v7.0.0 report (chapter: the analysis program).</p>")
    two = [r for r in rows if r.get("two_sided")]
    if len(rows) > 1:
        h += "<h2>All runs side by side</h2>"
        h += "<div class='chart'>" + chart_compare(rows, KEY_FIGS) + "</div>"
        h += comparison_table(rows)
        h += "<h3>Settings</h3>" + settings_table(runs)
        # per variant aggregate
        byv = {}
        for r in two or rows:
            byv.setdefault(r["variant"], []).append(r)
        if len(byv) > 1:
            agg = []
            for v, rs in byv.items():
                a = {"variant": v, "dir": "all", "run": f"{v} · mean of {len(rs)}"}
                for key, *_ in FIGS:
                    nums = [x.get(key) for x in rs if isinstance(x.get(key), (int, float))]
                    a[key] = float(f"{np.mean(nums):.4g}") if nums else None
                agg.append(a)
            h += "<h3>By version (mean over runs and directions)</h3>" + comparison_table(agg)
    h += "<p class='small muted'>Runs: " + " · ".join(f"<a href='#{html.escape(r.id)}'>{html.escape(r.name)}</a>"
                                                       for r in runs) + "</p>"
    h += "".join(sections)
    h += "</main></body></html>"
    return h


def main():
    ap = argparse.ArgumentParser(description="CDP link log analysis (v7.0.0): match sent / received, compare runs")
    ap.add_argument("paths", nargs="+", help="session folders, exported zips, or folders that contain them")
    ap.add_argument("-o", "--out", default=None, help="output folder (default analysis_<date>_<time>)")
    ap.add_argument("--list", action="store_true", help="only list sessions and runs")
    a = ap.parse_args()
    out = a.out or f"analysis_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}"
    sys.exit(analyze(a.paths, out, a.list))


if __name__ == "__main__":
    main()
