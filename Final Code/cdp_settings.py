#!/usr/bin/env python3
"""
cdp_settings.py - v7.0.0: one settings file (settings.txt next to cdp_daemon.py) for everything you may want to change
between test runs, the version tag of this build (VERSION), and the editor the login screen opens.

settings.txt is plain text, one setting per line (a comment after a value needs two spaces before the #):

    # comment
    CDP_MAC_P = 0.2
    CDP_TX_ATT = 20

Order of precedence (last wins):  built-in default  <  environment variable  <  settings.txt  <  --set KEY=VALUE
A key that is missing from settings.txt (or has an empty value) keeps the environment / built-in value.

The daemon applies the file to its own environment before it starts the flowgraph, so GNU Radio Companion and
`--direct` both see the same values. Every session folder gets a copy (settings.txt) and session.json lists the values
in effect (key "settings"), so cdp_analyze.py can tell which settings each run used.

    python3 cdp_settings.py                 # print the settings in effect and where each comes from
    python3 cdp_settings.py --defaults      # print a complete settings.txt with the built-in defaults
"""
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILE = HERE / "settings.txt"

# (key, built-in default, group, what it does). The default is the one the flowgraph / daemon uses when nothing sets it.
SPEC = [
    # radio
    ("CDP_FREQ", "1250e6", "Radio", "carrier frequency, Hz (TX and RX). Both PCs must use the same"),
    ("CDP_TX_ATT", "20", "Radio", "TX attenuation, dB (0 = full power; more = weaker). 20 dB was the clean setting"),
    ("CDP_RX_GAIN", "64", "Radio", "RX manual gain, dB (Pluto 0..71)"),
    ("CDP_SAMP_RATE", "1e6", "Radio", "sample rate, S/s (4 samples/symbol: 1e6 -> 250 kbit/s BPSK on the air)"),
    # MAC: channel access
    ("CDP_MAC_P", "0.2", "MAC access", "p-persistence: chance to start a backoff in a free slot (0.05..1)"),
    ("CDP_MAC_SLOT", "0.002", "MAC access", "slot time, s"),
    ("CDP_MAC_SIFS", "0.001", "MAC access", "gap before the Block ACK, s (B ships 0.012: RX of the sender is back on)"),
    ("CDP_MAC_DIFS", "0", "MAC access", "wait after the channel went free, s (0 = auto: SIFS + TURN + 2 slots = 30 ms in A, 41 ms in B; a value > 0 replaces it)"),
    ("CDP_MAC_TURN", "0.025", "MAC access", "TX/RX turnaround allowance in the NAV / Block ACK wait, s"),
    ("CDP_MAC_TXOP", "0.25", "MAC access", "longest burst (TXOP), s"),
    ("CDP_MAC_CWMIN", "15", "MAC access", "smallest contention window, slots"),
    ("CDP_MAC_CWMAX", "63", "MAC access", "largest contention window, slots"),
    ("CDP_MAC_KMAX", "5", "MAC access", "backoff stages (CW doubles per failed burst up to CWMAX)"),
    # ARQ
    ("CDP_ARQ_M", "4", "ARQ", "frames per burst (M)"),
    ("CDP_ARQ_N", "16", "ARQ", "selective-repeat window (N frames)"),
    ("CDP_MAC_RETRY", "7", "ARQ", "retries per frame before it is dropped"),
    ("CDP_MAC_BA_TO", "0.070", "ARQ", "Block ACK timeout after the burst, s"),
    ("CDP_MAC_PRE1", "256", "ARQ (B only)", "preamble of the first frame of a transmission, bytes"),
    ("CDP_MAC_PRE_IN", "64", "ARQ (B only)", "preamble of frames 2..M inside a burst, bytes"),
    ("CDP_MAC_DUP_AFTER", "4", "ARQ (B only)", "send a frame twice once it was retried this often (0 = never)"),
    ("CDP_MAC_WBA", "1", "ARQ (B only)", "1 = window Block ACK (16-bit bitmap of the window), 0 = per-burst bitmap"),
    ("CDP_MAC_UNK_LAST", "0", "ARQ (B only)", "1 = frames whose Block ACK was lost go after new frames (v7.0.1), "
                                              "0 = resent first"),
    # bridge / app
    ("CDP_MSS", "1000", "Bridge", "segment size of a message, bytes (one segment = one MAC frame)"),
    ("CDP_INFLIGHT", "32", "Bridge", "segments handed to the MAC before their ACK"),
    ("CDP_MSG_STALL", "60", "Bridge", "a message without progress for this long fails, s"),
    ("CDP_UDP_QUEUE", "32", "Bridge", "datagrams waiting at the MAC per destination"),
    ("CDP_PRESENCE_S", "5", "App", "presence broadcast period, s"),
    ("CDP_ENCRYPT", "1", "App", "1 = encrypt chat items once the peer's key is known"),
    ("CDP_XZ_MIN", "16384", "App", "documents / files at least this long are xz-compressed (0 = never)"),
    ("CDP_XZ_LEVEL", "6", "App", "xz preset 0..9"),
    ("TL_IMG_MAX_PX", "800", "App", "images are scaled to at most this many pixels per side"),
    ("TL_IMG_QUALITY", "70", "App", "JPEG quality of sent images"),
    ("CDP_FAST", "1", "App", "1 = use the C++ kernels (cdp_fast) when they build"),
    ("CDP_RUN_NOTE", "", "Test run", "free text saved with the logs (e.g. 'A, 2 m, line of sight')"),
]
KEYS = {k for k, *_ in SPEC}
DEFAULT = {k: d for k, d, *_ in SPEC}


def version():
    """-> (version, variant, description) from the VERSION file, e.g. ('7.0.0-A', 'A', 'MAC of v6.9.1')"""
    try:
        lines = [l.strip() for l in (HERE / "VERSION").read_text().splitlines() if l.strip()]
    except OSError:
        return "?", "?", ""
    v = lines[0]
    return v, v.rsplit("-", 1)[-1] if "-" in v else "?", " ".join(lines[1:])


def parse(text):
    """settings.txt text -> {key: value} (only lines KEY = VALUE; comments after # are removed)"""
    out = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        line = re.split(r"\s{2,}#|\t#", line, maxsplit=1)[0].strip()   # comment: two spaces (or a tab) then #
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k:
            out[k] = v
    return out


def read(path=FILE):
    try:
        return parse(Path(path).read_text())
    except OSError:
        return {}


def argv_sets(argv=None):
    """--set KEY=VALUE pairs from the command line"""
    argv = sys.argv[1:] if argv is None else argv
    out = {}
    for i, a in enumerate(argv):
        kv = a[6:] if a.startswith("--set=") else (argv[i + 1] if a == "--set" and i + 1 < len(argv) else None)
        if kv and "=" in kv:
            k, v = kv.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def apply(path=FILE, env=None, argv=None):
    """Put settings.txt (and --set) into the environment. -> {key: (value, source)} for every SPEC key"""
    env = os.environ if env is None else env
    src = {k: ("env" if env.get(k, "") != "" else "default") for k in KEYS}
    for k, v in read(path).items():
        if v != "":
            env[k] = v
            src[k] = "settings.txt"
    for k, v in argv_sets(argv).items():
        env[k] = v
        src[k] = "--set"
    ver, var, _ = version()
    env["CDP_VERSION"] = ver
    env["CDP_VARIANT"] = var
    return {k: (env.get(k, DEFAULT.get(k, "")) or DEFAULT.get(k, ""), src.get(k, "default")) for k in DEFAULT}


def effective(env=None):
    env = os.environ if env is None else env
    return {k: (env.get(k) or DEFAULT[k]) for k in DEFAULT}


def write(values, path=FILE, header=None):
    """values {key: value} -> settings.txt (grouped, commented). Keys with an empty value are written commented out."""
    ver, _, desc = version()
    lines = [f"# CDP link {ver} settings - {desc}".rstrip(" -"),
             "# KEY = VALUE, one per line. This file wins over environment variables; --set KEY=VALUE wins over it.",
             "# Both PCs should use the same file for a fair test (the radio settings must match)."]
    if header:
        lines += [f"# {h}" for h in header]
    group = None
    for k, d, g, what in SPEC:
        if g != group:
            lines += ["", f"# ---- {g}"]
            group = g
        v = values.get(k, "")
        lines.append(f"{'' if v != '' else '# '}{k} = {v if v != '' else d}    # {what}")
    extra = {k: v for k, v in values.items() if k not in KEYS and v != ""}
    if extra:
        lines += ["", "# ---- other"] + [f"{k} = {v}" for k, v in sorted(extra.items())]
    Path(path).write_text("\n".join(lines) + "\n")


def main():
    if "--defaults" in sys.argv:
        write(DEFAULT, path="/dev/stdout")
        return
    eff = apply(env=dict(os.environ))
    ver, var, desc = version()
    print(f"version {ver} ({desc})  settings file {FILE}")
    for k, d, g, what in SPEC:
        v, s = eff[k]
        print(f"  {k:18s} {v:>10s}   {s:12s} {what}")


if __name__ == "__main__":
    main()
