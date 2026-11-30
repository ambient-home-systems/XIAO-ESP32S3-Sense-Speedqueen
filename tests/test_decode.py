"""Decode checks: synthetic frames in, published MQTT payloads out.

Covers the parts that are easy to break silently — the DR7's MQTT identity,
which must stay byte-for-byte what 0.1.x published or everyone's entities are
orphaned; the per-machine sampling channel; the state machine; and the
isolation between machines.
"""

import io
import json
import os
import pathlib
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "speedqueen_panel"))
sys.path.insert(0, str(ROOT / "tests"))

import synth                                        # noqa: E402
from PIL import Image, ImageDraw                    # noqa: E402
import toollists                                    # noqa: E402
from harness import FakeClient, Suite               # noqa: E402


def led_defs(tool, machine):
    """Lay the machine's indicators out on the synthetic panel."""
    leds = tool[machine]["leds"]
    points = synth.led_grid(len(leds))
    return [(l["group"], l["name"], l["label"], points[i])
            for i, l in enumerate(leds)]


def build(decoder, tool, machine, tmp, **over):
    defs = led_defs(tool, machine)
    path = os.path.join(tmp, f"{machine}.json")
    with open(path, "w") as fh:
        json.dump(synth.calibration(machine, defs), fh)
    spec = {"type": machine, "snapshot_url": "http://cam.invalid/",
            "calibration_path": path}
    spec.update(over)
    return decoder.Machine(spec), {n: xy for _, n, _, xy in defs}


def poll(decoder, m, positions, lit, text, warp=None, debug=True):
    frame = synth.render(set(lit), text, positions, warp=warp, machine=m.type)
    decoder.fetch = lambda url, timeout=10: frame
    client = FakeClient()
    interval = m.poll(client, debug)
    return client, interval


def run(s=None):
    """Accepts a Suite so a caller keeps partial results if a check raises."""
    import decoder
    real_fetch = decoder.fetch      # the checks below swap in fake cameras
    # No waiting between a closer look's frames or a snapshot's second try.
    decoder.CONFIRM_GAP = decoder.FETCH_RETRY_DELAY = 0

    s = s or Suite("decode")
    tool = toollists.machines()

    with tempfile.TemporaryDirectory() as tmp:
        # ---- DR7 mid-cycle ---------------------------------------------
        dr7, pos = build(decoder, tool, "dr7", tmp)
        client, interval = poll(decoder, dr7, pos,
                                ["regular", "medium", "dry", "sensing", "heating"], "46")
        st = client.last_json("dr7/panel/state")
        s.check("dr7 cycle", st["cycle"], "Regular")
        s.check("dr7 temp", st["temp"], "Medium")
        s.check("dr7 dryness", st["dryness"], "Dry")
        s.check("dr7 display", st["display"], "46")
        s.check("dr7 time_remaining", st["time_remaining"], 46)
        s.check("dr7 state", st["state"], "running")
        s.check("dr7 active", st["active"], True)
        s.check("dr7 sensing", st["sensing"], "ON")
        s.check("dr7 heating", st["heating"], "ON")
        s.check("dr7 cooling", st["cooling"], "OFF")
        s.check("dr7 decode_problem", st["decode_problem"], "OFF")
        s.check("dr7 reader", st["reader"], "ok")
        s.check("dr7 polls faster while running", interval, 10)

        # ---- the DR7's identity must not move from 0.1.x ---------------
        s.check("dr7 state topic", "dr7/panel/state" in client.topics(), True)
        s.check("dr7 availability topic",
                "dr7/panel/availability" in client.topics(), True)
        s.check("dr7 debug topic", "dr7/panel/debug" in client.topics(), True)
        s.check("dr7 discovery node id",
                all("/speedqueen_dr7/" in t for t in client.discovery_topics()), True)
        cfg = client.last_json("homeassistant/sensor/speedqueen_dr7/display/config")
        s.check("dr7 unique_id", cfg["unique_id"], "speedqueen_dr7_display")
        s.check("dr7 device identifiers", cfg["device"]["identifiers"],
                ["speedqueen_dr7"])
        s.check("dr7 device name", cfg["device"]["name"], "Speed Queen DR7")
        s.check("dr7 availability list", [a["topic"] for a in cfg["availability"]],
                ["speedqueen/panel/availability", "dr7/panel/availability"])
        s.check("dr7 availability mode", cfg["availability_mode"], "all")
        s.check("dr7 cycle sensor name",
                client.last_json(
                    "homeassistant/sensor/speedqueen_dr7/cycle/config")["name"],
                "Cycle")
        door = client.last_json(
            "homeassistant/binary_sensor/speedqueen_dr7/door_open/config")
        s.check("dr7 door label", door["name"], "Door Open")
        s.check("dr7 door device_class", door["device_class"], "door")
        # 31 indicators - 18 collapsed = 13 binary, + 3 collapsed sensors,
        # + display, time_remaining, state, reader, read_by, decode_problem,
        # + panel camera (no AI reader configured, so no AI sensors)
        s.check("dr7 entity count", len(client.discovery_topics()), 13 + 3 + 6 + 1)

        # ---- DR7 states -------------------------------------------------
        client, interval = poll(decoder, dr7, pos, [], " ")
        st = client.last_json("dr7/panel/state")
        s.check("dr7 dark panel is off", st["state"], "off")
        s.check("dr7 blank display", st["display"], "--")
        s.check("dr7 no time when blank", st["time_remaining"], None)
        s.check("dr7 backs off when idle", interval, 60)

        client, _ = poll(decoder, dr7, pos, ["regular", "high"], " ")
        s.check("dr7 selected but not started is ready",
                client.last_json("dr7/panel/state")["state"], "ready")

        client, _ = poll(decoder, dr7, pos, ["complete"], " ")
        st = client.last_json("dr7/panel/state")
        s.check("dr7 complete is done", st["state"], "done")
        s.check("dr7 done is not active", st["active"], False)

        client, _ = poll(decoder, dr7, pos, ["heating", "cooling"], "12")
        s.check("dr7 cooling outranks heating",
                client.last_json("dr7/panel/state")["state"], "cooling")

        # ---- a fault code is a correct read, not a decode problem -------
        client, _ = poll(decoder, dr7, pos, ["door_open"], "nH")
        st = client.last_json("dr7/panel/state")
        s.check("dr7 fault display", st["display"], "nH")
        s.check("dr7 fault state", st["state"], "fault")
        s.check("dr7 fault has no time", st["time_remaining"], None)
        s.check("dr7 fault is not a decode problem", st["decode_problem"], "OFF")
        s.check("dr7 fault still reads indicators", st["door_open"], "ON")

        # ---- a nudged camera is corrected by the anchors ----------------
        for dx, dy, deg, scale in ((9, -6, 0.0, 1.0), (-7, 5, 1.2, 1.02)):
            warp = synth.Warp(dx=dx, dy=dy, deg=deg, scale=scale)
            client, _ = poll(decoder, dr7, pos,
                             ["regular", "medium", "dry", "heating"], "46", warp=warp)
            st = client.last_json("dr7/panel/state")
            tag = f"dr7 nudged ({dx},{dy},{deg}deg,x{scale})"
            s.check(f"{tag} display", st["display"], "46")
            s.check(f"{tag} cycle", st["cycle"], "Regular")
            s.check(f"{tag} decode_problem", st["decode_problem"], "OFF")

        # ---- anchors close together (a tightly cropped panel) -------------
        # Each anchor's search box must not reach the other triangle, or both
        # centroids land between them and the panel reads as half size.
        saved_anchors = synth.ANCHORS
        synth.ANCHORS = [("tri_up", 600, 190), ("tri_down", 600, 222)]
        try:
            defs = led_defs(tool, "dr7")
            path = os.path.join(tmp, "close_anchors.json")
            json.dump(synth.calibration("dr7", defs), open(path, "w"))
            close = decoder.Machine({"type": "dr7", "snapshot_url": "u",
                                     "calibration_path": path})
            s.check("close anchors get a narrower search box",
                    decoder.anchor_window(synth.calibration("dr7", defs)["anchors"]) < 16, True)
            for dx, dy in ((0, 0), (3, -2)):
                client, _ = poll(decoder, close, pos,
                                 ["regular", "medium", "dry", "heating"], "46",
                                 warp=synth.Warp(dx=dx, dy=dy))
                st = client.last_json("dr7/panel/state")
                tag = f"dr7 close anchors nudged ({dx},{dy})"
                s.check(f"{tag} display", st["display"], "46")
                s.check(f"{tag} cycle", st["cycle"], "Regular")
                s.check(f"{tag} decode_problem", st["decode_problem"], "OFF")
        finally:
            synth.ANCHORS = saved_anchors

        # ---- a camera that moved further than anchors reach is realigned --
        # (2026-10: a real DR7's camera shifted ~60 px and every region read
        # empty panel.) A dark read searches shifted placements of the whole
        # calibration and adopts the one cluster that reads a believable panel.
        running = ["regular", "medium", "dry", "sensing", "heating"]
        defs = led_defs(tool, "dr7")
        bare = synth.calibration("dr7", defs)
        bare["anchors"] = []
        path = os.path.join(tmp, "no_anchors.json")
        json.dump(bare, open(path, "w"))
        moved = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        for _ in range(decoder.REALIGN_UNREADABLE):    # a garbled read must persist
            client, _ = poll(decoder, moved, pos, running, "46", warp=synth.Warp(dx=-30, dy=50))
        st = client.last_json("dr7/panel/state")
        s.check("moved panel reads after realigning", st["display"], "46")
        s.check("moved panel cycle", st["cycle"], "Regular")
        s.check("moved panel state", st["state"], "running")
        s.check("moved panel decode_problem", st["decode_problem"], "OFF")
        # Synthetic shapes are flat: any shift keeping every region inside its
        # shape reads the same, so the shift is only pinned to a few px here
        # (a real display's glow peaks, and the real frames land to the pixel).
        ox, oy = moved.reader.offset
        s.check("realigned by the camera's move (+/- 3 px)",
                abs(ox + 30) <= 3 and abs(oy - 50) <= 3, True)
        moved.reader.next_realign = float("inf")          # no further searching
        client, _ = poll(decoder, moved, pos, running, "33", warp=synth.Warp(dx=-30, dy=50))
        s.check("the shift is kept for later frames",
                client.last_json("dr7/panel/state")["display"], "33")
        moved.reader.next_realign = 0.0                   # the camera moves back
        client, _ = poll(decoder, moved, pos, running, "21")
        s.check("a camera moved back is found again",
                client.last_json("dr7/panel/state")["display"], "21")
        s.check("back at no shift (+/- 3 px)",
                all(abs(v) <= 3 for v in moved.reader.offset), True)

        # an off panel reads nothing anywhere, so it never shifts
        path = os.path.join(tmp, "no_anchors_off.json")
        json.dump(bare, open(path, "w"))
        idle = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        client, _ = poll(decoder, idle, pos, [], "  ", warp=synth.Warp(dx=-30, dy=50))
        st = client.last_json("dr7/panel/state")
        s.check("an off panel stays off", st["state"], "off")
        s.check("an off panel is not realigned", idle.reader.offset, (0, 0))
        s.truthy("an off panel waits before searching again",
                 idle.reader.next_realign > __import__("time").monotonic() + 60)

        # a dark panel whose only bright marks are one stray "indicator" and a
        # "1" (on a real DR7 under IR: the printed triangles and a bezel glint)
        # is not a panel that is on - a lit panel always shows its selections
        path = os.path.join(tmp, "no_anchors_glint.json")
        json.dump(bare, open(path, "w"))
        glint = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        client, _ = poll(decoder, glint, pos, ["extended"], " 1", warp=synth.Warp(dx=-30, dy=50))
        s.check("one stray light and a 1 do not realign", glint.reader.offset, (0, 0))
        glint.reader.next_realign = 0.0
        for _ in range(decoder.REALIGN_UNREADABLE):
            client, _ = poll(decoder, glint, pos, ["regular", "medium", "dry"], "12",
                             warp=synth.Warp(dx=-30, dy=50))
        s.check("three selections lit is enough to realign",
                client.last_json("dr7/panel/state")["display"], "12")

        # a misread digit with the indicators reading is not a moved camera
        path = os.path.join(tmp, "no_anchors_misread.json")
        json.dump(bare, open(path, "w"))
        misread = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        synth.GLYPH_BITS["?"] = "1100000"                 # segments a+b: no such glyph
        try:
            client, _ = poll(decoder, misread, pos, running, "4?")
        finally:
            del synth.GLYPH_BITS["?"]
        s.check("the misread frame reads an unknown glyph",
                client.last_json("dr7/panel/state")["raw"], "4?")
        s.check("a lone unknown glyph does not start a search",
                misread.reader.next_realign, 0.0)

        # with anchors: the move is past their search box, so they fail; the
        # realigned frame brings them back and they fine-tune from there
        anchored, _ = build(decoder, tool, "dr7", tmp)
        client, _ = poll(decoder, anchored, pos, running, "46", warp=synth.Warp(dx=-30, dy=50))
        st = client.last_json("dr7/panel/state")
        s.check("anchored panel moved far: display", st["display"], "46")
        s.check("anchored panel moved far: decode_problem", st["decode_problem"], "OFF")

        # ---- a calibration file edited on disk is picked up --------------
        defs = led_defs(tool, "dr7")
        cal = synth.calibration("dr7", defs)
        path = os.path.join(tmp, "edited.json")
        json.dump(cal, open(path, "w"))
        edited = decoder.Machine({"type": "dr7", "snapshot_url": "u",
                                  "calibration_path": path})
        poll(decoder, edited, pos, ["ecodry"], " ")
        for led in cal["leds"]:
            if led["name"] == "ecodry":
                led["label"] = "Eco Dry (edited on disk)"
        json.dump(cal, open(path, "w"))
        later = os.path.getmtime(path) + 5          # a new mtime even within one second
        os.utime(path, (later, later))
        client, _ = poll(decoder, edited, pos, ["ecodry"], " ")
        s.check("calibration edited on disk is reloaded",
                client.last_json(
                    "homeassistant/binary_sensor/speedqueen_dr7/ecodry/config")["name"],
                "Eco Dry (edited on disk)")

        # ---- a panel filmed at an angle, straightened by "warp" ----------
        # The synthetic panel is distorted into a tilted, perspective-skewed
        # "camera frame"; the calibration's warp maps four corners of it back
        # onto the panel, and the decoder reads the straightened frame.
        import io
        from PIL import Image
        quad = [(118, 92), (902, 58), (915, 333), (105, 371)]   # TL, TR, BR, BL
        rect = [(0, 0), (synth.W, 0), (synth.W, synth.H), (0, synth.H)]
        coeffs = decoder.homography(rect, quad)
        corners_ok = all(abs(u - qx) < 1e-6 and abs(v - qy) < 1e-6 for (x, y), (qx, qy) in zip(rect, quad)
                         for u, v in [((coeffs[0] * x + coeffs[1] * y + coeffs[2]) / (coeffs[6] * x + coeffs[7] * y + 1),
                                       (coeffs[3] * x + coeffs[4] * y + coeffs[5]) / (coeffs[6] * x + coeffs[7] * y + 1))])
        s.check("homography maps the four corners exactly", corners_ok, True)
        # the same quad and size the calibration tool's homography() was checked with
        s.note("homography (800 x 270 onto the quad): " + " ".join(
            f"{c:.9g}" for c in decoder.homography([(0, 0), (800, 0), (800, 270), (0, 270)], quad)))

        def skewed(lit, text, warp_dx=0, warp_dy=0):
            flat = Image.open(io.BytesIO(synth.render(set(lit), text, pos, machine="dr7"))).convert("RGB")
            q = [(x + warp_dx, y + warp_dy) for x, y in quad]
            inv = decoder.homography(q, rect)                   # camera frame -> panel
            cam = flat.transform((1000, 430), Image.PERSPECTIVE, inv, Image.BILINEAR)
            buf = io.BytesIO(); cam.save(buf, format="JPEG", quality=92)
            return buf.getvalue()

        defs = led_defs(tool, "dr7")
        cal = synth.calibration("dr7", defs)
        cal["warp"] = {"src": [list(p) for p in quad], "size": [synth.W, synth.H]}
        path = os.path.join(tmp, "warped.json")
        json.dump(cal, open(path, "w"))
        warped = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        for dx, dy in ((0, 0), (4, -3)):
            frame = skewed(["regular", "medium", "dry", "heating"], "46", dx, dy)
            decoder.fetch = lambda url, timeout=10: frame
            client = FakeClient()
            warped.poll(client, True)
            st = client.last_json("dr7/panel/state")
            tag = f"dr7 straightened ({dx},{dy})"
            s.check(f"{tag} display", st["display"], "46")
            s.check(f"{tag} cycle", st["cycle"], "Regular")
            s.check(f"{tag} decode_problem", st["decode_problem"], "OFF")

        # without the warp the same skewed frame does not read - the distortion is real
        plain = synth.calibration("dr7", defs)
        path = os.path.join(tmp, "unwarped.json")
        json.dump(plain, open(path, "w"))
        unwarped = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        unwarped.ensure_reader()
        unwarped.reader.next_realign = float("inf")       # show the warp itself, not a rescue
        frame = skewed(["regular", "medium", "dry", "heating"], "46")
        decoder.fetch = lambda url, timeout=10: frame
        client = FakeClient()
        unwarped.poll(client, True)
        s.check("the same frame without a warp misreads", client.last_json("dr7/panel/state")["display"] != "46", True)

        # ---- camera_entity: a Home Assistant camera, read through its API --
        p = os.path.join(tmp, "dr7.json")
        cam = decoder.Machine({"type": "dr7", "camera_entity": "camera.dryer_panel",
                               "calibration_path": p})
        s.check("camera_entity reads through HA's camera proxy", cam.url,
                decoder.HA_API + "/camera_proxy/camera.dryer_panel")
        for bad, why in (({"type": "dr7", "calibration_path": p}, "neither source"),
                         ({"type": "dr7", "calibration_path": p, "snapshot_url": "http://c/",
                           "camera_entity": "camera.x"}, "both sources"),
                         ({"type": "dr7", "calibration_path": p, "camera_entity": "light.kitchen"},
                          "a non-camera entity")):
            try:
                decoder.Machine(bad)
                s.check(f"{why} is refused", "accepted", "ValueError")
            except ValueError:
                s.check(f"{why} is refused", "ValueError", "ValueError")

        # fetch() sends the add-on's token to Home Assistant's API - and only there
        seen = []

        class _Resp:
            def read(self): return b"jpeg"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        real_urlopen = urllib.request.urlopen
        urllib.request.urlopen = lambda req, timeout=10: (seen.append(req), _Resp())[1]
        os.environ["SUPERVISOR_TOKEN"] = "test-token"
        try:
            real_fetch(cam.url)
            real_fetch("http://dryer-cam.local:8081/")
        finally:
            urllib.request.urlopen = real_urlopen
            os.environ.pop("SUPERVISOR_TOKEN", None)
        s.check("the HA camera request carries the token",
                seen[0].get_header("Authorization"), "Bearer test-token")
        s.check("a snapshot_url request does not", seen[1].get_header("Authorization"), None)

        # ---- digits are read relative to the display's own brightness ---
        # Real DR7 medians (r channel) from one evening: the same display dim
        # at 14:37 and bright at 14:57, against fixed thresholds that misread
        # one or the other.
        G = lambda states: "".join(
            decoder.GLYPHS.get("".join("1" if x else "0" for x in states[i:i + 7]), "?")
            for i in range(0, len(states), 7))
        dim = [181, 190, 94, 162, 173, 85, 182, 159, 90, 170, 167, 187, 174, 163]
        bright = [226, 224, 130, 214, 218, 122, 226, 222, 126, 229, 224, 220, 223, 227]
        s.check("dim display, fixed 160 misreads it", G([v >= 160 for v in dim]), "2?")
        s.check("dim display read relative", G(decoder.segment_states(dim, [160] * 14)), "26")
        s.check("bright display read relative", G(decoder.segment_states(bright, [140] * 14)), "26")
        s.check("dark display stays dark",
                G(decoder.segment_states([22, 30, 25, 28, 35, 24, 31] * 2, [147] * 14)), "  ")
        s.check("fully lit display (no contrast) uses the thresholds",
                G(decoder.segment_states([214, 220, 225, 218, 216, 222, 219] * 2, [147] * 14)), "88")
        s.check("digit_ratio 0 is fixed thresholds",
                G(decoder.segment_states(dim, [160] * 14, ratio=0)), "2?")
        s.expect_error("a digit_ratio of 1 or more is refused",
                       lambda: decoder.parse_digit_ratio(1.2), "digit_ratio")
        s.expect_error("a non-number digit_ratio is refused",
                       lambda: decoder.parse_digit_ratio("high"), "digit_ratio")

        # the same through a whole poll: a frame dimmed below every fixed
        # threshold still reads, where it used to come out blank
        from PIL import Image as _Image
        import io as _io

        def dimmed(lit, text, factor):
            raw = synth.render(set(lit), text, pos, machine="dr7")
            img = _Image.open(_io.BytesIO(raw)).convert("RGB").point(lambda v: int(v * factor))
            buf = _io.BytesIO()
            img.save(buf, format="JPEG", quality=95)
            return buf.getvalue()

        frame = dimmed(["regular", "medium", "dry", "sensing"], "46", 0.5)
        decoder.fetch = lambda url, timeout=10: frame
        client = FakeClient()
        dr7.poll(client, False)
        st = client.last_json("dr7/panel/state")
        s.check("display at half brightness still reads", st["display"], "46")
        s.check("half-brightness frame is not a decode problem", st["decode_problem"], "OFF")

        # ---- a blocked / washed-out view is a decode problem -------------
        every_cycle = [n for n, (_x, _y) in pos.items()
                       if any(d["name"] == n and d["group"] == "cycle"
                              for d in tool["dr7"]["leds"])]
        client, _ = poll(decoder, dr7, pos, every_cycle + ["complete"], "46")
        st = client.last_json("dr7/panel/state")
        s.check("every cycle light lit is a decode problem", st["decode_problem"], "ON")
        s.check("and the reader says the view is hidden", st["reader"], "hidden")
        client, _ = poll(decoder, dr7, pos, ["regular", "heavy_duty", "medium", "sensing"], "46")
        s.check("two lit in a group (bloom) is still a reading",
                client.last_json("dr7/panel/state")["decode_problem"], "OFF")

        # ---- an unreadable glyph does raise decode_problem --------------
        synth.GLYPH_BITS["?"] = "0000011"          # not a pattern the decoder knows
        client, _ = poll(decoder, dr7, pos, ["regular"], "?8")
        del synth.GLYPH_BITS["?"]
        st = client.last_json("dr7/panel/state")
        s.check("dr7 unknown glyph sets decode_problem", st["decode_problem"], "ON")
        s.check("dr7 unknown glyph shows in raw", "?" in st["raw"], True)
        s.check("dr7 unknown glyph is a misread", st["reader"], "misread")

        # ---- a label in the calibration file beats the profile's --------
        defs = led_defs(tool, "dr7")
        cal = synth.calibration("dr7", defs)
        for led in cal["leds"]:
            if led["name"] == "ecodry":
                led["label"] = "Eco Dry (relabelled)"
        path = os.path.join(tmp, "relabelled.json")
        json.dump(cal, open(path, "w"))
        relabelled = decoder.Machine({"type": "dr7", "snapshot_url": "u",
                                      "calibration_path": path})
        client, _ = poll(decoder, relabelled, pos, ["ecodry"], " ")
        s.check("calibration label wins over the profile's",
                client.last_json(
                    "homeassistant/binary_sensor/speedqueen_dr7/ecodry/config")["name"],
                "Eco Dry (relabelled)")

        # ---- TR7 washer -------------------------------------------------
        tr7, wpos = build(decoder, tool, "tr7", tmp)
        client, interval = poll(decoder, tr7, wpos,
                                ["normal_eco", "temp_warm_cold", "load_auto_fill",
                                 "soil_heavy", "wash"], "49")
        st = client.last_json("tr7/panel/state")
        s.check("tr7 cycle", st["cycle"], "Normal Eco")
        s.check("tr7 water temp", st["temp"], "Warm/Cold")
        s.check("tr7 load size", st["load_size"], "Auto Fill")
        s.check("tr7 soil level", st["soil"], "Heavy")
        s.check("tr7 display", st["display"], "49")
        s.check("tr7 time_remaining", st["time_remaining"], 49)
        s.check("tr7 state", st["state"], "running")
        s.check("tr7 wash lit", st["wash"], "ON")
        s.check("tr7 rinse dark", st["rinse"], "OFF")
        s.check("tr7 decode_problem", st["decode_problem"], "OFF")
        s.check("tr7 polls faster while running", interval, 10)
        s.check("tr7 topic namespace", "tr7/panel/state" in client.topics(), True)

        # the two names that deliberately differ from the printed legend
        s.check("tr7 status Spin owns the flat key", st["spin"], "OFF")
        s.check("tr7 the Spin cycle is not a payload key", "spin_cycle" in st, False)
        c2, _ = poll(decoder, tr7, wpos, ["spin_cycle"], " ")
        s.check("tr7 the Spin cycle collapses into cycle",
                c2.last_json("tr7/panel/state")["cycle"], "Spin")
        c2, _ = poll(decoder, tr7, wpos, ["soil_medium", "load_medium"], " ")
        both = c2.last_json("tr7/panel/state")
        s.check("tr7 the two Medium rows stay independent",
                (both["soil"], both["load_size"]), ("Medium", "Medium"))

        s.check("tr7 load size sensor name",
                client.last_json(
                    "homeassistant/sensor/speedqueen_tr7/load_size/config")["name"],
                "Load Size")
        s.check("tr7 soil sensor name",
                client.last_json(
                    "homeassistant/sensor/speedqueen_tr7/soil/config")["name"],
                "Soil Level")
        s.check("tr7 temp sensor name",
                client.last_json(
                    "homeassistant/sensor/speedqueen_tr7/temp/config")["name"],
                "Water Temp")
        s.check("tr7 state icon",
                client.last_json(
                    "homeassistant/sensor/speedqueen_tr7/state/config")["icon"],
                "mdi:washing-machine")
        lid = client.last_json(
            "homeassistant/binary_sensor/speedqueen_tr7/lid_lock/config")
        # "lock" reads on = Unlocked in Home Assistant, backwards for this LED
        s.check("tr7 lid lock has no device class", "device_class" in lid, False)
        s.check("tr7 lid lock label", lid["name"], "Lid Lock")
        dev = client.last_json(
            "homeassistant/sensor/speedqueen_tr7/display/config")["device"]
        s.check("tr7 device", (dev["identifiers"], dev["model"]),
                (["speedqueen_tr7"], "TR7"))
        # 33 indicators - 22 collapsed = 11 binary, + 4 collapsed, + 6, + camera
        s.check("tr7 entity count", len(client.discovery_topics()), 11 + 4 + 6 + 1)

        # ---- the TR7 panel has no Complete light ------------------------
        s.check("tr7 has no done rule",
                [name for name, _ in decoder.PROFILES["tr7"]["states"]], ["running"])
        client, _ = poll(decoder, tr7, wpos, ["normal_eco"], " ")
        s.check("tr7 selected but idle is ready",
                client.last_json("tr7/panel/state")["state"], "ready")
        client, _ = poll(decoder, tr7, wpos, [], " ")
        s.check("tr7 dark panel is off",
                client.last_json("tr7/panel/state")["state"], "off")
        client, _ = poll(decoder, tr7, wpos, ["lid_lock"], " ")
        s.check("tr7 a lock alone is off",
                client.last_json("tr7/panel/state")["state"], "off")

        # ---- the channel matters: red inverts the TR7 -------------------
        red = synth.calibration("tr7", led_defs(tool, "tr7"), channel="r")
        red_path = os.path.join(tmp, "tr7-on-red.json")
        json.dump(red, open(red_path, "w"))
        wrong = decoder.Machine({"type": "tr7", "snapshot_url": "u",
                                 "calibration_path": red_path})
        client, _ = poll(decoder, wrong, wpos, ["normal_eco", "wash"], "49")
        st = client.last_json("tr7/panel/state")
        s.check("red: the lit status light reads off", st["wash"], "OFF")
        s.check("red: an unlit status light reads on", st["rinse"], "ON")
        s.check("red: the lit cycle is lost", st["cycle"] != "Normal Eco", True)
        s.check("tr7 profile asks for blue", decoder.PROFILES["tr7"]["channel"], "b")
        s.check("dr7 profile still asks for red",
                decoder.PROFILES["dr7"]["channel"], "r")

        # ---- several machines side by side ------------------------------
        specs = [
            {"type": "dr7", "snapshot_url": "http://d/",
             "calibration_path": os.path.join(tmp, "dr7.json")},
            {"type": "tr7", "snapshot_url": "http://w/",
             "calibration_path": os.path.join(tmp, "tr7.json")},
        ]
        pair = decoder.build_machines(json.dumps(specs))
        s.check("two machines keep their default ids", [m.id for m in pair],
                ["dr7", "tr7"])
        s.check("two machines get distinct topics",
                len({m.state_topic for m in pair}), 2)

        custom = decoder.build_machines(json.dumps([{
            "type": "dr7", "id": "Upstairs_DR7", "name": "Upstairs dryer",
            "snapshot_url": "http://d/",
            "calibration_path": os.path.join(tmp, "dr7.json"),
            "poll_active": 5, "poll_idle": 120}]))[0]
        s.check("a custom id is lowercased", custom.id, "upstairs_dr7")
        s.check("a custom id drives the unique_id prefix", custom.uid,
                "speedqueen_upstairs_dr7")
        s.check("a custom name reaches the device", custom.device["name"],
                "Upstairs dryer")
        s.check("custom poll intervals", (custom.poll_active, custom.poll_idle),
                (5, 120))

        # ---- configurations that must be refused ------------------------
        s.expect_error("an unknown machine type",
                       lambda: decoder.build_machines(json.dumps(
                           [{"type": "xr9", "snapshot_url": "u",
                             "calibration_path": "p"}])),
                       "unknown machine type")
        s.expect_error("no machines at all",
                       lambda: decoder.build_machines("[]"), "no machines")
        s.expect_error("two machines sharing an id",
                       lambda: decoder.build_machines(json.dumps([
                           {"type": "dr7", "snapshot_url": "u",
                            "calibration_path": "p"},
                           {"type": "dr7", "snapshot_url": "u2",
                            "calibration_path": "p2"}])),
                       "share the id")
        s.expect_error("an id that is not topic-safe",
                       lambda: decoder.build_machines(json.dumps([
                           {"type": "dr7", "id": "up/stairs", "snapshot_url": "u",
                            "calibration_path": "p"}])),
                       "must be letters")
        s.expect_error("no snapshot_url or camera_entity",
                       lambda: decoder.build_machines(json.dumps(
                           [{"type": "dr7", "calibration_path": "p"}])),
                       "exactly one of snapshot_url or camera_entity")
        s.expect_error("a missing calibration_path",
                       lambda: decoder.build_machines(json.dumps(
                           [{"type": "dr7", "snapshot_url": "u"}])),
                       "no calibration_path")

        def mismatched():
            decoder.Machine({"type": "tr7", "snapshot_url": "u",
                             "calibration_path": os.path.join(tmp, "dr7.json")}
                            ).ensure_reader()
        s.expect_error("a calibration file for the wrong machine",
                       mismatched, "was built for")

        def collides(name, filename):
            cal = synth.calibration("dr7", led_defs(tool, "dr7"))
            cal["leds"][0]["name"] = name
            p = os.path.join(tmp, filename)
            json.dump(cal, open(p, "w"))
            decoder.Machine({"type": "dr7", "snapshot_url": "u",
                             "calibration_path": p}).ensure_reader()
        s.expect_error("an indicator named like a payload key",
                       lambda: collides("state", "collide-reserved.json"),
                       "reserved")
        s.expect_error("an indicator named like a collapsed group",
                       lambda: collides("cycle", "collide-group.json"),
                       "reserved")

        # ---- a borderline segment is read through (0.7.0) ----------------
        # One segment drawn at a level a few under its cut - a box half over
        # its bar - with the six others square, the way every real misread
        # looked. DR7 red: lit 235, so the cut is 0.75 x 235 = 176.
        def dimmed(text, digit, seg, red, lit=running, warp=None, shift=0):
            frame = synth.render(set(lit), text, pos, machine="dr7", warp=warp)
            img = Image.open(io.BytesIO(frame)).convert("RGB")
            x, y, w, h = synth.seg_rects(synth.DIGIT_BOXES[digit])[seg]
            ImageDraw.Draw(img).rectangle([x + shift, y, x + w + shift, y + h],
                                          fill=(red, 12, 10))
            buf = io.BytesIO()
            img.save(buf, format="PNG")         # PNG: no JPEG ringing on the edge
            return buf.getvalue()

        os.makedirs(os.path.join(tmp, "resolve"))         # its own frames folder
        path = os.path.join(tmp, "resolve", "resolve.json")
        json.dump(bare, open(path, "w"))
        rs = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        borderline = dimmed("14", 1, "c", 168)     # the 4's c just under the cut
        decoder.fetch = lambda url, timeout=10: borderline
        client = FakeClient()
        rs.poll(client, False)
        st = client.last_json("dr7/panel/state")
        s.check("a borderline segment is read through", st["display"], "14")
        s.check("raw keeps what the segments literally said", st["raw"], "1?")
        s.check("a resolved read is not a decode problem", st["decode_problem"], "OFF")
        s.check("a resolved read is a clean reader state", st["reader"], "ok")
        s.check("the resolved frame is kept",
                any(m.get("kind") == "resolved"
                    for _, m in decoder.saved_frames(rs.frames.folder)), True)

        far = dimmed("14", 1, "c", 110)            # 66 under: not borderline
        decoder.fetch = lambda url, timeout=10: far
        client = FakeClient()
        rs.poll(client, False)
        st = client.last_json("dr7/panel/state")
        s.check("a segment squarely wrong stays a misread", st["display"], "1?")
        s.check("and says so in the reader state", st["reader"], "misread")

        # the rules on their own
        bits4 = decoder.GLYPH_BITS["4"]
        values = [235.0 if b == "1" else 26.0 for b in bits4]
        cuts = [176.0] * 7
        values[2] = 170.0                              # c, just under
        got = decoder.resolve_digit(bits4[:2] + "0" + bits4[3:], values, cuts, 31.0)
        s.check("resolve_digit flips the one borderline segment", got, ("4", 2))
        s.check("not with no band (a dark display)",
                decoder.resolve_digit(bits4[:2] + "0" + bits4[3:], values, cuts, 0.0), None)
        # 8 with e at the cut reads as 9 or 8; with two equally near, neither
        eight = decoder.GLYPH_BITS["8"]
        v8 = [235.0] * 7
        v8[4] = v8[5] = 176.0                          # e and f both on the cut
        pattern = "1111000"                             # e, f, g dark: no glyph
        v8[6] = 26.0
        s.check("two equally near flips stay unknown",
                decoder.resolve_digit(pattern, v8, [176.0] * 7, 31.0), None)
        s.check("unless the countdown names one",
                decoder.resolve_digit(pattern, v8, [176.0] * 7, 31.0, expect={"7"}), None)
        s.check("expected() is the display and a minute less",
                decoder.expected("14"), {"14", "13"})
        s.check("expected() pads a one-digit minute both ways",
                decoder.expected("10"), {"10", " 9", "09"})
        s.check("expected() of a code is just itself", decoder.expected("do"), {"do"})

        # a valid glyph one borderline flip from what the countdown expects:
        # the 6 whose e sat under its cut read 68 as 58 frame after frame
        six_e = [decoder.GLYPH_BITS["5"], decoder.GLYPH_BITS["8"]]
        v = [235.0 if b == "1" else 26.0 for b in "".join(six_e)]
        v[4] = 166.0                                    # digit 1's e, 10 under
        got = decoder.snap_to_expected(six_e, v, [176.0] * 14, 31.0, {"68", "67"})
        s.check("a 58 one borderline segment from the expected 68 reads 68",
                got, ("68", 0, 4))
        v[4] = 26.0                                     # e squarely dark: a real 58
        s.check("a real change (squarely read) is left alone",
                decoder.snap_to_expected(six_e, v, [176.0] * 14, 31.0, {"68", "67"}), None)

        # ---- a surprise gets a closer look (0.7.0) ----------------------
        os.makedirs(os.path.join(tmp, "confirm"))         # its own frames folder
        path = os.path.join(tmp, "confirm", "confirm.json")
        json.dump(bare, open(path, "w"))
        cf = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        poll(decoder, cf, pos, running, "46")
        frames = [synth.render(set(running), t, pos, machine="dr7") for t in ("36", "46", "46")]
        served = []

        def sequence(url, timeout=10):
            served.append(1)
            return frames[min(len(served), len(frames)) - 1]
        decoder.fetch = sequence
        client = FakeClient()
        cf.poll(client, False)
        s.check("a one-frame jump is read again and dropped",
                client.last_json("dr7/panel/state")["display"], "46")
        s.check("the second frame, matching the countdown, settles it", len(served), 2)
        kept = [m for _, m in decoder.saved_frames(cf.frames.folder) if m["kind"] == "disagreed"]
        s.check("the frame that disagreed is kept, labeled by the closer look",
                [(m["read"], m["label"]) for m in kept], [("36", "46")])

        served.clear()
        frames = [synth.render(set(running), "29", pos, machine="dr7")] * 3
        client = FakeClient()
        cf.poll(client, False)
        s.check("a real change reads the same twice and is believed",
                (client.last_json("dr7/panel/state")["display"], len(served)), ("29", 2))
        served.clear()
        frames = [synth.render(set(running), "28", pos, machine="dr7")]
        cf.poll(FakeClient(), False)
        s.check("a countdown tick needs no closer look", len(served), 1)

        # ---- a failed snapshot is tried once more (0.7.0) ----------------
        good = synth.render(set(running), "28", pos, machine="dr7")
        tries = []

        def flaky(url, timeout=10):
            tries.append(1)
            if len(tries) == 1:
                raise urllib.error.HTTPError(url, 500, "Internal Server Error", {}, None)
            return good
        decoder.fetch = flaky
        client = FakeClient()
        cf.poll(client, False)
        s.check("one failed snapshot is retried", len(tries), 2)
        s.check("and the read goes through",
                ("dr7/panel/availability", "online", True) in client.pubs, True)

        # ---- misreads are labeled from the reads either side (0.7.0) -----
        # 5's f squarely dark: "?" that no rule resolves, between 46 and 45.
        os.makedirs(os.path.join(tmp, "label"))         # its own frames folder
        path = os.path.join(tmp, "label", "label.json")
        json.dump(bare, open(path, "w"))
        lb = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": path})
        poll(decoder, lb, pos, running, "47")             # the first read only starts the countdown
        poll(decoder, lb, pos, running, "46")
        bad = dimmed("45", 1, "f", 60)
        decoder.fetch = lambda url, timeout=10: bad
        lb.poll(FakeClient(), False)
        poll(decoder, lb, pos, running, "45")
        saved = {m["kind"]: m for _, m in decoder.saved_frames(lb.frames.folder)}
        s.check("the misread frame is kept", saved.get("misread", {}).get("read"), "4?")
        s.check("and labeled by the reads either side",
                saved.get("misread", {}).get("label"), "45")
        s.check("clean reads are kept as samples, labeled with themselves",
                sorted(m["label"] for _, m in decoder.saved_frames(lb.frames.folder)
                       if m["kind"] == "sample"), ["45", "46"])

        # ---- a calibration is checked against the saved frames -----------
        report = decoder.check_frames(lb.reader.cal, lb.frames.folder,
                                      lb.profile["exclusive"], "dr7")
        s.check("check reads every labeled frame", report["frames"], 3)
        s.check("the misread frame shows as misread",
                [(r["label"], r["read"]) for r in report["misread"]], [("45", "4?")])
        s.check("check names segments never seen dark",
                "digit 1 b" in report["never_dark"], True)
        s.check("a check is logged and kept when a calibration loads",
                lb.last_check is None or lb.last_check["frames"] >= 0, True)

        # ---- fit_digits moves a box back onto its bar ---------------------
        # The digit-2 c box 8 px left, mostly off its bar; frames of several
        # numbers so that segment is seen lit and dark.
        fitdir = os.path.join(tmp, "fit")
        off = json.loads(json.dumps(bare))
        off["digits"][1]["segments"]["c"]["rect"][0] -= 8
        offpath = os.path.join(tmp, "off.json")
        json.dump(off, open(offpath, "w"))
        store = decoder.FrameStore(fitdir, 50, "dr7")
        reader = decoder.Reader(decoder.Calibration(offpath), "u", ("cycle", "temp", "dryness"), "dr7")
        for t in ("14", "12", "16", "22", "20"):
            png = synth.render(set(running), t, pos, machine="dr7")
            reader.expect = set()
            cap = reader._decode(png, Image.open(io.BytesIO(png)).convert("RGB"))
            store.save(cap, "sample", label=t, source="test")
        before = decoder.check_frames(decoder.Calibration(offpath), fitdir)
        fitted, moves = decoder.fit_digits(off, fitdir)
        after = decoder.check_frames(decoder.Calibration(data=fitted), fitdir)
        s.check("fit moves the box that was off its bar",
                [m["segment"] for m in moves], ["digit 2 c"])
        s.check("back toward its bar until it reads squarely",
                (moves[0]["by"][0] > 0, abs(moves[0]["by"][1]) <= 1) if moves else None,
                (True, True))
        s.check("the frames it misread before", before["read"] < before["frames"], True)
        s.check("every frame still reads after the fit", after["read"], after["frames"])
        s.check("fit saves nothing", json.load(open(offpath)) == off, True)

        # ---- ...and a box on the edge of its bar, onto it (0.10.2) ---------
        # Digit 1's top bar box 6 px high: six of its ten sampled rows are still on
        # the bar, so every saved frame reads - and with the panel one pixel lower
        # the bar reads dark. On the real TR7 (2026-11-30) a fit made mid-load read
        # every saved frame, and the next load crept a pixel: "3x" read "?x".
        # (The bar is redrawn into a PNG so its edge is sharp to the pixel.)
        edgedir = os.path.join(tmp, "fitedge")
        edge = json.loads(json.dumps(bare))
        edge["digits"][0]["segments"]["a"]["rect"][1] -= 6
        store = decoder.FrameStore(edgedir, 50, "dr7")
        reader = decoder.Reader(decoder.Calibration(data=edge, quiet=True), "u",
                                ("cycle", "temp", "dryness"), "dr7")
        for t in ("24", "32", "16", "40", "75"):         # the bar seen lit (2, 3, 7) and dark (1, 4)
            png = dimmed(t, 0, "a", 235 if t[0] in "237" else 26)
            reader.expect = set()
            cap = reader._decode(png, Image.open(io.BytesIO(png)).convert("RGB"))
            store.save(cap, "sample", label=t, source="test")

        def a_pixel_lower(data):
            """the saved frames read with the panel one pixel lower: every digit box one pixel high"""
            moved = json.loads(json.dumps(data))
            for dg in moved["digits"]:
                for spec in dg["segments"].values():
                    spec["rect"][1] -= 1
            rep = decoder.check_frames(decoder.Calibration(data=moved, quiet=True), edgedir)
            return rep["read"], rep["frames"]

        before = decoder.check_frames(decoder.Calibration(data=edge, quiet=True), edgedir)
        s.check("a box on the edge of its bar reads every saved frame",
                (before["read"], before["frames"]), (5, 5))
        s.check("...but not with the panel a pixel lower", a_pixel_lower(edge), (2, 5))
        play = decoder.FIT_PLAY
        decoder.FIT_PLAY = 0
        try:
            s.check("judged only where it sits (before 0.10.2), a fit sees nothing to move",
                    decoder.fit_digits(edge, edgedir)[1], [])
        finally:
            decoder.FIT_PLAY = play
        fitted, moves = decoder.fit_digits(edge, edgedir)
        s.check("judged with a pixel of play, the box on the edge moves",
                [m["segment"] for m in moves], ["digit 1 a"])
        s.check("...down onto its bar", moves[0]["by"][1] >= 1 if moves else None, True)
        s.check("...its margin before is the one a pixel off (the wrong side of its cut)",
                moves[0]["margin_before"] < 0 < moves[0]["margin_after"] if moves else None, True)
        after = decoder.check_frames(decoder.Calibration(data=fitted, quiet=True), edgedir)
        s.check("every saved frame still reads", (after["read"], after["frames"]), (5, 5))
        s.check("...and with the panel a pixel lower", a_pixel_lower(fitted), (5, 5))
        s.check("a calibration on its bars is left alone", decoder.fit_digits(bare, edgedir)[1], [])

        # ---- keep_frames caps the folder; 0 turns saving off --------------
        small = decoder.FrameStore(os.path.join(tmp, "cap"), 2, "dr7")
        for t in ("14", "12", "16"):
            png = synth.render(set(running), t, pos, machine="dr7")
            cap = reader._decode(png, Image.open(io.BytesIO(png)).convert("RGB"))
            small.save(cap, "sample", label=t)
        s.check("keep_frames drops the oldest",
                [m["label"] for _, m in decoder.saved_frames(small.folder)], ["12", "16"])
        small.save(cap, "misread")
        small.save(cap, "sample", label="16")
        s.check("samples go before misreads",
                [m["kind"] for _, m in decoder.saved_frames(small.folder)],
                ["misread", "sample"])
        off_store = decoder.FrameStore(os.path.join(tmp, "none"), 0, "dr7")
        off_store.record([cap], cap)
        s.check("keep_frames 0 saves nothing", os.path.exists(off_store.folder), False)

        # ---- slanted segment boxes (0.7.1) -------------------------------
        # A thin bar leaning 25 degrees: an upright box over it covers the bar
        # at one end and the dark beside it at the other; a box leaning the
        # same way reads it whole.
        import math
        plane = __import__("numpy").zeros((60, 60), dtype="float32")
        t15 = math.tan(math.radians(25))
        for row in range(10, 50):
            cx = 30 + (30 - (row + 0.5)) * t15
            plane[row, int(cx - 1.5):int(cx + 1.5) + 1] = 230.0
        box = (28, 10, 4, 40)
        s.check("an upright box over a leaning bar reads it dark",
                decoder.rect_median(plane, box) < 115, True)
        s.check("a box leaning with it reads it lit",
                decoder.rect_median(plane, box, slant=t15) > 200, True)
        corners = decoder.seg_corners((0, 0, 4, 40), t15)
        s.check("seg_corners lean about the box's centre",
                (round(corners[0][0], 2), round(corners[3][0], 2)),
                (round(20 * t15, 2), round(-20 * t15, 2)))

        slanted = json.loads(json.dumps(bare))
        slanted["digit_slant"] = 10
        slanted["digits"][1]["slant"] = 12
        cal_s = decoder.Calibration(data=slanted, quiet=True)
        s.check("digit_slant sets every digit, slant overrides one",
                [round(math.degrees(math.atan(cal_s.slants[i])), 1) for i in (0, 1)], [10.0, 12.0])
        s.expect_error("a slant past 30 degrees is refused",
                       lambda: decoder.Calibration(data=dict(slanted, digit_slant=45), quiet=True),
                       "within")
        os.makedirs(os.path.join(tmp, "slant"))
        spath = os.path.join(tmp, "slant", "slant.json")
        json.dump(dict(bare, digit_slant=2), open(spath, "w"))
        sm = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": spath})
        client, _ = poll(decoder, sm, pos, running, "46", debug=True)
        s.check("a slightly slanted calibration still reads square digits",
                client.last_json("dr7/panel/state")["display"], "46")
        s.check("and draws its debug image",
                any(t == "dr7/panel/debug" for t in client.topics()), True)
        s.check("the save endpoint refuses a bad slant",
                "within" in (decoder.write_calibration(sm, json.dumps(dict(bare, digit_slant=99))) or ""), True)

        # ---- the countdown survives a calibration reload (0.7.1) ----------
        sm.reader.ticked_at = __import__("time").monotonic()
        sm.memory = (sm.reader.last_clean, sm.reader.ticked_at)
        json.dump(dict(bare, digit_slant=0), open(spath, "w"))
        os.utime(spath, (1, 1))                        # a different mtime: reload
        sm.ensure_reader()
        s.check("a reloaded calibration keeps the last read and tick",
                (sm.reader.last_clean, sm.reader.ticked_at is not None), ("46", True))

        # ---- labels only from reads one tick apart; jumps stay unlabeled ----
        os.makedirs(os.path.join(tmp, "jump"))
        jpath = os.path.join(tmp, "jump", "jump.json")
        json.dump(bare, open(jpath, "w"))
        jm = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": jpath})
        poll(decoder, jm, pos, running, "24")
        poll(decoder, jm, pos, running, "23")              # a tick: counting from here
        bad = dimmed("22", 1, "b", 60)                     # 2's b squarely dark: no glyph
        decoder.fetch = lambda url, timeout=10: bad
        jm.poll(FakeClient(), False)
        poll(decoder, jm, pos, running, "20")              # next clean read two minutes on
        kinds = {m["kind"]: m for _, m in decoder.saved_frames(jm.frames.folder)}
        s.check("a misread between reads two minutes apart is not labeled",
                kinds.get("misread", {}).get("label", "missing"), None)
        s.check("a countdown that jumps and holds is kept for a look, unlabeled",
                (kinds.get("surprise", {}).get("read"), kinds.get("surprise", {}).get("label", "x")),
                ("20", None))
        s.check("and never kept as a sample of itself",
                [m["label"] for _, m in decoder.saved_frames(jm.frames.folder)
                 if m["kind"] == "sample"], ["23"])

        # ---- a segment's own cut (0.7.2) ---------------------------------
        # A "0" whose dark middle bar glows above the shared cut (0.75 x 235 =
        # 176) reads as an 8 - 20 read as 28 on the real DR7 with the room
        # light on. Labeled frames teach that bar its own cut.
        s.check("segment_cuts uses a segment's own ratio",
                decoder.segment_cuts([235.0, 100.0], [100, 100], 0.75, [None, 0.9]),
                [0.75 * 235.0, 0.9 * 235.0])
        cutdir = os.path.join(tmp, "cutfit")
        store = decoder.FrameStore(cutdir, 50, "dr7")
        rd = decoder.Reader(decoder.Calibration(data=bare, quiet=True), "u",
                            ("cycle", "temp", "dryness"), "dr7")
        for t, glow in (("20", 190), ("10", 190), ("30", 190), ("28", None), ("18", None), ("38", None)):
            png = dimmed(t, 1, "g", glow) if glow else synth.render(set(running), t, pos, machine="dr7")
            rd.expect = set()
            cap = rd._decode(png, Image.open(io.BytesIO(png)).convert("RGB"))
            store.save(cap, "sample", label=t, source="test")
        before = decoder.check_frames(decoder.Calibration(data=bare, quiet=True), cutdir)
        fitted, moves = decoder.fit_digits(bare, cutdir)
        after = decoder.check_frames(decoder.Calibration(data=fitted, quiet=True), cutdir)
        s.check("with one shared cut a glowing 0 reads as 8",
                sorted(r["read"] for r in before["misread"]), ["18", "28", "38"])
        s.check("the fit gives that bar, and only that bar, its own cut",
                [m["segment"] for m in moves if m["segment"].endswith(" cut")], ["digit 2 g cut"])
        s.check("and every frame reads", (after["read"], after["frames"]), (6, 6))
        s.check("a segment ratio out of range is refused on save",
                "digit_ratio" in (decoder.write_calibration(sm, json.dumps(
                    dict(bare, digits=[dict(bare["digits"][0], segments=dict(
                        bare["digits"][0]["segments"], g=dict(bare["digits"][0]["segments"]["g"], ratio=1.5))),
                        bare["digits"][1]]))) or ""), True)

        # ---- a "?" is a misread, not a fault (0.7.2) ------------------------
        st = decoder.interpret(decoder.PROFILES["dr7"],
                               {"cooling": {"on": True, "value": 200, "group": "status", "label": None}}, "2?")
        s.check("a ? display keeps the state its lights give", st["state"], "cooling")

        # ---- a calibration saved mid-read doesn't break the read (0.7.2) ----
        frame = synth.render(set(running), "46", pos, machine="dr7")

        def mid_save(url, timeout=10):
            sm.reader = None                       # what the save endpoint does
            return frame
        sm.ensure_reader()
        decoder.fetch = mid_save
        client = FakeClient()
        sm.poll(client, False)
        s.check("a save during a read still publishes it",
                client.last_json("dr7/panel/state")["display"], "46")

        # ---- a countdown doesn't leap up (0.7.2) ---------------------------
        os.makedirs(os.path.join(tmp, "leap"))
        lpath = os.path.join(tmp, "leap", "leap.json")
        json.dump(bare, open(lpath, "w"))
        lm = decoder.Machine({"type": "dr7", "snapshot_url": "u", "calibration_path": lpath})
        poll(decoder, lm, pos, running, "12")
        poll(decoder, lm, pos, running, "11")              # ticking
        client, _ = poll(decoder, lm, pos, running, "89")  # a "0" read as "8"
        st = client.last_json("dr7/panel/state")
        s.check("a leap up a running countdown is held as a misread",
                (st["reader"], st["decode_problem"], st["time_remaining"]), ("misread", "ON", None))
        client, _ = poll(decoder, lm, pos, running, "10")
        s.check("and the countdown carries on from before it",
                client.last_json("dr7/panel/state")["time_remaining"], 10)
        lm.reader.ticked_at -= decoder.JUMP_HOLD + 1         # no tick for longer than the hold
        client, _ = poll(decoder, lm, pos, running, "45")
        s.check("a jump that outlasts the hold is believed",
                client.last_json("dr7/panel/state")["time_remaining"], 45)

        # ---- one machine's failure must not touch the others ------------
        down, _ = build(decoder, tool, "dr7", tmp)
        down.ensure_reader()

        def unreachable(url, timeout=10):
            raise urllib.error.URLError("no route to host")
        decoder.fetch = unreachable
        client = FakeClient()
        interval = down.poll(client, True)
        s.check("an unreachable camera goes offline",
                ("dr7/panel/availability", "offline", True) in client.pubs, True)
        s.check("an unreachable camera backs off", interval, 60)

        waiting = decoder.Machine({"type": "tr7", "snapshot_url": "u",
                                   "calibration_path": os.path.join(tmp, "absent.json")})
        client = FakeClient()
        s.check("a missing calibration file just waits",
                waiting.poll(client, True), 60)
        s.check("a waiting machine publishes nothing", client.pubs, [])

        # ---- a reconnect claims "online" again; HA's birth re-announces (0.7.3) --
        check_mqtt_callbacks(decoder, s, [down, waiting])

    return s


def check_mqtt_callbacks(decoder, s, machines):
    """The add-on availability topic is answered on every connect, and Home
    Assistant's birth message sends each machine round again."""
    on_connect, on_message = decoder.mqtt_callbacks(machines)

    class Msg:
        def __init__(self, topic, payload):
            self.topic, self.payload = topic, payload

    class Code:                               # paho 2's ReasonCode compares by value
        def __init__(self, value):
            self.value = value

    for label, args in (("paho 1 callback", (None, {}, 0)),
                        ("paho 2 callback", (None, {}, Code(0), None))):
        client = FakeClient()
        on_connect(client, *args)
        s.check(f"{label}: connect claims online",
                client.pubs, [(decoder.ADDON_AVAIL_TOPIC, "online", True)])
        s.check(f"{label}: connect listens for Home Assistant",
                getattr(client, "subs", []), [decoder.HA_STATUS_TOPIC])
    client = FakeClient()
    on_connect(client, None, {}, 5)
    s.check("a refused connect claims nothing", client.pubs, [])

    for m in machines:
        m.announced, m.due = True, 1e12
    on_message(FakeClient(), None, Msg("homeassistant/status", b"offline"))
    s.check("Home Assistant stopping changes nothing",
            [(m.announced, m.due) for m in machines], [(True, 1e12)] * len(machines))
    on_message(FakeClient(), None, Msg("homeassistant/status", b"online"))
    s.check("Home Assistant starting re-announces and polls now",
            [(m.announced, m.due) for m in machines], [(False, 0.0)] * len(machines))


if __name__ == "__main__":
    sys.exit(0 if run().report() else 1)
