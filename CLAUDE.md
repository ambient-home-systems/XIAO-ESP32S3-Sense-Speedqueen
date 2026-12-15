# CLAUDE.md

Context for working on this repository.

## What this is

A Home Assistant add-on repository. A XIAO ESP32S3 Sense photographs a Speed
Queen 7-series control panel; an add-on decodes the frame into ~20 entities
published over MQTT discovery. Two machines are supported: the DR7 dryer and
the TR7 washer.

Three components, deliberately separate:

- `esphome/panel-cam-base.yaml` — the camera block. One thin file per node
  (`dryer-cam.yaml`, `washer-cam.yaml`) pulls it from this repository as a
  remote package, so a user copies one file rather than two. Its only job is
  producing a consistent JPEG at a fixed URL. Those node files must keep
  `refresh: always`: ESPHome otherwise caches the fetched file for a day, so a
  change made here can silently fail to reach a build, which looks exactly
  like the change not working.
- `speedqueen_panel/sq-calibrate.html` — a single-file browser tool that
  produces `calibration.json`, and since 0.8.4 edits one: an opened file's
  items are listed and changed one at a time, and whatever is not touched
  (including fields the tool does not own) is written back exactly as loaded. The add-on serves it over Home Assistant
  ingress, and it still runs from `file://` with no add-on at all. It lives in
  the add-on directory only because Docker cannot COPY from outside the build
  context; it is not part of the decode path.
- `speedqueen_panel/` — the add-on. Reads the snapshots, samples ROIs,
  publishes. One instance drives every machine.

## Hard constraints

- **The decoder stays free of machine learning; an optional AI reader sits
  beside it (0.8.0, the owner's decision on 2026-10-18).** The decoder itself
  is unchanged in kind: indicators are a median over a small disc against a
  per-ROI threshold, digits are seven rectangle medians looked up in `GLYPHS`,
  and the rules for a borderline digit (`resolve_digit`, `snap_to_expected`,
  the 0.8.0 nudge) are fixed rules over the same medians that only ever land
  on a real digit. Do not put a model inside it. The AI reader is a second,
  separate reading of the same frame through a vision model the user
  configures (`AIReader`); `Machine.fuse()` settles disagreements with the
  countdown and an optional second model. It is off unless configured, it
  must never stop the decoder publishing (a failed or slow call is no
  answer), and its cost is capped per day. Why: after a week of camera moves
  the household needed the countdown to be right on every load, and the
  benchmark on this laundry room's frames (Claude Sonnet 57/57, Haiku 54/57)
  made a model a better tie-breaker than more hand-tuned thresholds.
- **Calibration data never enters the repo.** `calibration.json` is
  gitignored, as are image files. It's specific to one physical mount.
- **The calibration tool stays a single file with no dependencies.** It runs
  off a USB stick on a laundry-room laptop if it has to. The add-on serving it
  is an addition, not a replacement: everything the tool does from `file://`
  must keep working there, and the Home Assistant panel is feature-detected on
  `api/machines` answering. Never make a hosted-only path the only way to do
  something.
- **Bump `version` in `speedqueen_panel/config.yaml` on every pushed change.**
  It's the only thing Supervisor compares when deciding whether an update
  exists.
- **No GitHub Actions.** Actions minutes are constrained on this account. If CI
  becomes worth it, raise it as a decision rather than adding a workflow.

## Decisions already settled

Don't re-litigate these without new evidence:

- **The sampling channel is per machine — red for the DR7, blue for the TR7.**
  Both were measured, and they genuinely disagree:
  - *DR7:* the display has a lit blue backlight field behind the digits, nearly
    as saturated as the segments themselves, so blue thresholding lights up the
    whole display block. Lit segments clip toward white, so red separates them.
  - *TR7:* lit indicators are saturated blue (R≈60 G≈57 B≈243) while the unlit
    dots are neutral grey (≈133 in every channel). In red — and in luma — a lit
    LED therefore reads *darker* than an unlit one and every indicator decodes
    backwards. Blue splits them by ≈70 levels; its display segments clear the
    backlight field by ≈80 levels in blue against ≈12 in red.

  The channel lives in `calibration.json`, so this is a per-file setting the
  tool picks by machine. `PROFILES[...]["channel"]` is what the decoder expects
  and it warns on a mismatch rather than failing — a panel in different light
  might genuinely differ.
- **Collapsed groups are per machine; Status, Options and Alerts never
  collapse.** Verified from photos: on the DR7, Sensing and Heating are
  simultaneously lit mid-cycle. DR7 collapses Cycle, Temp and Dryness; TR7
  collapses Cycle, Water Temp, Load Size and Soil Level.
- **The TR7 has no Complete light**, so its `state` never reports `done` — the
  end of a cycle is only visible as `running` → `ready`. Don't invent a `done`
  rule for it without knowing what the panel actually does at the end.
- **Indicator names may differ from the printed legend to avoid collisions.**
  Names share one flat payload namespace, so the TR7's "Spin" wash cycle is
  `spin_cycle` (Status "Spin" owns `spin`) and its two "Medium" rows are
  prefixed `load_` and `soil_`. Labels are what reach Home Assistant, and those
  always match the panel.
- **Anchors are the printed ▲▼ triangles beside the display**, not the panel
  bezel. They're visible in every machine state and sit millimetres from the
  digits, so lens distortion barely affects them. Two points drive a similarity
  transform (translation, rotation, uniform scale).
- **A moved camera is placed by a reference picture, not recalibrated
  (0.8.0).** Each machine keeps `<id>.reference.jpg/.json` beside its
  calibration: a frame and the offset it was read at. `register_frames`
  matches edge maps by normalised cross-correlation (FFT on frames halved,
  then every pixel around the peak) and the new offset is the reference's
  plus the match. It runs every `REG_EVERY` seconds whatever the panel shows,
  and every `REG_LOST_EVERY` while reads look lost. A match counts only above
  `REG_MIN_SCORE` and when it beats any match `REG_MIN_GAP` px away by
  `REG_MIN_LEAD` - a repeating pattern shows up as a lead near 1. Edges, not
  lit regions, because printed outlines are there in every machine state and
  are not periodic the way the LED grid is: the 0.6 `realign()` (ranked by
  indicators lit together) put a real TR7 one LED column off, +121 px for a
  +72 px move, on 2026-10-18. `realign()` remains only for a machine with no
  reference yet. The reference refreshes itself from a confirmed clean read
  at most daily; `POST api/reference/<id>` sets it on demand (after hand
  placement, or once retroreflective markers are stuck beside the panel).
  Translation only, in memory: a reload starts from (0, 0) and registers on
  its first read.
- **The lit lights have the last word on small placement errors (0.10.0).**
  A lit indicator is a sharp point the calibration names, so each read looks
  for every lit one within `lock_reach` (LOCK_REACH, capped below half the
  closest gap between lights) and reads where `LOCK_MIN_MARKS` lights from two
  groups agree; two agreeing reads move the placement. Lights count only when
  they clear their own threshold by LOCK_MARGIN - a TR7's unlit dots are grey,
  not dark, and the printed labels sit within reach. Why: on 2026-11-13 the
  TR7 read its lights 6-8 px off for a week. An auto-rebase on 06 Nov baked in
  a reference match a few px wrong, and the reference then refreshed from
  clean DIGIT reads (the digits' nudge hides a few px) and kept matching at
  0,0 - the error became invisible. Hence also: a reference is never saved
  while the lights disagree with the placement, and a match within
  LOCK_TRUST px of a placement the lights confirmed in the last LOCK_FRESH
  seconds is not adopted. Big moves stay the reference match's job: lights
  further than the reach can land on the next row's light. The lock needs
  each light's own spot right to about a px - hand placement was 3-6 px off on
  the real TR7 - so `fit_lights` (in `api/fit`) separates each saved frame's
  shift from each light's own error by alternating medians and proposes moving
  the light. The zero is the median saved FRAME (where it was read), the same
  zero fit_digits uses - 0.10.0 used the median light and left lights and
  digits ~3 px apart, so the next lock moved the panel off the digits.
- **Only lights a fit has placed decide where the panel is (0.10.3).** A
  light `fit_lights` has measured on FIT_LIGHT_FRAMES saved frames carries
  `"placed": true` in the calibration (decoder-owned; the tool keeps it and
  drops it from a light moved by hand). While a placed light is lit,
  `light_lock` takes the shift from the placed lights alone; the others only
  count as marks (within LOCK_UNPLACED px) and are read where the lock found
  their glow (`astray`). `fit_lights` then uses the placed lights as the zero
  and `fit_digits` reads each saved frame where its placed lights put it
  (`labeled_planes(place=True)`). Why: on 2026-12-15 a DR7 ran Time Dry on
  High for the first time. Those two lights had never been on a saved frame,
  sat 2 / 3-4 px off their glow, and with Heating were the three lit lights:
  the median was theirs, the lock called a placement 3-4 px off "confirmed"
  (which also blocks the reference match), and 22 of 146 saved frames read
  right. `api/fit` on those frames then proposed moving Heating, Cooling and
  every segment box onto the two wrong lights. With no placed light in the
  file, or none lit, everything works as in 0.10.2 - do not make an unmarked
  calibration lock less than it did. Any cycle, temperature or option light
  not yet on three saved frames is in the same position until a fit places it.
- **A fit leaves a pixel of play; a read between model answers keeps the
  model's digit (0.10.2).** Both from one TR7 load on 2026-11-30. A fit made
  mid-load read every saved frame and left the tens digit's top bar box on
  the edge of its bar; the next load sat a pixel off (the panels creep about
  that much while running, under the lock's LOCK_MIN_MOVE) and "3x" read "?x"
  for four minutes. So `fit_digits` judges a place by the worst of itself and
  the places FIT_PLAY px around it - frames from one moment say nothing about
  the next pixel. And `fuse()` holds the model's display over a "?" between
  model reads (`fill_unread`: the digits the decoder read are kept, and the
  result must be the held display, its next minute, or at most AI_HOLD_DROP
  under it). This is not smoothing: the unread digit is a model's reading of
  this countdown, at most one AI_UNSURE_GAP old, and it ends the moment the
  read digits stop fitting or the model has no answer. With no AI reader a
  "?" still goes out at once - holding stays Home Assistant's job.
- **The model reads digits; the decoder reads lights (0.10.2).** On the same
  load the model named a wrong light on 6 reads of 8, and because the display
  had a "?" its lights replaced the decoder's on 5 of them (Rinse shown during
  the wash, Heavy Duty for Perm Press, Light soil for Medium).
  The model's lights are for a panel the decoder has lost: lost anchors, or a
  frame the light lock could not place. Where the lock placed the frame and
  the readers agree on every digit the decoder read, they are looking at the
  same panel in the same place, and the decoder's lights stand.
- **An unknown pattern may be read through one borderline segment; nothing
  more.** Real misreads (18 DR7 and 5 TR7 frames, 2026-10-12) were one box a
  few px off its bar reading within a few levels of its cut. `RESOLVE_BAND`
  is 10% of the display's spread: on those frames, read with every older
  calibration and every possible previous display, it fixed as many as 15%
  with half the wrong guesses, and every wrong guess came from a countdown
  value that was stale. Hence the snap to the countdown's minute requires a
  tick seen within `SNAP_WITHIN`: a display that is not counting is never
  pulled back to an old value. Never resolve to a letter — a code is only
  ever believed as read.
- **A calibration reload keeps the countdown.** Machine.memory hands the last
  clean read and tick to the new Reader; without it a reload mid-cycle let a
  valid misread (26 as 28) stand. Only a read the countdown agrees with
  becomes a self-labeled sample, and a misread is labeled from its neighbours
  only when they are one minute apart - a wrong label is worse than none,
  because the check and the fit then learn it.
- **Slant leans each box about its own centre.** So a calibration that was
  hand-fitted upright keeps its box positions when a slant is added, and
  the fit can try slants without moving anything. The tool doesn't edit it
  yet.
- **A segment's own cut is learned only where the shared one fails.** One
  `digit_ratio` can't fit every segment (a "0"'s middle bar glows at 0.77 of
  the brightest under room light). `fit_digits` learns a per-segment `ratio`
  only for segments whose narrowest margin is weak, from 5th/95th percentiles,
  and keeps it only if no frame reads worse. It learns only the contexts it
  has seen: fitted on the early frames of 2026-10-12 it did not fix the late
  leading "0"s - so keep labeling and refitting as new numbers appear.
- **A countdown doesn't leap up.** `_leap` holds a read > JUMP_UP minutes
  above a countdown that ticked within JUMP_HOLD as a misread. Without it, a
  stable misread (two agreeing frames) became the prior and the snap then
  pulled correct reads toward it (06 -> 86). Holding hands the minutes to Home
  Assistant's own countdown hold.
- **A surprise is read again, not smoothed.** `_confirm` takes more frames
  and believes agreement; it never invents a value or holds an old one past
  the frames it took.
- **Saved frames stay on the user's system, beside the calibration.** Like
  calibration data they are specific to one mount and never enter the repo.
  They're advice: a check or fit reads them, the decode path never does.
- **A segment fit only moves segments seen both lit and dark.** One only ever
  seen lit drifts to the brightest spot nearby; one only ever seen dark
  drifts off its bar. `fit_digits` proposes, and saving stays a deliberate act
  through the tool or the save endpoint.
- **Node files carry the Wi-Fi credentials; the shared base carries only the
  fallback hotspot.** Credentials must stay out of `panel-cam-base.yaml`: a
  node that got its credentials from the compiled config has nothing saved in
  flash, so removing them from under an already-flashed node would strand it
  on the next OTA. `captive_portal` plus the `ap:` fallback means a node that
  cannot join the network asks for a new one instead of needing a USB cable,
  and a node with no `wifi:` block at all can be provisioned that way from new.
- **Heat is managed with Wi-Fi power save and on-demand capture, not with
  resolution.** A board with a heatsink fitted still idled at 62°C, and it has
  to live beside a running dryer; die temperature tracks ambient roughly one
  for one. So `wifi_power_save` is ESPHome's own `light` default rather than
  the `none` the original config forced — this node answers one request every
  10 to 60 seconds and has no use for a permanently awake radio — and
  `idle_framerate` is `0 fps`, which captures only on request. The latter is
  only safe *because* exposure and gain are fixed: there is no auto-adjustment
  that needs frames to settle, so a cold frame equals a warm one. Dropping the
  resolution would save more, and is deliberately not done: it trades directly
  against decode accuracy, and nothing is calibrated against real hardware yet.
- **The camera's tuning sliders persist, and that takes two halves.**
  `restore_value` saves what you set, but `TemplateNumber::setup()` only
  restores the value and publishes it — it never calls `control()`, so
  `set_action` does not fire. Saving alone would leave the slider reading one
  value while the sensor ran another, which is worse than not persisting at
  all. An `on_boot` handler at priority -100 re-applies the restored numbers
  once the entities and the camera are both up, then calls
  `update_camera_parameters()` once and logs what it applied. Never add a
  persisted control without the matching re-apply.
- **A node file's camera substitutions are factory defaults, not live truth.**
  They are used on a first boot, or when nothing has been saved. Once a slider
  moves, the saved value wins. This reverses an earlier decision that kept the
  YAML authoritative: in practice that meant losing a tuning session to a
  power blink, and the boot log line makes the live values visible rather than
  hidden.
- **Exposure, gain and white balance are locked in the ESPHome config.** Auto
  exposure hunting between the black panel and bright LEDs blooms segments
  together and makes thresholds drift frame to frame. A longer `aec_value` also
  integrates across display multiplex cycles, preventing half-lit captures.
- **One retained JSON state topic**, with every entity using a
  `value_template` against it. Entities can't disagree with each other and
  there's one publish per poll.
- **`decode_problem` exists because silent failure is the real risk.** A bumped
  camera would otherwise freeze every entity at its last value indefinitely.
- **An unrecognised glyph sets `decode_problem`; a valid fault code does not.**
  A fault code is a correct read of a real condition.
- **A machine's MQTT identity is its `id`, which defaults to its type.** So a
  lone DR7 still publishes to `dr7/panel/…` with `speedqueen_dr7_…` unique IDs,
  exactly as 0.1.x did. This is what let the add-on be renamed without
  orphaning anyone's entities, and it's why `id` must never be changed once a
  machine is running. The add-on name and slug are free to change; these
  strings are not.
- **Machine differences are data, not code paths.** `PROFILES` in `decoder.py`
  holds each machine's groups, labels, state rules and icons; the sampling,
  transform and glyph machinery is shared because every 7-series control uses
  the same display and the same printed triangles. A new machine should be a
  new profile plus a new list in the calibration tool, nothing more.
- **The calibration tool owns the indicator legend.** It defines the click
  order and ships each indicator's label in `calibration.json`; the add-on
  prefers those labels over its own. Correcting a misread legend shouldn't
  need a Python change.
- **The add-on proxies camera snapshots because the browser cannot fetch
  them.** ESPHome's camera serves its snapshot with no
  `Access-Control-Allow-Origin` header — the header exists only on its MJPEG
  stream response — so a page cannot read those pixels: `fetch` is refused and
  an `<img>` taints the canvas, which is what `getImageData` needs. Fetching
  server-side and returning the bytes on the add-on's own origin is the only
  way "Grab frame" can work, and it also sidesteps a Home Assistant on https
  being unable to reach a camera on http. Do not "simplify" this into a direct
  browser fetch.
- **The save endpoint writes only to paths from the add-on's own config.** The
  request names a machine id; the destination is that machine's
  `calibration_path`. A path from the browser is never trusted, and the upload
  is rejected unless it parses, is version 1, matches the machine's type, and
  has indicators and digits. `tests/test_server.py` covers each refusal.
- **Ingress means Supervisor handles authentication**, so the UI is not exposed
  outside Home Assistant and the add-on needs no auth of its own. Every URL the
  page uses must stay **relative** — ingress serves it under a per-session
  path, and a leading slash escapes to Home Assistant's own API.
- **One add-on instance, many machines.** Supervisor can't install an add-on
  twice, so the machine list is a config array. Per-machine failures are
  isolated: one unreachable camera or missing calibration file must never stop
  the others publishing.

## Not yet verified against hardware

- The camera pin block in `panel-cam-base.yaml` is the community mapping for
  this board, not an official ESPHome board profile.
- The ESPHome configs have been checked against ESPHome's own package and
  substitution passes, never compiled or flashed from here. The `github://`
  package in particular has only been verified as far as the shorthand
  resolving to the right raw URL — the fetch itself needs the file to exist on
  `main`.
- `aec_value: 300` is a starting guess. Needs tuning against the real panel.
- Newer Sense boards ship an OV3660 rather than the discontinued OV2640.
- The decoder has been exercised against synthetic frames, including a
  deliberately offset camera to confirm the anchor transform. Realignment has
  also been checked against two real DR7 frames from a room camera (an IR
  black-and-white crop), but the rest of the decode path's tests are synthetic.
- **The TR7's levels under the mounted camera.** The channel choice and the
  lit/unlit levels above were measured off a phone photograph in room light,
  not through the XIAO with locked exposure and a hood. The *inversion* is
  structural and will hold; the absolute numbers will move, which is what
  calibration is for.
- **What the TR7 shows at the end of a cycle.** There is no Complete light. If
  the display or the Signal LED marks the end, a `done` rule becomes possible.
- The TR7's ▲▼ sit to the right of its digits and look printed, like the DR7's,
  but that hasn't been confirmed across machine states.

## Conventions

- Python: standard library plus numpy, Pillow, paho-mqtt. Adding a runtime
  dependency means adding an apk or pip line to the Dockerfile, so weigh it.
- Keep `decoder.py` a single module. It's small and the deployment story is
  simpler that way.
- `speedqueen_panel/DOCS.md` is what Supervisor renders in the add-on's
  Documentation tab. The root `README.md` is for GitHub visitors.
- Indicator names are flat keys in one JSON payload, so they can't collide with
  each other, with an exclusive group name, or with `display`,
  `time_remaining`, `state`, `active`, `raw` or `decode_problem`. `Machine.validate`
  rejects that at startup rather than letting a key be silently overwritten.
- **Run `python3 tests/run.py` before pushing a change to `decoder.py`, the
  tool's `MACHINES` table, or the ingress UI.** Nothing runs it for you — there's no CI here
  by design. It checks the tool and `PROFILES` against each other (they drift
  silently otherwise) and decodes synthetic frames, pinning the DR7's MQTT
  identity strings and the per-machine sampling channel in particular. See
  `tests/README.md`, including what to add when a new machine appears.
- `tests/` is outside the add-on's build context, so nothing there ships in the
  image and adding a check never needs a `version` bump.

## Unrelated

The `§11` house rules from the `silver-guacamole` / SILO Monitor project do not
apply here.
