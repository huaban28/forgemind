# ForgeMind

A reliability layer for agent-driven 3D printing: slice checks, a
human confirmation gate in Home Assistant, exactly-once dispatch with
verified receipts, and bed-camera completion evidence.

Built after a real failure: a headless slice defaulted to a 35 °C bed
for PLA that needed 60 °C. The printer reported 100% complete; the
parts had warped off the bed into spaghetti. ForgeMind is the set of
gates that makes that class of failure refuse to start, and makes
"did it actually print?" answerable with evidence instead of a
progress bar.

## The pipeline

```
agent / script                Home Assistant                  printer
--------------                --------------                  -------
slice (OrcaSlicer headless)
  -> temp_gate.py  -------->  staged request (JSON, 10 min TTL)
  (config + G-code            button.forgemind_start_print
   M104/M109/M140/M190)       "Start print (bed clear)"
                              one press = bed-clear attestation
                              + preflight + version pin
                              + claim (consumed, no re-send)
                              -> transmit exactly once ------>  cloud dispatch
                              -> verify by job name
                              receipt: accepted_verified /
                                       accepted / uncertain
bed_grab.py (on-demand) ----> completion frame, eyeballed
                              (never trust 100% alone)
```

## Components

- `custom_components/forgemind/` — Home Assistant custom integration.
  One **Start print (bed clear)** button, live status sensor with
  color (green ready/accepted, amber sending/printing, red
  blocked/uncertain, grey idle). The button greys out unless a fresh
  staged job exists **and** the printer is known idle. Receipts are
  a state machine: `submitting -> sent -> accepted_verified /
  accepted / uncertain`. `uncertain` is never auto-retried; the plate
  stays consumed so a duplicate press can never double-print.
- `tools/temp_gate.py` — refuses a slice whose bed type or
  temperatures don't match the material profile, checking both the
  slicer config and the heater commands in the emitted G-code.
  Unset values are refused, not defaulted.
- `tools/bed_grab.py` — fail-closed, on-demand bed snapshot via a
  go2rtc frame API (single RTSP consumer, connects only while
  grabbing; continuous pulls wedge some cameras). A missing, stale,
  tiny, or byte-identical frame means "no evidence", never "bed
  clear".
- `examples/` — material profile, good/bad slice configs, staged
  request shape.

## Verified hardware / adapter status

The dispatch adapter is verified on an **Anycubic Kobra 3 V2 + ACE
Pro** through the Anycubic cloud (via the `anycubic_cloud` Home
Assistant integration), deliberately **without LAN Mode** — on this
printer LAN Mode disconnects the cloud account and kills cloud
dispatch. The core (staging, gates, receipts, verification) is
printer-agnostic; other printers need a transport adapter
(upload / start / observe) and, honestly, the actual hardware to
verify against. Adapters without hardware to test on rot — PRs with
a tested printer welcome.

The transmit path calls undocumented internals of the pinned
`anycubic_cloud` version (`2.9.12` by default; override with
`FORGEMIND_ANYCUBIC_VERSION` only after re-verifying). If the
installed version doesn't match the pin, Start refuses. Fail closed
is the point.

## Install (sketch)

1. Install and configure the `anycubic_cloud` integration; confirm
   your printer and ACE entities exist.
2. Copy `custom_components/forgemind/` into your HA `config/`
   directory and restart Home Assistant.
3. Your staging script writes a request JSON (see
   `examples/staged-request.json`) plus the sliced plate bundle into
   the gate's config directories, after `temp_gate.py` passes.
4. Add `button.forgemind_start_print` and
   `sensor.forgemind_status` to a dashboard. Press Start only with a
   clear bed and the right filament loaded — that press is your
   attestation.

This is a reliability layer, not unattended-printing magic. A human
still confirms the bed, watches the first layer, and owns the risk
of a heated machine. ForgeMind's job is to make sure the job that
starts is the job that was reviewed, exactly once, and that you can
prove what happened afterwards.

## Safety model

- Admin-only press; staged jobs expire in 10 minutes.
- SHA-256 of the G-code is checked against the staged request before
  dispatch; the reviewed bytes are the sent bytes.
- Exactly-once: claim-before-send, consumed plates never re-send,
  `uncertain` never auto-retries.
- Version pin on the cloud integration; mismatch refuses.
- No network listener, no credentials in this repo; camera RTSP
  credentials live in a `0600` env file on your own machine.

## Tests

```
python -m pytest tests/ -q   # 143 tests, no HA or printer needed
```

## License

MIT. Not affiliated with Anycubic, Home Assistant, or OrcaSlicer.
