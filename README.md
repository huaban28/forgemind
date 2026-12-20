# ForgeMind

![Finished batch of printed enclosures](docs/hero.svg)

**Let an AI agent run your 3D printer — without trusting it blindly.**

ForgeMind is a reliability layer for agent-driven 3D printing. An AI
agent (or a script) slices the model and stages the job; ForgeMind
checks the slice, holds it behind a one-button human confirmation
gate in Home Assistant, dispatches it exactly once, verifies the
printer actually accepted it, and captures bed-camera evidence that
the parts really formed. The human's job shrinks to two things:
make sure the bed is clear and the filament is loaded, then press
**Start**.

Built after a real failure: a headless slice defaulted to a 35 °C
bed for PLA that needed 60 °C. The printer reported 100% complete;
the parts had warped off the bed into spaghetti. ForgeMind is the
set of gates that makes that class of failure refuse to start, and
makes "did it actually print?" answerable with evidence instead of
a progress bar.

## Who this is for

- **Home Assistant users with a 3D printer** who want printing to
  show up next to the rest of the house: one dashboard card, status
  colors, a Start button that greys out while printing.
- **People directing AI agents** (Claude, ChatGPT, Codex, a Dot, a
  cron job) who want the agent to do the slicing and staging, but
  want mechanical checks between the agent's output and a heated
  machine.
- **Anyone who has been burned by "100% complete"** — a finished
  progress bar is not proof the part exists.

If you slice by hand in a GUI and press print yourself, you
probably don't need this. ForgeMind earns its keep when something
*other than you* prepares the job.

## What it does

1. **Slice validation (temperature gate).** Before anything is
   staged, `tools/temp_gate.py` compares the slicer config *and*
   the heater commands in the emitted G-code
   (`M104`/`M109` nozzle, `M140`/`M190` bed) against the material
   profile. Bed type unset, bed 35 °C where the profile requires
   60 °C, nozzle mismatch — refused, with a message that says
   exactly what didn't match. Unset values are refused, never
   silently defaulted: the original failure was a default.
2. **Staging with an expiry.** A validated job is staged as a JSON
   request (see `examples/staged-request.json`) with a 10-minute
   TTL and the SHA-256 of the exact G-code bytes. Stale jobs can't
   be started; the reviewed bytes are the sent bytes.
3. **One-button human gate.** Home Assistant shows a single
   **Start print (bed clear)** button. It is only pressable when a
   fresh staged job exists *and* the printer is known idle —
   otherwise it greys out and the status sensor explains why
   (printing, no staged job, expired, blocked). The press itself
   is the bed-clear attestation; there is no separate
   preflight/confirm dance. Status is color-coded: green
   ready/accepted, amber sending/printing, red blocked/uncertain,
   grey idle.
4. **Exactly-once dispatch with a verified receipt.** Pressing
   Start claims the plate before sending, transmits once, then
   verifies acceptance by watching the printer report the expected
   job name. The receipt is a state machine:
   `submitting -> sent -> accepted_verified / accepted /
   uncertain`. "Sent" is not "accepted": some cloud APIs reply
   success with no job id, and treating that as proof is how
   duplicate or phantom prints happen. `uncertain` is never
   auto-retried and the plate stays consumed, so a second press
   can never double-print.
5. **Stale ("zombie") job handling.** Cloud printers can wedge a
   job in `downloading` at 0% forever — heaters off, printer idle,
   cancel and power-cycle don't clear it, and a naive gate then
   refuses every future print as "busy". ForgeMind names that
   state instead of pretending it's printing (see Example 5).
6. **Bed-camera proof.** `tools/bed_grab.py` grabs one frame from
   a bed-facing camera on demand (single RTSP consumer via go2rtc,
   connects only while grabbing — continuous pulls wedge some
   cameras). A missing, stale, tiny, or byte-identical frame means
   "no evidence", never "bed clear". Completion is verified by
   looking at the bed, not by trusting 100%.

## Example workflows

### 1. "Print six of these" — batching small parts

Small parts are dominated by preheat and calibration time, not
material. ForgeMind's staging flow encourages one batch plate
instead of single test pieces:

> **You:** Print 6 sets of the antenna case.
> **Agent:** slices 6 bases + 6 lids on one plate (lids scaled
> 101% in XY — the 100% lid was loose), temp gate passes
> (bed 60/60 °C, nozzle 220/210 °C), stages the job:
> "29.5 g PLA, ~1 h 28 m, ACE slot 4. Press Start within
> 10 minutes."
> **You:** clear the bed, press **Start print (bed clear)**.
> **ForgeMind:** receipt `accepted_verified`; the button greys
> out and the card turns amber with progress, layer, and ETA.
> **At completion:** a bed frame shows all 12 parts flat on their
> brims. Done — verified, not assumed.

### 2. The temperature gate refuses a bad slice

The failure that started this project, replayed against the gate:

```
$ python tools/temp_gate.py --config examples/slice-config-bad-35c.json \
      --profile examples/material-pla.json
GATE REFUSED: curr_bed_type 'Cool Plate' != material bed_type 'High Temp Plate'
GATE REFUSED: initial bed temp 35 != required 60
GATE REFUSED: bed temp 35 != required 60

$ python tools/temp_gate.py --config examples/slice-config-good.json \
      --profile examples/material-pla.json
GATE PASS: bed 60/60C, nozzle 220/210C
```

Nothing is staged, nothing reaches the printer, no preheat is
wasted. The agent fixes the profile and re-slices.

### 3. Double-press and "did it start?"

You press Start, the cloud replies with an empty success, and you
press again because nothing seemed to happen. ForgeMind has
already claimed the plate: the second press reports
"already submitted" with the job name and send time instead of
sending again. Meanwhile the receipt poller watches the printer's
reported job name; when it matches, the status flips to
`accepted_verified` — proof, not hope. If verification can't
confirm within the window, the receipt lands on `uncertain` and
tells you to check the printer rather than retrying blindly.

### 4. Completion check that catches spaghetti

The printer says `finished`, 100%, 39/39 layers. ForgeMind grabs
a bed frame anyway. Warped bases, detached supports, and spaghetti
are visible in one glance — exactly the failure a progress bar
hid the first time. If the camera is offline, the verdict is
"unverified — check the bed", never a silent pass.

### 5. The cloud job stuck at "downloading 0%"

A real incident: a dispatched job sat in the vendor cloud at
`downloading`, 0%, for 40+ minutes. The printer itself was idle —
heaters at 0 °C target, screen on the home page — but the cloud
record said a job was in progress, cancel from the app and from
Home Assistant did nothing, and power-cycling the printer didn't
clear it. Every subsequent print was refused as "printer busy":
the gate was correct about the record and wrong about reality.

ForgeMind v1.5.0 handles this explicitly, and conservatively:

- **Detection is strict.** A job is *stale* only if **all** of
  these hold: status `downloading`/`checking`, progress exactly
  0%, at least 10 minutes old (a normal cloud download takes
  seconds), both heater targets 0, and the printer reports
  online, available, not busy, not paused. Any missing or
  unknown field means *not stale* — fail closed.
- **Stale still blocks Start**, but the card turns red and says
  **"Stale job"** with the job name and age — never "Printing".
  Nothing auto-clears; a wedged cloud record is not something
  software should silently decide to ignore.
- **An admin clears it by name.** After checking the printer
  screen and a freshly reopened vendor app show no real job, the
  admin runs the `forgemind.clear_zombie_job` action with the
  exact stale job name and `confirm: CLEAR`. The gate re-reads
  the printer from the cloud at that moment, re-checks every
  stale condition for that exact job instance, and only then
  records a marker. It sends **no** order to the cloud — no
  cancel, no delete, no start.
- **Cleared is amber, never green.** While that exact job stays
  inert, the printer reads idle and Start works, but the card
  keeps an amber warning to watch the printer. A different job,
  or the same name with a different instance id, is not covered
  by the marker and blocks as usual.
- **Resurrection alarms.** If the cleared job shows any sign of
  life — progress above 0, a heater target, busy/paused — the
  status flips to a red **"Zombie alarm"** in every state and
  Start is blocked. There is no auto-recovery from the alarm;
  a human looks at the printer.

The residual risk is stated plainly: nobody outside the vendor
knows whether their cloud might replay a wedged job later. The
mitigations are the exact-instance marker, the resurrection
alarm, and watching the first minutes of the next print — not
pretending the record doesn't exist.

## Architecture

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

The core — staging, gates, receipts, verification — is
printer-agnostic. A printer needs a transport adapter
(upload / start / observe, with capability declarations); the
adapter never decides job state, the receipt state machine does.

## Components

- `custom_components/forgemind/` — Home Assistant custom
  integration: the Start button, the color status sensor, the
  receipt state machine, and `zombie.py`, the stale-cloud-job
  detector behind Example 5.
- `tools/temp_gate.py` — slice temperature gate (config + G-code).
- `tools/bed_grab.py` — fail-closed on-demand bed snapshot via a
  go2rtc frame API. Camera credentials live in a `0600` env file
  on your own machine, never in this repo.
- `examples/` — material profile, good/bad slice configs, staged
  request shape.
- `tests/` — 269 tests, no Home Assistant or printer needed:
  `python -m pytest tests/ -q`

## Verified hardware / adapter status

The dispatch adapter is verified on an **Anycubic Kobra 3 V2 + ACE
Pro** through the Anycubic cloud (via the `anycubic_cloud` Home
Assistant integration), deliberately **without LAN Mode** — on this
printer LAN Mode disconnects the cloud account and kills cloud
dispatch. Other printers (Bambu, Klipper/Moonraker, OctoPrint,
PrusaLink) fit the adapter shape, but adapters without hardware to
test on rot, so they are not shipped unverified. PRs with a tested
printer welcome.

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
3. Your staging script slices headlessly, runs `temp_gate.py`,
   and on pass writes a request JSON (see
   `examples/staged-request.json`) plus the sliced plate bundle
   into the gate's config directories.
4. Add `button.forgemind_start_print` and
   `sensor.forgemind_status` to a dashboard. Press Start only with
   a clear bed and the right filament loaded — that press is your
   attestation.
5. Optional: point `tools/bed_grab.py` at a bed camera through
   go2rtc for completion evidence.

## Safety model

- Admin-only press; staged jobs expire in 10 minutes.
- SHA-256 of the G-code is checked against the staged request
  before dispatch; the reviewed bytes are the sent bytes.
- Exactly-once: claim-before-send, consumed plates never re-send,
  `uncertain` never auto-retries.
- A stale cloud job is never auto-cleared: an admin clears one
  exact job instance by name after checking the printer, and any
  sign of life from it raises a blocking alarm.
- Version pin on the cloud integration; mismatch refuses.
- No network listener, no credentials in this repo.
- This is a reliability layer, not unattended-printing magic. A
  human still confirms the bed, watches the first layer, and owns
  the risk of a heated machine. ForgeMind's job is to make sure
  the job that starts is the job that was reviewed, exactly once,
  and that you can prove what happened afterwards.

## FAQ / limits

**Does it slice for me?** No. Your agent or script slices (we use
headless OrcaSlicer); ForgeMind validates and gates the result.

**Can it start prints fully automatically?** By design, no — a
human press attests the bed is clear. An armed-session mode with
camera-verified bed checks is the obvious next step, but it ships
only when the verification is as trustworthy as the press.

**My printer isn't Anycubic.** The core is printer-agnostic; the
shipped adapter is Anycubic-cloud. Bring hardware and a tested
adapter PR.

**Why not LAN Mode / local control?** On the verified printer,
LAN Mode disconnects the cloud account and kills cloud dispatch.
If your printer does local control well, an adapter can use it —
the gates don't care how bytes travel.

**The cloud says a job is downloading at 0% forever. Now what?**
Check the printer screen and the vendor app. If no real job
exists and the status sensor shows a red "Stale job", run the
`forgemind.clear_zombie_job` action (Settings → Tools → Actions)
with the exact job name and `confirm: CLEAR`. See Example 5.

**What if the camera dies?** Completion is reported unverified.
ForgeMind never upgrades "no evidence" to "success".

## 中文简介

ForgeMind 是给 AI 操作 3D 打印机加的可靠性层：AI 负责切片和
排版，系统先过温度闸（床面类型、热床/喷头温度与材料要求对不
上就不许发），任务 stage 后在 Home Assistant 里一键确认（按钮
本身就是"床面已清"的确认，打印中自动灰掉），发送只发一次并
验证打印机真的接单（回执状态机，不确定绝不自动重试），打完
抓一张床面摄像头帧亲眼验成型，不信 100%。源于一次真实翻车：
切片脚本漏设床面类型，热床 35°C 打 PLA，打印机报 100%，实
际全翘边拉丝。云端任务卡在 downloading 0% 不动（加热关、打印机空闲、取消不掉）时，系统会标红 Stale job 挡住 Start，管理员核对打印机后按任务名手动清除，旧任务若复活立刻红色报警。人只做两件事：清床面、装好料，然后点 Start。

## License

MIT. Not affiliated with Anycubic, Home Assistant, or OrcaSlicer.
