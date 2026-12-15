"""0.10.0 checks: the light lock - lit indicators placing the panel to the pixel.

Synthetic TR7 frames with no anchors (as on the real machines, where the
printed triangles are too close together to be used): the panel is drawn a
few px from where the calibration has it, and the lit lights must find it.
"""

import io
import json
import math
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "speedqueen_panel"))
sys.path.insert(0, str(ROOT / "tests"))

import synth                                        # noqa: E402
import toollists                                    # noqa: E402
from harness import FakeClient, Suite               # noqa: E402
from PIL import Image, ImageDraw                    # noqa: E402

RUNNING = ["normal_eco", "temp_warm_cold", "load_auto_fill", "soil_heavy", "wash"]


def defs(tool):
    leds = tool["tr7"]["leds"]
    points = synth.led_grid(len(leds))
    return [(l["group"], l["name"], l["label"], points[i]) for i, l in enumerate(leds)]


def machine(decoder, tool, tmp):
    d = defs(tool)
    cal = synth.calibration("tr7", d)
    cal["anchors"] = []
    path = os.path.join(tmp, "tr7.json")
    with open(path, "w") as fh:
        json.dump(cal, fh)
    m = decoder.Machine({"type": "tr7", "snapshot_url": "http://cam.invalid/", "calibration_path": path})
    return m, cal, {n: xy for _, n, _, xy in d}


def frame(positions, lit, text, dx=0.0, dy=0.0, extra=None):
    jpeg = synth.render(set(lit), text, positions, warp=synth.Warp(dx=dx, dy=dy), machine="tr7")
    if not extra:
        return jpeg
    img = Image.open(io.BytesIO(jpeg)).convert("RGB")
    draw = ImageDraw.Draw(img)
    for x, y in extra:                              # a stray lit spot (glare) off any indicator
        draw.ellipse([x - 7, y - 7, x + 7, y + 7], fill=synth.PALETTE["tr7"]["led_lit"])
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def sample(decoder, reader, jpeg, lock=True):
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    return reader._sample(decoder.straighten(image, reader.warp), resolve=True, lock=lock)


def lit_names(leds):
    return sorted(n for n, i in leds.items() if i["on"])


def run(s=None):
    s = s or Suite("lock")
    import decoder
    real_fetch = decoder.fetch
    decoder.CONFIRM_GAP = decoder.FETCH_RETRY_DELAY = 0
    tool = toollists.machines()
    try:
        _run(s, decoder, tool)
    finally:
        decoder.fetch = real_fetch
    return s


def _run(s, decoder, tool):
    # --- locate_light: the centre of a light, not its first bright pixel ------
    import numpy as np
    plane = np.zeros((80, 100), dtype=np.float32)
    yy, xx = np.ogrid[0:80, 0:100]
    plane[(xx - 53.0) ** 2 + (yy - 36.0) ** 2 <= 49] = 240.0
    got = decoder.locate_light(plane, 47, 42, 7, 10)
    s.truthy("locate_light finds the light", got is not None)
    if got:
        s.check("locate_light centre x", round(got[0]), 53)
        s.check("locate_light centre y", round(got[1]), 36)
    s.check("locate_light: nothing within reach", decoder.locate_light(plane, 20, 60, 7, 6), None)
    s.check("locate_light: window off the frame", decoder.locate_light(plane, 3, 3, 7, 10), None)

    with tempfile.TemporaryDirectory() as tmp:
        m, cal, pos = machine(decoder, tool, tmp)
        c = decoder.Calibration(data=cal, quiet=True)
        reach = decoder.lock_reach(c.leds, c.radius)
        s.truthy("lock_reach stays inside half the closest gap", 2 <= reach <= decoder.LOCK_REACH)

        # --- a panel 6 px right, 5 px up of its calibration --------------------
        moved = frame(pos, RUNNING, "49", dx=6, dy=-5)
        r = decoder.Reader(c, None, decoder.PROFILES["tr7"]["exclusive"], "tr7")
        _, leds, text, _, _ = sample(decoder, r, moved, lock=False)
        s.truthy("unlocked: the shift misreads the lights", lit_names(leds) != sorted(RUNNING))

        r = decoder.Reader(c, None, (), "tr7")
        _, leds, text, _, overlay = sample(decoder, r, moved)
        s.check("locked: every light reads right", lit_names(leds), sorted(RUNNING))
        s.check("locked: the display reads right", text, "49")
        s.truthy("locked: the lights found the shift (median of the lights)",
                 r.lights and abs(r.lights["dx"] - 6) <= 1 and abs(r.lights["dy"] + 5) <= 1)
        s.check("locked: all five lit lights agree", (r.lights or {}).get("marks"), 5)
        s.check("one read does not move the placement", r.offset, (0, 0))
        s.truthy("overlay notes the lights' shift", any(o[0] == "note" and "lights" in o[1] for o in overlay))

        _, leds, text, _, _ = sample(decoder, r, moved)
        s.check("two agreeing reads move the placement", r.offset, (6, -5))
        s.truthy("...and mark the reference for a refresh", r.lights_moved)
        _, leds, text, _, _ = sample(decoder, r, moved)
        s.check("placed: lights read right", lit_names(leds), sorted(RUNNING))
        s.truthy("placed: the lights now confirm the placement", r.lights_fresh() and not r.lights_disagree())
        s.check("placed: stays put", r.offset, (6, -5))

        # --- what must NOT move it ----------------------------------------------
        r = decoder.Reader(c, None, (), "tr7")
        for _ in range(3):
            sample(decoder, r, frame(pos, [], "  ", dx=6, dy=-5))
        s.check("dark panel: no lock", (r.lights, r.offset), (None, (0, 0)))

        r = decoder.Reader(c, None, (), "tr7")
        for _ in range(3):
            sample(decoder, r, frame(pos, ["normal_eco", "wash"], "49", dx=6, dy=-5))
        s.check("two lit lights: not enough to lock", (r.lights, r.offset), (None, (0, 0)))

        options = [l["name"] for l in cal["leds"] if l["group"] == "option"][:3]
        r = decoder.Reader(c, None, (), "tr7")
        for _ in range(3):
            sample(decoder, r, frame(pos, options, "49", dx=6, dy=-5))
        s.check("lights from one group only: no lock", (r.lights, r.offset), (None, (0, 0)))

        r = decoder.Reader(c, None, (), "tr7")
        for _ in range(3):
            sample(decoder, r, frame(pos, RUNNING, "49"))
        s.check("panel where calibrated: placement unchanged", r.offset, (0, 0))
        s.truthy("...and the lights confirm it", r.lights_fresh())

        # a stray bright spot beside one light is outvoted by the others
        nx, ny = pos["normal_eco"]
        r = decoder.Reader(c, None, (), "tr7")
        for _ in range(2):
            _, leds, _, _, _ = sample(decoder, r, frame(pos, RUNNING, "49", dx=6, dy=-5,
                                                        extra=[(nx + 6 - 9, ny - 5 - 8)]))
        s.check("glare beside one light: still placed by the rest", r.offset, (6, -5))

        # a move further than the lights can reach is left to the reference match
        r = decoder.Reader(c, None, (), "tr7")
        for _ in range(3):
            sample(decoder, r, frame(pos, RUNNING, "49", dx=0, dy=28))
        s.truthy("28 px move: the lights do not lock onto the next row",
                 r.offset == (0, 0) or abs(r.offset[1] - 28) <= 1)

        # --- the reference match defers to fresh lights ---------------------------
        real = decoder.register_pose
        try:
            decoder.register_pose = lambda ref, cur, pivot, turn=(0.0, 1.0), search=True: (
                decoder.pose_shift(5, 0), 0.9, 2.0, None, None)
            img = Image.open(io.BytesIO(frame(pos, RUNNING, "49"))).convert("RGB")
            r = decoder.Reader(c, None, (), "tr7")
            r.reference = (img, decoder.IDENTITY)
            sample(decoder, r, frame(pos, RUNNING, "49"))
            s.check("lights fresh: a 5 px match is not adopted", (r.register(img), r.offset), (False, (0, 0)))
            r.lock_hist = [(5.0, 0.0)]
            s.check("lights now disagree: the match is adopted", (r.register(img), r.offset), (True, (5, 0)))
            r = decoder.Reader(c, None, (), "tr7")
            r.reference = (img, decoder.IDENTITY)
            sample(decoder, r, frame(pos, RUNNING, "49"))
            r.lights_ok_at = None
            s.check("lights stale: the same match is adopted", (r.register(img), r.offset), (True, (5, 0)))
            decoder.register_pose = lambda ref, cur, pivot, turn=(0.0, 1.0), search=True: (
                decoder.pose_shift(40, 0), 0.9, 2.0, None, None)
            r = decoder.Reader(c, None, (), "tr7")
            r.reference = (img, decoder.IDENTITY)
            sample(decoder, r, frame(pos, RUNNING, "49"))
            s.check("lights fresh: a 40 px move is still adopted", (r.register(img), r.offset), (True, (40, 0)))
        finally:
            decoder.register_pose = real

        # --- the reference picture is never saved at a placement the lights reject -----
        class Cap:
            hidden, resolved, text, jpeg = False, [], "49", b"jpeg"
            result = (None, {}, "49", True, [])

        saved = []

        class FakeMachine:
            id = "tr7"

            def reference_age(self):
                return 60.0                     # fresh: only a stale reference is replaced

            def save_reference(self, jpeg, pose, display=""):
                saved.append(display)

        r = decoder.Reader(c, None, (), "tr7")
        r.lock_hist = [(6.0, -5.0)]
        decoder.Machine.maybe_reference(FakeMachine(), r, Cap(), True)
        s.check("lights disagree: the reference is not refreshed", saved, [])
        r.lock_hist, r.lights_moved = [(0.2, 0.1)], True
        decoder.Machine.maybe_reference(FakeMachine(), r, Cap(), True)
        s.check("lights just moved the placement: refreshed at once", saved, ["49"])
        r.lights_moved = False
        decoder.Machine.maybe_reference(FakeMachine(), r, Cap(), True)
        s.check("otherwise a fresh reference is kept", saved, ["49"])

        # --- fit_lights: one light placed 4 px off is moved onto its glow -------------
        folder = os.path.join(tmp, "frames")
        os.makedirs(folder)
        # the camera wanders a little between loads; the median load sits where it was calibrated
        loads = [(RUNNING, 0, 0), (["normal_eco", "temp_warm_cold", "soil_heavy", "wash"], 3, -2),
                 (["heavy_duty", "temp_warm_cold", "load_auto_fill", "rinse"], -2, 2),
                 (RUNNING, 0, 0)]
        for i, (lit, dx, dy) in enumerate(loads):
            with open(os.path.join(folder, f"2026111{i}-120000.000-resolved.jpg"), "wb") as fh:
                fh.write(frame(pos, lit, "49", dx=dx, dy=dy))
            with open(os.path.join(folder, f"2026111{i}-120000.000-resolved.json"), "w") as fh:
                json.dump({"kind": "resolved", "read": "49"}, fh)
        off = json.loads(json.dumps(cal))
        for led in off["leds"]:
            if led["name"] == "temp_warm_cold":
                led["x"] += 4
        fitted, moves = decoder.fit_lights(off, folder)
        s.check("fit_lights moves only the misplaced light", [mv["indicator"] for mv in moves], ["temp_warm_cold"])
        if moves:
            s.check("fit_lights moves it back 4 px", [round(v) for v in moves[0]["by"]], [-4, 0])
        s.check("fit_lights leaves the input alone",
                [l["x"] for l in off["leds"] if l["name"] == "temp_warm_cold"],
                [pos["temp_warm_cold"][0] + 4])
        s.check("fit_lights: nothing to move on a right calibration", decoder.fit_lights(cal, folder)[1], [])
        # 0.10.1: every light 3 px off its glow (digits right) - the frames, not the median light, are the zero
        all_off = json.loads(json.dumps(cal))
        for led in all_off["leds"]:
            led["x"] += 3
        moves = decoder.fit_lights(all_off, folder)[1]
        s.truthy("fit_lights: all lights 3 px off are all moved back",
                 moves and all(round(mv["by"][0]) == -3 and abs(mv["by"][1]) < 1 for mv in moves))
        s.check("fit_lights: no frames, no moves", decoder.fit_lights(cal, os.path.join(tmp, "none"))[1], [])

        # --- 0.10.3: placed lights - the lights a fit has measured are what the panel is placed by --------
        # light_lock alone: three lit lights from three groups, the panel 4 px right / 3 px down of the read.
        # Two were set by hand 3 px right / 4 px below their glow, so they find it only 1, -1 away.
        plane = np.zeros((120, 200), dtype=np.float32)
        yy, xx = np.ogrid[0:120, 0:200]
        glow = {"a": (40, 40), "b": (100, 40), "c": (160, 80)}
        for gx, gy in glow.values():
            plane[(xx - gx) ** 2 + (yy - gy) ** 2 <= 36] = 240.0

        def spots(off, placed):
            return [(n, f"g{n}", glow[n][0] - off[n][0], glow[n][1] - off[n][1], 110, n in placed) for n in glow]

        camps = {"a": (3, 2), "b": (1, -1), "c": (1, -1)}
        got = decoder.light_lock(plane, spots(camps, ()), 6, 10)
        s.truthy("no placed light: the median of all three decides, as before",
                 got and abs(got["dx"] - 1) <= 0.5 and abs(got["dy"] + 1) <= 0.5 and got["placed"] == 0)
        got = decoder.light_lock(plane, spots(camps, ("a",)), 6, 10)
        s.truthy("one placed light lit: its shift is the panel's",
                 got and abs(got["dx"] - 3) <= 0.5 and abs(got["dy"] - 2) <= 0.5)
        s.check("...the other two still count as marks", got and (got["marks"], got["placed"]), (3, 1))
        s.check("...and are named as astray", got and sorted(got["astray"]), ["b", "c"])
        s.truthy("...by how far", got and all(abs(v[0] + 2) <= 0.5 and abs(v[1] + 3) <= 0.5
                                              for v in got["astray"].values()))
        got = decoder.light_lock(plane, spots(camps, ("b", "c")), 6, 10)
        s.truthy("two placed lights agree: the unplaced one has no say",
                 got and abs(got["dx"] - 1) <= 0.5 and got["placed"] == 2 and list(got["astray"]) == ["a"])
        far = {"a": (-5, -4), "b": (5, 4), "c": (0, 0)}
        s.check("placed lights in two camps: no lock", decoder.light_lock(plane, spots(far, ("a", "b")), 6, 10), None)
        lone = {"a": (-5, -5), "b": (4, 4), "c": (4, 3)}          # b, c more than LOCK_UNPLACED from a
        s.check("unplaced lights too far from the placed one do not vouch for it",
                decoder.light_lock(plane, spots(lone, ("a",)), 6, 10), None)
        s.check("five-element spots (no placed flag) still work",
                (decoder.light_lock(plane, [sp[:5] for sp in spots(camps, ())], 6, 10) or {}).get("marks"), 3)

        # the 2026-12-15 dryer load, on a TR7: a cycle and a temperature never lit before sit 2 px right / 3 px
        # above their glow in the file; Wash is where a fit put it. The camera has crept 3 px right, 4 px up.
        NEW = ("heavy_duty", "temp_hot_cold")
        load = ["heavy_duty", "temp_hot_cold", "wash"]

        def by_hand(ex, ey, placed):
            out = json.loads(json.dumps(cal))
            for led in out["leds"]:
                if led["name"] in NEW:
                    led["x"] += ex
                    led["y"] += ey
                elif placed:
                    led["placed"] = True
            return out

        crept = frame(pos, load, "49", dx=3, dy=-4)
        hand, marked = by_hand(2, -3, False), by_hand(2, -3, True)
        r = decoder.Reader(decoder.Calibration(data=hand, quiet=True), None, (), "tr7")
        for _ in range(3):
            sample(decoder, r, crept)
        s.check("before: the two hand-set lights outvote Wash - the panel stays where it is not", r.offset, (0, 0))
        s.truthy("before: ...and the lights call that placement confirmed", r.lights_fresh() and not r.lights_disagree())
        cm = decoder.Calibration(data=marked, quiet=True)
        r = decoder.Reader(cm, None, (), "tr7")
        _, leds, text, _, _ = sample(decoder, r, crept)
        s.truthy("placed: Wash alone gives the shift", r.lights and r.lights["placed"] == 1
                 and abs(r.lights["dx"] - 3) <= 1 and abs(r.lights["dy"] + 4) <= 1)
        s.check("placed: the two new lights are reported astray", sorted((r.lights or {}).get("astray", {})), sorted(NEW))
        s.check("placed: the read is right", (lit_names(leds), text), (sorted(load), "49"))
        sample(decoder, r, crept)
        s.check("placed: two reads move the placement to the panel", r.offset, (3, -4))
        r = decoder.Reader(cm, None, (), "tr7")
        for _ in range(2):
            _, leds, text, _, _ = sample(decoder, r, frame(pos, RUNNING, "49", dx=6, dy=-5))
        s.check("a load of placed lights only: placed as ever", (r.offset, text, lit_names(leds)), ((6, -5), "49", sorted(RUNNING)))
        # set further off by hand (5 px right, 4 px up) and the panel 6, -5 away: read at Wash's shift the two
        # spots would sit 6 px from their glow - each is read where the lock found it instead
        r = decoder.Reader(decoder.Calibration(data=by_hand(5, -4, True), quiet=True), None, (), "tr7")
        _, leds, text, _, _ = sample(decoder, r, frame(pos, load, "49", dx=6, dy=-5))
        s.check("a light 6 px off its glow is still read lit", lit_names(leds), sorted(load))
        _, leds, _, _, _ = sample(decoder, r, frame(pos, ["wash"], "49", dx=6, dy=-5))
        s.check("...and not once it is dark (one lit light: no lock, nothing astray)", lit_names(leds) in ([], ["wash"]), True)

        # the fits on that load's saved frames (all saved while the panel was read 3, -4 px off)
        folder3 = os.path.join(tmp, "newload")
        os.makedirs(folder3)
        for i in range(4):
            with open(os.path.join(folder3, f"2026121{i}-130000.000-resolved.jpg"), "wb") as fh:
                fh.write(crept)
            with open(os.path.join(folder3, f"2026121{i}-130000.000-resolved.json"), "w") as fh:
                json.dump({"kind": "resolved", "read": "49", "label": "49"}, fh)
        moves = decoder.fit_lights(hand, folder3)[1]
        s.check("before: fit_lights moved the one right light onto the two wrong ones",
                [mv["indicator"] for mv in moves], ["wash"])
        fitted, moves = decoder.fit_lights(marked, folder3)
        s.check("placed: fit_lights moves the two new lights", sorted(mv["indicator"] for mv in moves), sorted(NEW))
        s.truthy("placed: ...back onto their glow", moves and all(
            abs(mv["by"][0] + 2) <= 1 and abs(mv["by"][1] - 3) <= 1 for mv in moves))
        s.check("placed: ...and marks them placed",
                sorted(l["name"] for l in fitted["leds"] if l["name"] in NEW and l.get("placed")), sorted(NEW))
        s.check("placed: ...and the input is left alone", [l for l in marked["leds"] if l["name"] in NEW and l.get("placed")], [])
        seen = {}
        for lit, _, _ in loads:
            for n in lit:
                seen[n] = seen.get(n, 0) + 1
        s.check("a first fit marks every light it measured, moved or not",
                sorted(l["name"] for l in decoder.fit_lights(cal, folder)[0]["leds"] if l.get("placed")),
                sorted(n for n, k in seen.items() if k >= decoder.FIT_LIGHT_FRAMES))
        s.check("...and leaves the calibration it was given unmarked", [l for l in cal["leds"] if l.get("placed")], [])
        after = decoder.check_frames(cm, folder3)
        s.check("placed: every saved frame of the load reads right", (after["read"], after["frames"]), (4, 4))
        box = lambda mv: not mv["segment"].endswith("slant") and max(abs(v) for v in mv["by"]) >= 2  # noqa: E731
        s.check("placed: the digit fit reads the frames where Wash puts them and moves no box",
                [mv for mv in decoder.fit_digits(marked, folder3)[1] if box(mv)], [])

        # --- end to end: polls publish the right lights and the lights' placement -----
        frames = [frame(pos, RUNNING, "49", dx=6, dy=-5)]
        decoder.fetch = lambda url, timeout=10: frames[0]
        client = FakeClient()
        m.poll(client, False)
        st = client.last_json("tr7/panel/state")
        s.check("poll 1: soil level", st["soil"], "Heavy")
        s.check("poll 1: cycle", st["cycle"], "Normal Eco")
        s.check("poll 1: wash lit", st["wash"], "ON")
        s.check("poll 1: state", st["state"], "running")
        lights = (st.get("panel") or {}).get("lights") or {}
        s.check("poll 1: lights reported", (round(lights.get("dx", 0)), round(lights.get("dy", 0)),
                                             lights.get("marks")), (6, -5, 5))
        s.check("poll 1: none of them placed by a fit yet", lights.get("placed"), 0)
        m.poll(client, False)
        st = client.last_json("tr7/panel/state")
        s.check("poll 2: placement moved by the lights", (st["panel"]["dx"], st["panel"]["dy"]), (6, -5))
        s.check("poll 2: panel offset", st["panel_offset"], round(math.hypot(6, 5), 1))
        s.check("poll 2: soil still right", st["soil"], "Heavy")


if __name__ == "__main__":
    suite = run()
    suite.report()
    sys.exit(1 if suite.failures else 0)
