"""Tests for comfyui-magik-delay (MagikDelay).

Run from the workspace root, inside an isolated dev environment (never against
production ComfyUI — see DEV_ENVIRONMENT.md):

    .dev-comfyui/dev-venv/bin/python -m unittest discover -s comfyui-magik-delay/tests -v

The suite is fully hermetic: it needs no ComfyUI checkout, torch, or network.
The two ComfyUI modules the node imports are stubbed through sys.modules with
shapes faithful to the verified production interfaces (ComfyUI 0.48.2):
comfy.model_management.throw_exception_if_processing_interrupted() raising
InterruptProcessingException, and server.PromptServer.instance.send_sync(event,
data, sid). The pack is loaded as a package through spec_from_file_location
with submodule_search_locations, mirroring ComfyUI's custom-node loader.

Coverage:
- Registration: NODE_CLASS_MAPPINGS / NODE_DISPLAY_NAME_MAPPINGS /
  WEB_DIRECTORY, and backend/frontend consistency of the timer event name.
- Schema: ANY wildcard semantics, seconds default/range/step/tooltips, hidden
  unique_id, RETURN_TYPES/NAMES, FUNCTION, CATEGORY, INPUT/OUTPUT_IS_LIST flags.
- IS_CHANGED returns NaN so the delay repeats on every queued execution.
- Pass-through: payload identity for scalar and nested-list payloads, single
  wait per execution, (value,) output contract, event payload fields.
- Validation: seconds bounds (0..86400), NaN/inf rejection without events,
  boundary acceptance including the 24h maximum on a jumping clock.
- Timing: deterministic fake-clock event sequences and a real short wait.
- Interrupt: InterruptProcessingException propagates, the final event is
  "interrupted" with a frozen mid-wait remaining, and no "done" is emitted.
- UI resilience: missing PromptServer instance, missing client_id, and
  send_sync failures never block the data flow.
"""

import importlib.util
import math
import os
import sys
import time
import types
import unittest


PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class InterruptProcessingException(Exception):
    """Stand-in for comfy.model_management.InterruptProcessingException."""


def _no_interrupt():
    """Default stub: production raises only when Stop/Interrupt was pressed."""
    return None


# --- ComfyUI stubs, faithful to the verified production interfaces ----------

model_management = types.ModuleType("comfy.model_management")
model_management.InterruptProcessingException = InterruptProcessingException
model_management.throw_exception_if_processing_interrupted = _no_interrupt

comfy_pkg = types.ModuleType("comfy")
comfy_pkg.model_management = model_management
sys.modules["comfy"] = comfy_pkg
sys.modules["comfy.model_management"] = model_management


class PromptServer:
    """Stand-in for server.PromptServer; the node only reads .instance."""

    instance = None


server_mod = types.ModuleType("server")
server_mod.PromptServer = PromptServer
sys.modules["server"] = server_mod

# --- Load the pack as a package, mirroring ComfyUI's custom-node loader -----

_spec = importlib.util.spec_from_file_location(
    "comfyui_magik_delay",
    os.path.join(PKG_DIR, "__init__.py"),
    submodule_search_locations=[PKG_DIR],
)
pkg = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pkg
_spec.loader.exec_module(pkg)

delay_module = sys.modules["comfyui_magik_delay.magik_delay"]
MagikDelay = delay_module.MagikDelay
ANY = delay_module.ANY


class FakeServer:
    """Records send_sync calls; optionally fails like a dropped connection."""

    def __init__(self, client_id="client-1", fail=False):
        self.client_id = client_id
        self.fail = fail
        self.events = []  # (event, data, sid) triples that got through
        self.attempts = 0  # every send_sync call, including failed ones

    def send_sync(self, event, data, sid=None):
        self.attempts += 1
        if self.fail:
            raise ConnectionError("websocket disconnected")
        self.events.append((event, data, sid))


class FakeClock:
    """Deterministic replacement for the module's time source.

    sleep() advances the clock by the requested amount, or by `jump` when
    set, to leap past long deadlines in one step.
    """

    def __init__(self, start=1000.0, jump=None):
        self.now = start
        self.jump = jump
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += self.jump if self.jump is not None else seconds


class DelayTestBase(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        PromptServer.instance = self.server
        self.addCleanup(self._restore)

    def _restore(self):
        PromptServer.instance = None
        delay_module.time = time

    def use_clock(self, **kwargs):
        clock = FakeClock(**kwargs)
        delay_module.time = clock
        return clock

    def call(self, seconds, value="payload", unique_id=None):
        """Invoke delay() exactly as the executor does under INPUT_IS_LIST."""
        return MagikDelay().delay(value=[value], seconds=[seconds], unique_id=unique_id)

    def statuses(self):
        return [data["status"] for (_, data, _) in self.server.events]


class RegistrationTests(unittest.TestCase):
    def test_node_class_mappings(self):
        self.assertEqual(pkg.NODE_CLASS_MAPPINGS, {"MagikDelay": MagikDelay})
        self.assertEqual(pkg.NODE_DISPLAY_NAME_MAPPINGS, {"MagikDelay": "Magik Delay"})
        self.assertEqual(pkg.WEB_DIRECTORY, "./js")

    def test_web_directory_ships_the_extension(self):
        js_path = os.path.join(PKG_DIR, "js", "magik_delay.js")
        self.assertTrue(os.path.isfile(js_path))
        with open(js_path, encoding="utf-8") as fh:
            source = fh.read()
        # The backend event name and node guard must match the frontend.
        self.assertIn('"magik_delay_timer"', source)
        self.assertIn('"MagikDelay"', source)


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.spec = MagikDelay.INPUT_TYPES()

    def test_required_and_hidden_inputs(self):
        self.assertEqual(set(self.spec["required"]), {"value", "seconds"})
        self.assertEqual(set(self.spec["hidden"]), {"unique_id"})

    def test_value_uses_any_wildcard(self):
        value_type = self.spec["required"]["value"][0]
        self.assertEqual(value_type, "*")
        # Wildcard semantics: it compares unequal to no type.
        self.assertFalse(value_type != "IMAGE")
        self.assertFalse(value_type != "LATENT")

    def test_seconds_input(self):
        kind, info = self.spec["required"]["seconds"]
        self.assertEqual(kind, "FLOAT")
        self.assertEqual(info["default"], 1.0)
        self.assertEqual(info["min"], 0.0)
        self.assertEqual(info["max"], 86400.0)
        self.assertEqual(info["step"], 0.1)
        self.assertTrue(info["tooltip"])

    def test_hidden_unique_id(self):
        self.assertEqual(self.spec["hidden"]["unique_id"], "UNIQUE_ID")

    def test_output_contract(self):
        self.assertEqual(MagikDelay.RETURN_TYPES, (ANY,))
        self.assertEqual(MagikDelay.RETURN_NAMES, ("value",))
        self.assertEqual(MagikDelay.FUNCTION, "delay")
        self.assertEqual(MagikDelay.CATEGORY, "Magik/Utilities")

    def test_list_flags_treat_payload_as_one_unit(self):
        self.assertTrue(MagikDelay.INPUT_IS_LIST)
        self.assertEqual(MagikDelay.OUTPUT_IS_LIST, (True,))

    def test_is_changed_forces_rerun_every_execution(self):
        result = MagikDelay.IS_CHANGED()
        self.assertIsInstance(result, float)
        self.assertTrue(math.isnan(result))


class PassThroughTests(DelayTestBase):
    def test_payload_identity_for_scalar_and_nested_payloads(self):
        self.use_clock()
        for payload in ("image-tensor", ["frame-a", "frame-b"], {"key": "value"}):
            with self.subTest(payload=payload):
                value_list = [payload]
                out = MagikDelay().delay(
                    value=value_list, seconds=[0.3], unique_id=["7"]
                )
                self.assertEqual(len(out), 1)
                self.assertIs(out[0], value_list)  # the executor's list back
                self.assertIs(out[0][0], payload)  # payload untouched

    def test_zero_seconds_passes_through_immediately(self):
        clock = self.use_clock()
        out = self.call(0.0)
        self.assertIs(out[0][0], "payload")
        self.assertEqual(clock.sleeps, [])  # never slept
        self.assertEqual(self.statuses(), ["waiting", "done"])
        self.assertEqual(self.server.events[0][1]["remaining"], 0.0)
        self.assertEqual(self.server.events[-1][1]["remaining"], 0.0)

    def test_events_carry_node_id_duration_and_client(self):
        self.use_clock()
        self.call(0.5, unique_id=["42"])
        self.assertTrue(self.server.events)
        for event, data, sid in self.server.events:
            self.assertEqual(event, "magik_delay_timer")
            self.assertEqual(sid, "client-1")
            self.assertEqual(data["node_id"], "42")
            self.assertEqual(data["duration"], 0.5)
            self.assertGreaterEqual(data["remaining"], 0.0)
        # Exactly one wait per execution: a single terminal "done".
        self.assertEqual(self.statuses().count("done"), 1)
        self.assertEqual(self.statuses()[-1], "done")
        # Remaining time never increases during the wait.
        remainings = [data["remaining"] for (_, data, _) in self.server.events]
        for before, after in zip(remainings, remainings[1:]):
            self.assertGreaterEqual(before, after)

    def test_poll_interval_is_capped_at_one_decisecond(self):
        clock = self.use_clock()
        self.call(0.5)
        self.assertTrue(clock.sleeps)
        for slept in clock.sleeps:
            self.assertGreater(slept, 0.0)
            self.assertLessEqual(slept, 0.1)

    def test_real_time_wait_blocks_for_the_requested_duration(self):
        # No fake clock here: the node must really block for ~0.25 s.
        start = time.monotonic()
        out = self.call(0.25)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.2)  # loose lower bound, no flakiness
        self.assertIs(out[0][0], "payload")
        self.assertEqual(self.statuses()[-1], "done")


class ValidationTests(DelayTestBase):
    def test_rejects_out_of_range_and_non_finite_seconds(self):
        self.use_clock()
        bad = [-1.0, -0.001, 86400.1, 1e9, float("nan"), float("inf"), float("-inf")]
        for seconds in bad:
            with self.subTest(seconds=seconds):
                with self.assertRaises(ValueError):
                    self.call(seconds)
        # Rejected inputs never start a countdown.
        self.assertEqual(self.server.events, [])

    def test_error_message_mentions_the_valid_range(self):
        self.use_clock()
        with self.assertRaisesRegex(ValueError, "0 and 86400"):
            self.call(-1.0)

    def test_boundary_zero_accepted(self):
        self.use_clock()
        out = self.call(0.0)
        self.assertIs(out[0][0], "payload")
        self.assertEqual(self.statuses()[-1], "done")

    def test_boundary_max_accepted(self):
        # Jump the fake clock 25 h past the deadline after the first poll.
        clock = self.use_clock(jump=90000.0)
        out = self.call(86400.0)
        self.assertIs(out[0][0], "payload")
        self.assertEqual(clock.sleeps, [0.1])  # one poll, then the jump
        self.assertEqual(self.server.events[0][1]["remaining"], 86400.0)
        self.assertEqual(self.statuses()[-1], "done")


class InterruptTests(DelayTestBase):
    def _set_interrupt(self, fn):
        model_management.throw_exception_if_processing_interrupted = fn
        self.addCleanup(
            setattr, model_management,
            "throw_exception_if_processing_interrupted", _no_interrupt,
        )

    def test_interrupt_before_first_wait(self):
        self.use_clock()

        def interrupt():
            raise InterruptProcessingException("stop")

        self._set_interrupt(interrupt)
        with self.assertRaises(InterruptProcessingException):
            self.call(0.5)
        self.assertEqual(self.statuses(), ["waiting", "interrupted"])

    def test_interrupt_mid_wait_propagates_and_freezes_remaining(self):
        self.use_clock()
        calls = {"n": 0}

        def interrupt():
            calls["n"] += 1
            if calls["n"] >= 3:
                raise InterruptProcessingException("stop")

        self._set_interrupt(interrupt)
        with self.assertRaises(InterruptProcessingException):
            self.call(0.5)
        # Initial notification + two loop notifications, then "interrupted".
        self.assertEqual(
            self.statuses(), ["waiting", "waiting", "waiting", "interrupted"]
        )
        remaining = self.server.events[-1][1]["remaining"]
        self.assertGreater(remaining, 0.0)  # frozen mid-wait, not zero
        self.assertLess(remaining, 0.5)
        self.assertNotIn("done", self.statuses())


class UiResilienceTests(DelayTestBase):
    def test_missing_server_instance_does_not_block(self):
        self.use_clock()
        PromptServer.instance = None
        out = self.call(0.0)
        self.assertIs(out[0][0], "payload")
        # With no server instance the wait still ran; nothing could be sent.
        self.assertEqual(self.server.events, [])

    def test_missing_client_id_sends_nothing(self):
        self.use_clock()
        PromptServer.instance = FakeServer(client_id=None)
        out = self.call(0.0)
        self.assertIs(out[0][0], "payload")
        self.assertEqual(PromptServer.instance.events, [])

    def test_send_sync_failure_never_blocks_the_flow(self):
        self.use_clock()
        PromptServer.instance = FakeServer(fail=True)  # every notify raises
        failing = PromptServer.instance
        out = self.call(0.0)
        self.assertIs(out[0][0], "payload")  # wait still completed
        self.assertGreater(failing.attempts, 0)  # notifications were attempted
        self.assertEqual(failing.events, [])     # but none got through


class UniqueIdTests(DelayTestBase):
    def test_scalar_unique_id(self):
        self.use_clock()
        self.call(0.0, unique_id="5")
        self.assertEqual({d["node_id"] for (_, d, _) in self.server.events}, {"5"})

    def test_list_unique_id(self):
        self.use_clock()
        self.call(0.0, unique_id=["5"])
        self.assertEqual({d["node_id"] for (_, d, _) in self.server.events}, {"5"})

    def test_missing_unique_id(self):
        self.use_clock()
        self.call(0.0, unique_id=None)
        self.assertEqual({d["node_id"] for (_, d, _) in self.server.events}, {None})


if __name__ == "__main__":
    unittest.main(verbosity=2)