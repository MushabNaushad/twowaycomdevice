# CDP link v7.0.0 (A and B) – start here

Two builds of the same program that differ only in the MAC/ARQ block (`epy_csma`):

| | 7.0.0-A | 7.0.0-B |
|---|---|---|
| MAC/ARQ | v6.9.1, unchanged | v6.9.3 |
| Block ACK | positional: 4-bit bitmap of the burst | window: 16-bit bitmap of the receiver's window |
| preamble | 128 B on every frame | 256 B first frame, 64 B inside a burst, one postamble per burst |
| duplicates | – | a frame retried 4× goes twice |
| SIFS (default) | 1 ms | 12 ms |

Same in both: BPSK only, 1250 MHz, TX att 20 dB, RX gain 64 dB, p = 0.2, M = 4, N = 16; the chat app with
dashboard, encryption, voice, xz for long files; the v7 logs (every frame on both PCs), settings file, log export,
and `cdp_analyze.py`. The VERSION file says which build a folder is; every log folder is tagged with it.

## Run a test

```bash
# on both PCs, in the same build's folder (A on both, or B on both)
python3 cdp_daemon.py                       # login -> GNU Radio Companion -> chat
python3 cdp_daemon.py --direct              # without the GRC window (after one run from GRC)
python3 cdp_daemon.py --set CDP_MAC_P=0.3   # change one setting for this run only
```

Settings: login screen → "⚙ Settings for this run…" (writes `settings.txt`), or edit `settings.txt` by hand.
Order: built-in default < environment variable < `settings.txt` < `--set`. Use the same radio settings on both PCs.
`CDP_RUN_NOTE` is free text kept with the logs (distance, antennas, room…). `python3 cdp_settings.py` prints the
settings in effect and where each comes from.

During the run: "📊 Performance dashboard" (live), "📂 Open session logs".
After: "📦 Export logs" (or "⏻ Close everything", which exports by itself) → `exports/<session>.zip`.

## Analyse

Copy the zips of both PCs – of every run you want to compare, A and B – into one folder:

```bash
python3 cdp_analyze.py runs/            # -> analysis_<date>_<time>/report.html (+ runs.csv, frames.csv, items.csv)
```

Without radios: `python3 tools/sim_v7_logs.py --out sim_logs` makes a simulated two-PC run with this build's real
MAC, framer and logger (`python3 cdp_analyze.py sim_logs`). The simulated channel copies a measured loss pattern; it
tests the programs, it does not predict the radio.

## A fair A/B test

1. Same place, antennas, distance, frequency, attenuation; note them in `CDP_RUN_NOTE`.
2. Alternate: A, B, A, B (the room changes over time; alternating spreads that over both).
3. The same traffic each time: e.g. one text each way, the same image 1→2, then 2→1, then both at once, one
   40 kB document, 20 s of voice.
4. Export on both PCs after every run; analyse everything together at the end.

## Files

`cdp_daemon.py` app · `cdp_settings.py` settings/VERSION · `cdp_analyze.py` analysis · `cdp_dashboard.py`,
`cdp_metrics.py` live dashboard · `v7.0.0_cdp_link.grc` flowgraph (blocks embedded; `cdp_link_epy_*.py` are the
same code, `cdp_link.py` the generated script for `--direct`) · `LOGS.md` every log column ·
`tools/test_v7.py` checks of the v7 parts · `tools/embed_blocks.py` copies edited block files back into the .grc.
The full explanation of every part is the PDF report that came with this build.
