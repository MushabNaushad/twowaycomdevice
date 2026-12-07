# CDP link 7.0.1-B = 7.0.0-B + these changes (nothing else)

1. **Unknown-fate frames last** (MAC, `cdp_link_epy_csma.py`; off by default: `CDP_MAC_UNK_LAST = 0`)
   - "unknown": a frame whose burst got no Block ACK (it may have arrived); "known missing": a Block ACK said so.
   - With `CDP_MAC_UNK_LAST = 1` a burst is filled: known-missing frames, then new frames, then unknown frames.
     A later window Block ACK acknowledges the unknown frames that did arrive, so only the missing ones are resent.
     They cannot starve: when the window (N = 16) is full no new frames enter.
   - Retry counting, both Block ACK formats, duplicates, timeouts and the receiver are unchanged.
   - Set it to 1 on both PCs in settings.txt (or the Settings dialog). The flowgraph prints
     `[MAC] v7.0.1: frames whose Block ACK was lost go after new frames` when it is on; the logs record `unk_last`
     in the MAC's config event.
2. **FLL limited to ±0.942 rad/sample** (±150 kHz at 1 MS/s): a Python Snippet block in the flowgraph
   (`snippet_fll_clamp`, Main – After Init) calls `set_max_freq(0.942)` / `set_min_freq(-0.942)` on the FLL
   Band-Edge block. GNU Radio's own limit is ±π (±500 kHz), where the FLL can get stuck out of reach of the
   signal (from about ±400 kHz). ±150 kHz covers two Plutos' crystal error at 2.45 GHz (up to ~±120 kHz) and
   stays clear of that trap. The value is in rad/sample: if you change CDP_SAMP_RATE, it is no longer ±150 kHz.
3. **CDP_FREQ = 2450e6** in settings.txt (was 1250e6).

Files changed: VERSION, settings.txt (header + the new line), cdp_settings.py (the new setting),
cdp_link_epy_csma.py, v7.0.0_cdp_link.grc (the MAC code, its new `unk_last` parameter, the snippet block, the
title), cdp_link.py (the same, as GRC generates it), tools/test_arq_v692.py (two variants with the setting on).
The flowgraph file keeps its name (v7.0.0_cdp_link.grc).
