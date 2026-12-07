# CDP link at 2.45 GHz – how to run

Two builds, both set to **CDP_FREQ = 2450e6**:

| zip | what it is |
|---|---|
| `cdp_link_v7.0.1-B_2450MHz.zip` | 7.0.1-B: the B MAC + "unknown-fate frames last" (off by default) + FLL limited to ±150 kHz |
| `cdp_link_v7.0.0-A_2450MHz.zip` | 7.0.0-A, unchanged except the frequency (for an A/B comparison at the same frequency) |

## 1. Every PC (once)

1. Close any running CDP app / GRC.
2. Unzip into a fresh folder (do not unzip over an old one, so every PC gets the same `settings.txt`):
   ```bash
   cd ~/Downloads
   unzip cdp_link_v7.0.1-B_2450MHz.zip      # and/or cdp_link_v7.0.0-A_2450MHz.zip
   ```
3. Antennas: the antennas on every Pluto must be made for 2.4 GHz (check the marking / datasheet).
4. Clock: Fedora `sudo chronyc makestep`; macOS `sudo sntp -sS time.apple.com` (the logs line up better).
5. Check all PCs have the same settings:
   ```bash
   cd cdp_link_v7.0.1-B
   grep -v "^#" settings.txt | grep "="
   ```
   The line `CDP_FREQ = 2450e6` must be there on every PC.

## 2. Run

Each PC with its own node number:
```bash
cd ~/Downloads/cdp_link_v7.0.1-B
python3 cdp_daemon.py --node 1          # 2, 4, 5 on the other PCs
```
Press start on the login screen, then ▶ Run in GNU Radio Companion. Wait until the sidebar shows the other nodes
(up to ~20 s). On the MacBook use the Python that has GNU Radio (e.g. `~/radioconda/bin/python3 cdp_daemon.py --node 5`).

The GRC console must show no Python error at start-up (the FLL limit is set by a small "Python Snippet" block
right after start).

## 3. Before testing: is 2.45 GHz free where you are?

2.45 GHz is shared with Wi-Fi (it sits between Wi-Fi channels 8 and 9), Bluetooth and microwave ovens.
With all nodes running and **nobody sending**, open the dashboard (📊 Performance dashboard) and look at the
channel **busy %** of each node:
- about 0–5 %: fine.
- much more: something else is on the channel. Pick another frequency in 2400–2483 MHz, e.g. `2410e6` or `2475e6`,
  set the **same** value on **every** PC in `settings.txt` (`CDP_FREQ = ...`), and restart.

Signals are weaker at 2.45 GHz than at 1.25 GHz (about 6 dB more path loss at the same distance). If nodes do not
hear each other, move them closer first; if needed lower `CDP_TX_ATT` (e.g. 20 → 10) on every PC.

## 4. The new MAC option (B only)

`CDP_MAC_UNK_LAST` in `settings.txt` (or the Settings dialog):
- `0` (shipped) = as 7.0.0-B: frames whose Block ACK was lost are resent first.
- `1` = they go after new frames; a later window Block ACK tells which ones really need resending.
  The console then prints `[MAC] v7.0.1: frames whose Block ACK was lost go after new frames`.

Set it the same on every PC. To compare: one file transfer with 0, the same transfer with 1, same direction, same
positions, one right after the other.

## 5. After a test

"⏻ Close everything" on each PC saves `exports/<date>_<time>_node<N>_v7.0.1-B.zip`. Put all PCs' zips in one folder:
```bash
python3 cdp_analyze.py ~/runs/
```
and open `analysis_<date>_<time>/report.html` (or upload the zips here).

## Notes
- The FLL limit is ±0.942 rad/sample = ±150 kHz at 1 MS/s. At 2.45 GHz two Plutos can be up to ~±120 kHz apart,
  so ±60 kHz (the 1.25 GHz suggestion) would have been too tight. If you change `CDP_SAMP_RATE`, the limit in Hz
  changes with it.
- Large files: if a sender still goes deaf in the middle of a big transfer, note the time and send the zips –
  that tells whether the FLL limit fixed it.
