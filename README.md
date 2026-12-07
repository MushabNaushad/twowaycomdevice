# CDP Link

A half-duplex packet radio link for **ADALM-Pluto / AntSDR (AD9361)** radios, built in **GNU Radio 3.10**.
It runs DBPSK with FEC on the PHY, and CSMA/CA with selective-repeat ARQ and Block ACKs on the MAC. On top sit a
socket bridge, a chat app (text, files, voice, encryption), a performance dashboard, per-session logs and an
analysis tool.

Current build: **v7.0.1-B** · carrier **2.49 GHz** · **250 kbit/s** on air · best measured file goodput **51.6 kbit/s**

---

## Contents
- [Features](#features)
- [Specifications](#specifications)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [How it works](#how-it-works)
- [Frame formats](#frame-formats)
- [Logs and analysis](#logs-and-analysis)
- [Measured performance](#measured-performance)
- [Builds](#builds)
- [Repository layout](#repository-layout)
- [Tests and simulation](#tests-and-simulation)
- [Notes](#notes)

---

## Features
- **PHY:** DBPSK, 4 samples/symbol, RRC (α = 0.35), Hamming(31,26) + interleaver, CRC-32
- **Receiver:** DC blocker, squelch with a tracked noise floor, AGC, band-edge FLL (limited to ±150 kHz),
  symbol sync, train-word correlator, NLMS equalizer, Costas loop
- **MAC:** p-persistent CSMA/CA, bursts of up to 4 frames, selective-repeat ARQ (window 16), window Block ACK,
  NAV, TX muting between bursts
- **Bridge:** reliable messages up to 16 MB (segmented, resent end to end) and UDP-style datagrams
- **Chat app:** node discovery, text, files, images, voice (live and recorded), xz compression, encryption
- **Dashboard:** live throughput, channel use, delays, errors, queues, CPU
- **Logs:** every frame on every PC, matched across PCs by CRC-32 hash; exported as one zip per session
- **Analyzer:** per-direction delivery, loss causes, Block ACK return, resends, latency, clock-offset tracking
- **Speed:** optional C++ kernels for the per-sample Python blocks (with an automatic NumPy fallback)

## Specifications

| Parameter | Value |
|---|---|
| Radio | ADALM-Pluto / AntSDR (AD9361), libiio at `ip:192.168.1.10` |
| Carrier | 2.490 GHz (TX and RX) |
| Sample rate | 1 MS/s |
| Modulation | DBPSK, 4 samples/symbol |
| Symbol rate / raw bit rate | 250 kbaud / 250 kbit/s |
| Pulse shaping | RRC, roll-off 0.35, 45 taps |
| Occupied bandwidth | 337.5 kHz |
| FEC | Hamming(31,26) + column interleaver, rate 0.839 |
| Coded bit rate | 209.7 kbit/s |
| Error detection | CRC-32 |
| Max payload | 2048 B per frame; file segments 1000 B |
| Preamble | 256 B first frame of a burst, 64 B inside a burst |
| TX attenuation | 20 dB while sending, 89.75 dB (muted) between bursts |
| RX gain | 64 dB, manual |
| Pluto buffer | 4096 samples (4.1 ms) |
| Channel access | p-persistent CSMA/CA, p = 0.2 |
| Slot / SIFS / turnaround | 20 ms / 12 ms / 25 ms |
| DIFS | 77 ms (SIFS + turnaround + 2 slots) |
| Contention window | 15–63 slots (0.30–1.26 s), 5 stages |
| Burst / window | M = 4 frames / N = 16 frames |
| Retry limit | 7 retries (8 transmissions) |
| Block ACK | window bitmap (16 bit), timeout 70 ms |
| Error-free ceiling | ≈ 7.6 kB/s (≈ 61 kbit/s) |

## Requirements

**Hardware**
- 2 or more ADALM-Pluto or AntSDR (AD9361/AD9363) radios, one per PC, with 2.4 GHz antennas

**Software** (Linux or macOS)
- GNU Radio 3.10 with `gr-iio` and libiio (on macOS: radioconda)
- Python 3 with `numpy` and `PyQt5`
- Optional:
  - `g++` for the C++ kernels (Fedora: `sudo dnf install gcc-c++`)
  - `sounddevice`, or `pulseaudio-utils` / `alsa-utils`, for voice

## Quick start

Do this on **every PC**, using the same build on all of them.

1. **Get the code**
   ```bash
   git clone <this-repo> cdp_link
   cd cdp_link
   ```
2. **Set the radio settings** in `settings.txt`. They must be the same on every PC:
   ```
   CDP_FREQ = 2490e6
   CDP_MAC_SLOT = 0.02
   ```
   Check what is in effect:
   ```bash
   python3 cdp_settings.py
   ```
3. **Sync the clock** so the logs from different PCs line up:
   - Fedora: `sudo chronyc makestep`
   - macOS: `sudo sntp -sS time.apple.com`
4. **Start the app**, with a different node number on each PC:
   ```bash
   python3 cdp_daemon.py --node 1          # 2, 3, … on the other PCs
   ```
   - On macOS, use the Python that has GNU Radio, e.g. `~/radioconda/bin/python3 cdp_daemon.py --node 2`.
5. **Press ▶ Run (F6)** in GNU Radio Companion. The chat window opens, and other nodes show up in the
   sidebar within about 20 s.
6. **Finish with ⏻ Close everything.** This stops the flowgraph and writes `exports/<date>_<time>_node<N>_<version>.zip`.

Other ways to start:
```bash
python3 cdp_daemon.py --direct              # without the GRC window (after one run from GRC)
python3 cdp_daemon.py --set CDP_MAC_P=0.3   # change one setting for this run only
python3 cdp_daemon.py --shutdown            # close a running session from a terminal
```

Quick link test without the chat app:
```bash
python3 cdp_sock.py arq-send --dest 2 --text "hello"   # reliable
python3 cdp_sock.py arq-listen
python3 cdp_sock.py udp-send --dest 2 --text "hi"      # datagram
python3 cdp_sock.py udp-listen
```

## Configuration

Settings are applied in this order (later wins):
**built-in default < environment variable < `settings.txt` < `--set`**.

You can also change them from the login screen ("⚙ Settings for this run…"). The analyzer warns when PCs ran with
different values.

| Setting | Value | Meaning |
|---|---|---|
| `CDP_FREQ` | `2490e6` | carrier, Hz |
| `CDP_TX_ATT` | `20` | TX attenuation while sending, dB |
| `CDP_RX_GAIN` | `64` | RX gain, dB |
| `CDP_MAC_P` | `0.2` | p-persistence |
| `CDP_MAC_SLOT` | `0.02` | slot time, s |
| `CDP_MAC_SIFS` | `0.012` | gap before the Block ACK, s |
| `CDP_MAC_TURN` | `0.025` | TX/RX turnaround allowance, s |
| `CDP_MAC_DIFS` | `0` | 0 = auto (SIFS + TURN + 2 slots) |
| `CDP_MAC_CWMIN` / `CWMAX` / `KMAX` | `15` / `63` / `5` | contention window |
| `CDP_MAC_TXOP` | `0.25` | longest burst, s |
| `CDP_ARQ_M` / `CDP_ARQ_N` | `4` / `16` | frames per burst / ARQ window |
| `CDP_MAC_RETRY` | `7` | retries per frame |
| `CDP_MAC_BA_TO` | `0.070` | Block ACK timeout, s |
| `CDP_MAC_PRE1` / `CDP_MAC_PRE_IN` | `256` / `64` | preamble bytes: first frame / inside a burst |
| `CDP_MAC_DUP_AFTER` | `4` | send a frame twice after this many retries |
| `CDP_MAC_WBA` | `1` | 1 = window Block ACK, 0 = per-burst bitmap |
| `CDP_MAC_UNK_LAST` | `0` | 1 = frames whose Block ACK was lost go after new frames |
| `CDP_MSS` | `1000` | bytes per file segment |
| `CDP_INFLIGHT` | `32` | segments per destination handed to the MAC at a time |
| `CDP_MSG_STALL` | `60` | a message fails after this many seconds with no segment acknowledged |
| `CDP_ENCRYPT` | `1` | encryption on/off |
| `CDP_XZ_MIN` / `CDP_XZ_LEVEL` | `16384` / `6` | xz compression threshold (bytes) and level |
| `CDP_FAST` | `1` | 0 = run without the C++ kernels |
| `CDP_RUN_NOTE` | – | free text stored with the logs (distance, antennas, room) |

Local ports: TCP 5100 (reliable messages), UDP 5200 / 5201 (datagrams in / out), 5300 (control).

## How it works

```
 app / chat ──TCP 5100 / UDP 5200──► bridge ──► MAC (CSMA/CA + SR-ARQ) ──► framer ──► DBPSK mod ──► Pluto TX
                                                         ▲
 Pluto RX ─► DC blocker ─► MAC blanking ─► squelch ─► AGC ─► FLL ─► RRC + symbol sync ─► correlator ─►
           ─► NLMS eq + Costas ─► deframer (FEC, CRC) ─► MAC ─► bridge ─► app
```

**Receive chain**
| Step | Block | Settings |
|---|---|---|
| 1 | DC blocker | 128 samples |
| 2 | MAC blanking | zeros while sending and for ~30 ms after |
| 3 | Power squelch | 6 dB above the noise floor (1 ms slices, 1 s window, 10th percentile) |
| 4 | AGC | rate 5·10⁻³, max gain 1000 |
| 5 | FLL band-edge | loop bandwidth 0.01, limit ±0.942 rad/sample (±150 kHz) |
| 6 | RRC + symbol sync | loop bandwidth 0.020, max deviation 0.05, 2 samples/symbol out |
| 7 | Train-word correlator | threshold 0.7 |
| 8 | NLMS equalizer + Costas | 7 taps; Costas loop bandwidth 0.06 |
| 9 | Deframer | sync word (≤ 1 bit error), FEC decode, CRC check |

**Carrier sense:** 256-point FFT over 400 kHz with 10 kHz around DC excluded, one decision per 1 ms. Busy means
6 dB above a 2 s noise floor (10th percentile), with 2 dB hysteresis.

**Channel access:**
1. p-persistence draw each slot (p = 0.2)
2. DIFS of idle channel
3. random backoff 0…CW slots
4. burst of up to 4 frames
5. Block ACK after SIFS

**ARQ:**
- Frames missing in the Block ACK bitmap are resent with the same SN.
- After 8 transmissions a frame is dropped, and the window start (WS) moves past it.
- The bridge then sends that segment again as a new frame with a new SN.
- The receiver puts each segment in place by message ID and segment index.

## Frame formats

```
on air:  preamble 0xFF | train F8 DD 42 58 | sync 1A CF FC 1D | PHY header 7 B | MAC frame ≤ 2048 B | CRC-32 | postamble
                                                                └──────────── Hamming(31,26) + interleaver ───────────┘
```

| Header | Size | Fields |
|---|---|---|
| PHY | 7 B | LEN (2), DEST (1, 255 = broadcast), SRC (1), MSG_ID (1), REP (1), N_REPS (1) |
| MAC DATA | 13 B | FC (1), SN (2), DURATION (2, 0.1 ms units), WS (2), BSN (2), IDX (1), CNT (1), REM (2) |
| Window Block ACK | 10 B | FC (1), BSN (2), DURATION (2, = 0), SSN (2), NB (1), BITMAP (NB = 2) |
| Per-burst Block ACK | 9 B | FC (1), BSN (2), DURATION (2), RWS (2), CNT (1), BITMAP (1) |
| Bridge segment `S` | 17 B | 'S', message ID (4), index (2), count (2), send time µs (8) |
| Bridge datagram `U` | 11 B | 'U', sequence (2), send time µs (8) |

The frame control byte is `1011 N R T T`:
- N = no ACK
- R = retransmission
- TT = frame type: 00 DATA, 10 per-burst Block ACK, 11 window Block ACK

All multi-byte fields are big-endian.

## Logs and analysis

Each session writes `debug/<date>_<time>_node<N>_<version>/`:

| Source | Files |
|---|---|
| Daemon | `daemon.log`, `session.json`, `chat.csv`, `settings.txt` |
| Flowgraph | `phy_tx.csv`, `phy_rx.csv`, `phy_train.csv`, `phy_1s.csv`, `csma_txop.csv`, `csma_1s.csv`, `arq_tx.csv`, `arq_rx.csv`, `msgs.csv`, `udp.csv`, `events.log`, `flowgraph.json`, `flowgraph.log` |

Analyse the export zips from all PCs together:
```bash
python3 cdp_analyze.py ~/runs/          # folder with every PC's exports/*.zip
# → analysis_<date>_<time>/report.html, summary.txt, runs.csv, frames.csv, items.csv
```

Live dashboard for an old session: `python3 cdp_dashboard.py debug/<session>`.
`LOGS.md` describes every column.

## Measured performance

Two-node field runs, 6 Dec 2026, v7.0.1-B, 2.49 GHz, slot 20 ms:

| Direction, traffic | File goodput (kbit/s) | Data frames decoded (%) | Block ACKs back (%) | Resends (%) | Burst → Block ACK RTT (ms) |
|---|---|---|---|---|---|
| 1 → 131, documents + 2 MB image | 51.6 | 81.7 | 91.6 | 17.6 | 33.1 |
| 1 → 2, 65 kB document | 21.0 | 100 | 100 | 0 | 33.1 |
| 2 → 1, 491 kB zip + 65 kB | 38.7 | 96.0 | 96.0 | 4.0 | 33.1 |

Other measured values:

| Quantity | Value |
|---|---|
| Frame latency (end of frame → decoded) | 9–14 ms |
| TX + RX processing per PC (own burst heard back, median) | 7.2–15.1 ms |
| Chat text latency | 0.29–0.66 s |
| Noise floor at the receivers | −51 dB |

## Builds

| | A | B (this build) |
|---|---|---|
| MAC | v6.9.1 | v6.9.3 |
| Block ACK | per-burst 4-bit bitmap | window 16-bit bitmap |
| Preamble | 128 B every frame | 256 B first frame, 64 B inside a burst |
| Duplicate after 4 retries | – | yes |
| SIFS | 1 ms | 12 ms |

v7.0.1-B adds to 7.0.0-B:
- `CDP_MAC_UNK_LAST`, an option to send frames of unknown fate after new frames (default off)
- an FLL limit of ±150 kHz

The flowgraph file is still named `v7.0.0_cdp_link.grc`; `VERSION` says `7.0.1-B`.

## Repository layout

| Path | What it is |
|---|---|
| `cdp_daemon.py` | **start here:** login, GRC/flowgraph, chat, logs, export |
| `v7.0.0_cdp_link.grc` | GNU Radio flowgraph |
| `cdp_link.py` | flowgraph generated by GRC (used by `--direct`) |
| `cdp_link_epy_csma.py` | MAC: CSMA/CA, SR-ARQ, Block ACK, carrier sense, TX mute |
| `cdp_link_epy_block_0_0_1.py` | framer (PHY header, FEC, CRC, preamble) |
| `cdp_link_epy_block_0_0_0.py` | deframer (sync search, FEC decode, CRC) |
| `cdp_link_epy_block_corr.py` | train-word correlator |
| `cdp_link_epy_noise.py` | noise-floor tracker for the squelch |
| `cdp_link_epy_bridge.py` | socket bridge: segmentation, reassembly, datagrams |
| `cdp_link_epy_logger.py` | session logger |
| `cdp_settings.py`, `settings.txt` | settings and their defaults |
| `cdp_dashboard.py`, `cdp_metrics.py` | performance dashboard |
| `cdp_analyze.py` | multi-PC log analysis |
| `cdp_logsum.py` | short summary of one session |
| `cdp_crypto.py` | key exchange and message encryption |
| `cdp_voice.py` | live voice and voice messages |
| `cdp_sock.py` | command-line client and library |
| `cdp_fast.cpp`, `cdp_fast.py` | C++ kernels and loader |
| `cdp_game.py`, `game/` | Radio Arena game over the link |
| `tools/` | tests, simulations, benchmarks |
| `LOGS.md`, `game/GAME.md`, `V6.9_GAME_COMMANDS.md` | further documentation |

## Tests and simulation

GNU Radio and PyQt5 stubs are in `tools/grstub` and `tools/qtstub`.

```bash
python3 tools/test_core.py            # game core over a lossy link
python3 tools/test_arq_v692.py        # ARQ over a channel model (both MAC variants)
python3 tools/test_fast_blocks.py     # C++ kernels vs NumPy, identical output
python3 tools/bench_blocks.py         # CPU use per block
python3 tools/test_v7.py              # logger, export, analyzer
```

## Notes
- **Regulations:** 2.4 GHz is an ISM band shared with Wi-Fi and Bluetooth. Check the rules where you operate,
  and keep TX power low.
- **Encryption:** Diffie-Hellman (2048-bit, RFC 3526) with a SHA-256 keystream and an HMAC tag. It is meant for
  learning and has not been audited.
- **Same build and settings on every PC:** do not mix A and B builds; their Block ACK formats differ.
