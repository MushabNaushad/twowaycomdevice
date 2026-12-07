# v6.9.3 - changes against v6.9 (use this folder on BOTH PCs)

## Run
    cd v69_game
    python3 cdp_daemon.py --node 1        # --node 32 on the other PC
The login screen now asks for the **modulation** (BPSK or QPSK, remembered for next time; `--mod qpsk` or
`export CDP_MOD=qpsk` pre-selects it). Both PCs must use the same - a node in the other mode is simply not heard.
Recommended as well: `export CDP_MAC_SIFS=0.012`.

The flowgraph prints at start:
    [MAC] v6.9.2: first frame of a transmission with a 256 B preamble, a duplicate after 4 retries, Block ACK with the window bitmap
    [MAC] v6.9.3: frames 2..4 of a burst with a 64 B preamble and no postamble | 32 samples per byte, preamble 128 B
(QPSK: 512 / 128 / 16 samples per byte / 256 B.)

## What changed
| | |
|---|---|
| ARQ (v6.9.2) | longer preamble on the first frame of each transmission (`CDP_MAC_PRE1`), a duplicate copy after 4 retries (`CDP_MAC_DUP_AFTER`), window Block ACK (`CDP_MAC_WBA`) |
| bursts (v6.9.3) | frames 2..M: short preamble (`CDP_MAC_PRE_IN`, 64 B; 32 also fine) and no postamble; the last frame pads the whole burst to Pluto buffers |
| p-persistence | `CDP_MAC_P` stays 0.2 (0.5 was tried: more collisions, worse) |
| BPSK / QPSK | `CDP_MOD`; differential QPSK with the flowgraph's QPSK_CONST (Gray), Costas order 4, equalizer and correlator trained on 32 QPSK symbols (train + sync word), inverse Gray map before the deframer; preambles double in bytes so they last as long |
| radio defaults | back to v6.9.1: **1250 MHz** (`CDP_FREQ`, v6.9 had 2.49 GHz) and **20 dB TX attenuation** (`CDP_TX_ATT`, v6.9 had 0 = full power); RX gain now settable (`CDP_RX_GAIN`, 64) |
| long files | sent **xz-compressed** (lzma) when ≥ 16 kB and ≥ 5 % smaller; not images, voice or already-compressed formats; the receiver restores the exact file (`CDP_XZ_MIN`, `CDP_XZ_LEVEL`) |
| dashboard | a window of the app (`cdp_dashboard.py`), no web browser; `python3 cdp_dashboard.py debug/<session>` for old logs |

Files: `cdp_link_epy_csma.py` (MAC), `cdp_link_epy_block_0_0_1.py` (framer), `v6.9_cdp_link.grc` + `cdp_link.py`
(flowgraph), `cdp_daemon.py` (login, dashboard window), `cdp_dashboard.py` (new), `cdp_metrics.py` (web server
removed), docs. `v693.patch` = the code changes as a diff.

## Tests (no radio, no GNU Radio needed)
    python3 tools/test_qpsk_path.py       # BPSK and QPSK bit path: framer -> (de)modulator maps -> correlator -> deframer
    python3 tools/test_arq_v692.py        # two MACs on a simulated channel, v6.9 vs v6.9.2 vs v6.9.3
    python3 tools/test_dashboard.py       # dashboard data;   tools/test_dashboard_qt.py  the window
    python3 tools/test_xz.py              # xz for long files: two chat cores, plain and encrypted
Not testable here: the GNU Radio C++ blocks with QPSK (Costas loop order 4, equalizer, symbol sync) - first test
on the radios: watch "train words (clean ...)" and "CRC fail" in the [RX stats] lines.
If you edit a block's .py: `python3 tools/embed_blocks.py epy_csma epy_block_0_0_1` copies it into the .grc.
