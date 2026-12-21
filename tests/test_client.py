"""Client (BLE I/O) tests against a scripted fake ``bleak`` layer.

``xbloom_ble.client`` is the only module that touches hardware. We never talk to a
real machine here: a :class:`FakeBleak` stands in for ``bleak.BleakClient`` and
delivers ``ffe2`` notifications through the registered callback in response to the
command frames the client writes — so the full load / start / cancel / save-slots /
telemetry flows run headless and deterministically.
"""

from __future__ import annotations

import asyncio

import pytest

from xbloom_ble.client import CHAR_STATUS, MachineBusy, XBloomClient, XBloomError, scan
from xbloom_ble.recipe import Recipe

# ── real-shape frames (0x57 status = 580207571f10000000c1<state>000000<crc>) ──
ARMED = "580207571f10000000c11f000000ce5e"       # 0x1f
STARTING = "580207571f10000000c122000000b399"    # 0x22
READY = "580207571f10000000c12400000029d2"       # 0x24  (coffee-ready beep, terminal)
IDLE = "580207571f10000000c1010000002d33"        # 0x01
NO_WATER = "580207571f10000000c10c000000a2b8"    # 0x0c
NO_BEANS = "580207571f10000000c10f0000000000"    # 0x0f  (dummy crc; parser ignores it)
SLOTS_SAVED = "580207571f10000000c1250000000000"  # 0x25
ACK_42 = "580207421f0c000000c1c5c2"              # commit echo
WATER35 = "5802074b9e10000000c100b8084759b4"     # 0x4b water 35.0 g
COFFEE12 = "580207155010000000c19eef4141ceba"    # 0x15 coffee 12.12 g

RECIPE = Recipe.from_dict({
    "name": "T", "dose_g": 16, "grind": 55, "ratio": 15,
    "pours": [{"ml": 40, "temp_c": 92, "pattern": "spiral", "pause_s": 30,
               "rpm": 100, "flow_ml_s": 3.0},
              {"ml": 200, "temp_c": 92, "pattern": "spiral", "pause_s": 5,
               "rpm": 100, "flow_ml_s": 3.0}],
})


class FakeBleak:
    """Scripted stand-in for ``bleak.BleakClient``.

    Delivers per-command notifications: when the client writes a frame, we push the
    scripted ``ffe2`` frames for that command byte back through the notify callback.
    """

    def __init__(self, address="AA:BB:CC:DD:EE:FF", **_):
        self.address = address
        self.is_connected = False
        self.writes: list[bytes] = []
        self._cb = None
        self._aux_cb = None
        self._slot_writes = 0
        # command byte (offset 3) -> frames to push after that write
        self.script: dict[int, list[str]] = {
            0x41: [ARMED],            # pours frame -> machine arms
            0x44: [ARMED],            # no-grind pours -> arms
            0x42: [ACK_42, STARTING],  # commit -> acts (grinding)
            0xF7: [IDLE],             # set-mode -> idle (PRO ready / back to AUTO)
        }

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def start_notify(self, char, cb):
        if char == CHAR_STATUS:
            self._cb = cb
        else:
            self._aux_cb = cb

    async def stop_notify(self, char):
        pass

    def _push(self, hx: str):
        if self._cb is not None:
            self._cb(None, bytearray(bytes.fromhex(hx)))

    async def write_gatt_char(self, char, data, response=False):
        data = bytes(data)
        self.writes.append(data)
        cmd = data[3]
        for hx in self.script.get(cmd, []):
            self._push(hx)
        if cmd == 0xF6:  # a slot write; the machine stores after the full trio
            self._slot_writes += 1
            if self._slot_writes >= 3:
                self._push(SLOTS_SAVED)


def _cmds(fake: FakeBleak) -> list[int]:
    return [w[3] for w in fake.writes]


def _client(fake: FakeBleak) -> XBloomClient:
    c = XBloomClient("AA:BB:CC:DD:EE:FF")
    c._client = fake
    fake.is_connected = True
    return c


def run(coro):
    return asyncio.run(coro)


# ── scan / connect ─────────────────────────────────────────────────────────
def test_scan_matches_by_name(monkeypatch):
    import bleak

    class Dev:
        address = "AA:BB:CC:DD:EE:FF"
        name = "XBLOOM-TEST"

    class Adv:
        local_name = "XBLOOM-TEST"
        service_uuids = []

    async def fake_discover(timeout=8.0, return_adv=True):
        return {"AA:BB:CC:DD:EE:FF": (Dev(), Adv())}

    monkeypatch.setattr(bleak.BleakScanner, "discover", staticmethod(fake_discover))
    found = run(scan(timeout=0.01))
    assert found and found[0].address == "AA:BB:CC:DD:EE:FF"


def test_connect_and_context_manager(monkeypatch):
    import bleak

    fake = FakeBleak()
    monkeypatch.setattr(bleak, "BleakClient", lambda addr: fake)

    async def go():
        async with XBloomClient("AA:BB:CC:DD:EE:FF") as c:
            assert c._client.is_connected
        assert not fake.is_connected  # __aexit__ disconnected

    run(go())


# ── loading (arms only, never brews) ───────────────────────────────────────
def test_load_recipe_arms_and_sends_four_frames():
    fake = FakeBleak()
    c = _client(fake)
    ev = run(c.load_recipe(RECIPE, settle=0.01))
    assert ev.state_name == "armed"
    # a4 (session) + status query (0x56) + a6 + a8 + pours(0x41); no brew opcodes.
    cmds = _cmds(fake)
    assert cmds[:2] == [0xA4, 0x56]
    assert cmds[-1] == 0x41
    assert not ({0x42, 0x46, 0x47} & set(cmds)), "loading must never brew"


def test_load_recipe_requires_connection():
    c = XBloomClient("AA:BB:CC:DD:EE:FF")  # never connected
    with pytest.raises(XBloomError):
        run(c.load_recipe(RECIPE, settle=0.01))


# ── starting (adaptive) ────────────────────────────────────────────────────
def test_start_acts_on_commit_without_0x46():
    fake = FakeBleak()
    c = _client(fake)
    ev = run(c.start(settle=0.5))
    assert ev.state_name == "starting"
    assert 0x42 in _cmds(fake)
    assert 0x46 not in _cmds(fake)  # machine acted -> don't nudge


def test_start_nudges_with_0x46_when_stalled():
    fake = FakeBleak()
    fake.script[0x42] = [ACK_42]        # commit acked but machine stalls (no state)
    fake.script[0x46] = [STARTING]      # the nudge gets it going
    c = _client(fake)
    ev = run(c.start(settle=0.05))
    assert 0x46 in _cmds(fake)
    assert ev.state_name == "starting"


def test_start_returns_refusal_state():
    fake = FakeBleak()
    fake.script[0x42] = [NO_WATER]
    c = _client(fake)
    ev = run(c.start(settle=0.5))
    assert ev.state_name == "no_water"


def test_start_falls_back_to_synthetic_when_silent():
    fake = FakeBleak()
    fake.script[0x42] = []              # commit produces nothing
    fake.script[0x46] = []              # nudge produces nothing either
    c = _client(fake)
    ev = run(c.start(settle=0.02))
    assert ev.state_name == "brewing"   # best-effort synthetic; raw is empty
    assert ev.raw == b""


# ── brew (load + start) & cancel ───────────────────────────────────────────
def test_brew_loads_then_starts():
    fake = FakeBleak()
    c = _client(fake)
    ev = run(c.brew(RECIPE, settle=0.01))
    cmds = _cmds(fake)
    assert 0x41 in cmds and 0x42 in cmds     # loaded then committed
    assert ev.state_name == "starting"


def test_cancel_sends_0x47():
    fake = FakeBleak()
    c = _client(fake)
    run(c.cancel_brew())
    assert _cmds(fake) == [0x47]


# ── save-slots (never brews) ───────────────────────────────────────────────
def _status_frame(state: int) -> str:
    """A 0x57 status frame carrying ``state`` (crc is not checked by the parser)."""
    return f"580207571f10000000c1{state:02x}000000" + "0000"


AUTO_AT_REST = _status_frame(0x41)    # Auto-mode selector parks the machine here
SAVE = {"busy_window": 0.2, "settle": 0}   # a look that does not wait for a slow machine


def _slot_fake(on_status_query: list[str]) -> FakeBleak:
    """A fake whose answer to the 0x56 status query is ``on_status_query``."""
    fake = FakeBleak()
    fake.script[0x56] = on_status_query
    return fake


def _assert_nothing_written(fake: FakeBleak) -> None:
    cmds = _cmds(fake)
    assert 0xF7 not in cmds, f"a PRO/AUTO mode frame was sent to a machine not at rest: {cmds}"
    assert 0xF6 not in cmds, f"a slot frame was sent to a machine not at rest: {cmds}"


@pytest.mark.parametrize(
    "frames",
    [[_status_frame(0x3B)],
     [_status_frame(0x3A)],
     [_status_frame(0x1D)],
     [IDLE, _status_frame(0x3B)]],
    ids=["brewing", "unlisted_brew_state_0x3a", "loading_alone_is_not_rest",
         "the_last_status_wins_over_an_earlier_idle"],
)
def test_save_slots_refuses_unless_the_last_status_is_at_rest(frames):
    fake = _slot_fake(frames)
    c = _client(fake)
    with pytest.raises(MachineBusy):
        run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    _assert_nothing_written(fake)


def test_save_slots_refuses_when_only_scale_frames_answer():
    """No 0x57 status at all (scale frames do count as frames, but say nothing about state)."""
    fake = _slot_fake([WATER35, COFFEE12, WATER35])
    c = _client(fake)
    with pytest.raises(MachineBusy, match="did not report its state") as exc:
        run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    assert exc.value.state is None and exc.value.frames == 3
    _assert_nothing_written(fake)


def test_save_slots_refusal_names_the_state_in_words():
    fake = _slot_fake([_status_frame(0x24)])
    c = _client(fake)
    with pytest.raises(MachineBusy, match="lift the cup"):
        run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))


def test_save_slots_at_rest_writes_and_returns_without_waiting_the_whole_window(caplog):
    caplog.set_level("INFO", logger="xbloom_ble")
    fake = _slot_fake([_status_frame(0x1D), AUTO_AT_REST])
    c = _client(fake)
    # A 60 s window: if the look waited it out, the 20 s cap would fail the test.
    run(asyncio.wait_for(
        c.save_slots([RECIPE, RECIPE, RECIPE], busy_window=60, settle=0), timeout=20))
    assert _cmds(fake).count(0xF6) == 3
    assert "machine at rest (complete, 0x41; 2 frames heard) — writing slots" in caplog.text


def test_save_slots_idle_also_counts_as_at_rest():
    fake = _slot_fake([WATER35, IDLE])
    c = _client(fake)
    run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    assert _cmds(fake).count(0xF6) == 3


def test_save_slots_will_not_write_when_the_machine_says_nothing():
    fake = _slot_fake([])
    c = _client(fake)
    with pytest.raises(MachineBusy, match="no status answer"):
        run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    _assert_nothing_written(fake)


def test_save_slots_idle_not_confirmed_after_pro_refuses_and_restores_auto():
    fake = _slot_fake([AUTO_AT_REST])
    fake.script[0xF7] = []                       # the PRO switch is never answered
    c = _client(fake)
    c.ack_timeout = 0.2
    with pytest.raises(MachineBusy, match="idle not confirmed"):
        run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    assert 0xF6 not in _cmds(fake)
    assert _cmds(fake).count(0xF7) == 2          # PRO, then back to AUTO


def test_save_slots_a_hung_save_puts_auto_mode_back():
    fake = _slot_fake([AUTO_AT_REST])
    fake._slot_writes = -100                     # the machine never reports 0x25 (stuck at RETRY)
    c = _client(fake)
    c.ack_timeout = 0.2
    with pytest.raises(XBloomError, match="timed out"):
        run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    assert _cmds(fake).count(0xF6) == 3
    assert _cmds(fake)[-1] == 0xF7 and _cmds(fake).count(0xF7) == 2   # PRO, then AUTO restored


def test_save_slots_paces_the_status_query_half_a_second_after_a4():
    stamps: list[tuple[int, float]] = []

    class Timed(FakeBleak):
        async def write_gatt_char(self, char, data, response=False):
            stamps.append((bytes(data)[3], asyncio.get_running_loop().time()))
            await super().write_gatt_char(char, data, response)

    fake = Timed()
    fake.script[0x56] = [AUTO_AT_REST]
    c = _client(fake)
    run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    t = dict(reversed(stamps))                   # first write of each command byte
    assert t[0x56] - t[0xA4] >= 0.45, f"0x56 followed a4 too closely: {stamps}"


class _LateStatusFake(FakeBleak):
    """A machine that answers the 0x56 status query only after ``delay`` seconds — what a machine
    woken from standby does. The load path always settled 2 s after the handshake; the slot path
    listened 3 s with no settle, heard nothing, and refused every write on an idle machine."""

    def __init__(self, delay: float, frames: list[str]):
        super().__init__()
        self.delay, self.late = delay, frames

    async def write_gatt_char(self, char, data, response=False):
        await super().write_gatt_char(char, data, response)
        if bytes(data)[3] == 0x56:
            loop = asyncio.get_running_loop()
            for hx in self.late:
                loop.call_later(self.delay, self._push, hx)


def test_save_slots_hears_a_machine_that_answers_the_handshake_late():
    fake = _LateStatusFake(0.5, [AUTO_AT_REST])
    c = _client(fake)
    run(c.save_slots([RECIPE, RECIPE, RECIPE], busy_window=0.3, settle=0.6))
    assert _cmds(fake).count(0xF6) == 3, f"a late answer was not heard: {_cmds(fake)}"


def test_save_slots_still_refuses_a_late_brew_state():
    fake = _LateStatusFake(0.5, [_status_frame(0x3B)])
    c = _client(fake)
    with pytest.raises(MachineBusy):
        run(c.save_slots([RECIPE, RECIPE, RECIPE], busy_window=0.3, settle=0.6))
    assert 0xF6 not in _cmds(fake) and 0xF7 not in _cmds(fake)


#: Captured 2026-11-01 13:11:03 (scrubbed: no address): ONE notification carrying a water-scale
#: frame with the 0x25 slots-saved status glued behind it.
GLUED_SCALE_THEN_SAVED = "5802074b9e10000000c100000000fd32" "580207571f10000000c12500000092ce"


class _GluedSavedFake(FakeBleak):
    """The machine acknowledges the stored trio inside a glued notification, as measured."""

    async def write_gatt_char(self, char, data, response=False):
        data = bytes(data)
        self.writes.append(data)
        for hx in self.script.get(data[3], []):
            self._push(hx)
        if data[3] == 0xF6:
            self._slot_writes += 1
            if self._slot_writes >= 3:
                self._push(GLUED_SCALE_THEN_SAVED)


def test_save_slots_hears_slots_saved_glued_behind_a_scale_frame():
    fake = _GluedSavedFake()
    fake.script[0x56] = [AUTO_AT_REST]
    c = _client(fake)
    run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    assert _cmds(fake).count(0xF6) == 3


def test_save_slots_a_brew_seen_after_pro_writes_no_slot_and_restores_auto():
    fake = _slot_fake([AUTO_AT_REST])
    fake.script[0xF7] = [_status_frame(0x3B)]      # the PRO switch is answered by a brew state
    c = _client(fake)
    with pytest.raises(MachineBusy):
        run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    assert 0xF6 not in _cmds(fake)
    assert _cmds(fake).count(0xF7) == 2            # PRO, then back to AUTO


def test_save_slots_programs_three_and_never_brews():
    fake = _slot_fake([AUTO_AT_REST])
    c = _client(fake)
    run(c.save_slots([RECIPE, RECIPE, RECIPE], **SAVE))
    cmds = _cmds(fake)
    assert cmds.count(0xF6) == 3                     # three slot writes
    assert not ({0x42, 0x46, 0x47} & set(cmds))      # never a brew opcode


def test_save_slots_rejects_wrong_count():
    fake = FakeBleak()
    c = _client(fake)
    with pytest.raises(XBloomError):
        run(c.save_slots([RECIPE, RECIPE]))


# ── telemetry streaming ────────────────────────────────────────────────────
def test_stream_telemetry_decodes_weights_and_stops_on_ready():
    fake = FakeBleak()
    c = _client(fake)
    events = []

    async def feed():
        await asyncio.sleep(0.02)
        for hx in (WATER35, COFFEE12, READY, IDLE):
            fake._push(hx)
            await asyncio.sleep(0.01)

    async def go():
        await asyncio.gather(
            c.stream_telemetry(events.append, duration=5.0),
            feed(),
        )

    run(go())
    assert any(e.water_g == 35.0 for e in events)
    assert any(e.coffee_g == 12.12 for e in events)
    assert events[-1].state_name == "ready"     # stopped at the beep (0x24 terminal)


def test_stream_telemetry_capture_aux_taps_ffe3():
    fake = FakeBleak()
    c = _client(fake)

    async def feed():
        await asyncio.sleep(0.02)
        fake._push(READY)

    async def go():
        await asyncio.gather(
            c.stream_telemetry(lambda e: None, duration=5.0, capture_aux=True),
            feed(),
        )

    run(go())
    assert fake._aux_cb is not None    # the ffe3 aux tap was subscribed


def test_stream_telemetry_honours_duration():
    fake = FakeBleak()
    c = _client(fake)
    # nothing is ever pushed -> returns when the (tiny) duration elapses, no hang
    run(c.stream_telemetry(lambda e: None, duration=0.05))


# ── held session (open_session): the on-connect handshake that shows "connected" ──
def test_open_session_subscribes_and_sends_a4():
    """open_session mirrors the phone app: subscribe to ffe2 + send the a4 frame."""
    fake = FakeBleak()
    c = _client(fake)
    run(c.open_session())
    assert fake._cb is not None                 # subscribed to ffe2
    assert _cmds(fake) == [0xA4]                 # exactly the session-start frame
    assert c._session_active and c._subscribed


def test_idle_session_drops_notifications():
    """While a session is held but no op is consuming, the machine's idle stream is
    dropped so the queue can't grow unbounded."""
    fake = FakeBleak()
    c = _client(fake)
    run(c.open_session())
    for _ in range(50):                          # simulate the machine's idle chatter
        fake._push(IDLE)
        fake._push(WATER35)
    assert c._notif_queue.empty()                # nothing queued while idle


def test_session_held_across_a_load():
    """A load reuses the held subscription and leaves it up afterwards (no teardown),
    and post-load idle frames are still dropped."""
    fake = FakeBleak()
    c = _client(fake)
    run(c.open_session())
    armed = run(c.load_recipe(RECIPE, settle=0))
    assert armed.state == 0x1F                   # armed via the queued ARMED frame
    assert c._subscribed and c._session_active   # subscription held past the op
    fake._push(IDLE)
    assert c._notif_queue.empty()                # back to idle → dropped again


def test_start_notify_drains_stale_backlog():
    """Starting consumption clears any stale queued events first."""
    from xbloom_ble.telemetry import StatusEvent
    fake = FakeBleak()
    c = _client(fake)
    c._notif_queue.put_nowait(StatusEvent(state=0x99, state_name="stale", raw=b""))
    run(c._start_notify())
    assert c._notif_queue.empty() and c._consuming is True


def test_disconnect_resets_session():
    fake = FakeBleak()
    c = _client(fake)
    run(c.open_session())
    run(c.disconnect())
    assert not c._session_active and not c._subscribed and not c._consuming
