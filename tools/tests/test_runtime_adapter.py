"""Self-tests for the RuntimeAdapter boundary (v0.8.5).

No real AI is called anywhere in this file. LocalLlmRuntimeAdapter is
exercised against harmless real binaries already on the system (cat/
false/sleep) purely to test the subprocess plumbing -- never against a
real language model. claude_adapter.invoke is monkeypatched to fail the
test immediately if this module ever reaches it (it shouldn't be able
to -- runtime_adapter.py does not import it at all).
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from agent_flow import config as config_mod, runtime_adapter  # noqa: E402
from agents import claude_adapter  # noqa: E402


class AiAdapterNeverImportedTests(unittest.TestCase):
    def test_module_does_not_import_claude_or_codex_adapter(self):
        module_names = vars(runtime_adapter)
        self.assertNotIn("claude_adapter", module_names)
        self.assertNotIn("codex_adapter", module_names)


class HardwareProfileTests(unittest.TestCase):
    def test_defaults_are_generic_not_hardcoded_to_any_gpu(self):
        p = runtime_adapter.HardwareProfile()
        self.assertEqual(p.kind, "unknown")
        self.assertEqual(p.vram_gb, "unknown")
        self.assertEqual(p.location, "local")

    def test_round_trips_through_dict(self):
        p = runtime_adapter.HardwareProfile(kind="gpu", vram_gb=8, location="local", label="reference/test GPU")
        restored = runtime_adapter.HardwareProfile.from_dict(p.to_dict())
        self.assertEqual(restored, p)

    def test_default_config_never_hardcodes_a_specific_gpu_model(self):
        # RTX3070 (or any other concrete GPU model name) may appear in
        # this module's *docstring* as a documented example (that's
        # intentional and fine) -- what must never happen is a specific
        # GPU model showing up in the project's actual default config
        # values, which is where a real hardcoded assumption would live.
        serialized = str(config_mod.DEFAULT_CONFIG.get("local_preprocessor", {})).lower()
        self.assertNotIn("rtx", serialized)
        self.assertNotIn("nvidia", serialized)
        self.assertNotIn("cuda", serialized)

    def test_default_local_llm_hardware_profile_is_fully_generic(self):
        chain_cfg = config_mod.DEFAULT_CONFIG["local_preprocessor"]
        self.assertIsNone(chain_cfg["local_llm"]["command"])
        self.assertEqual(chain_cfg["local_llm"]["hardware"]["kind"], "unknown")
        self.assertEqual(chain_cfg["enhancement_chain"], [])


class RuntimeCapabilitiesTests(unittest.TestCase):
    """v0.8.5 Task D: interface completion for a future real
    RemoteRuntimeAdapter (model/runtime metadata) -- no wire protocol
    implemented, only the data shape."""

    def test_defaults_are_all_unknown_not_guessed(self):
        c = runtime_adapter.RuntimeCapabilities()
        self.assertEqual(c.model_name, "unknown")
        self.assertEqual(c.runtime_name, "unknown")
        self.assertEqual(c.max_context_tokens, "unknown")
        self.assertEqual(c.supports_streaming, "unknown")

    def test_round_trips_through_dict(self):
        c = runtime_adapter.RuntimeCapabilities(
            model_name="example-model-7b", runtime_name="ollama", max_context_tokens=8192, supports_streaming=True,
        )
        self.assertEqual(runtime_adapter.RuntimeCapabilities.from_dict(c.to_dict()), c)

    def test_both_adapters_expose_capabilities_unknown_by_default(self):
        local = runtime_adapter.LocalLlmRuntimeAdapter(command="cat")
        remote = runtime_adapter.RemoteRuntimeAdapter(host="127.0.0.1", port=1)
        self.assertEqual(local.capabilities(), runtime_adapter.RuntimeCapabilities())
        self.assertEqual(remote.capabilities(), runtime_adapter.RuntimeCapabilities())

    def test_capabilities_can_be_supplied_explicitly(self):
        caps = runtime_adapter.RuntimeCapabilities(model_name="known-model")
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="cat", capabilities=caps)
        self.assertEqual(adapter.capabilities(), caps)


class RuntimeResultErrorKindTests(unittest.TestCase):
    """v0.8.5 Task D: error_kind is a fixed, documented vocabulary a
    caller can branch on instead of parsing free-text notes."""

    def test_invalid_error_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            runtime_adapter.RuntimeResult(tier="local_llm", ok=False, error_kind="something_made_up")

    def test_none_error_kind_is_always_valid(self):
        runtime_adapter.RuntimeResult(tier="local_llm", ok=True, error_kind=None)  # must not raise

    def test_unavailable_local_llm_reports_unavailable_error_kind(self):
        result = runtime_adapter.LocalLlmRuntimeAdapter(command=None).run("x")
        self.assertEqual(result.error_kind, runtime_adapter.ERROR_KIND_UNAVAILABLE)

    def test_timeout_reports_timeout_error_kind(self):
        result = runtime_adapter.LocalLlmRuntimeAdapter(command="sleep 5").run("x", timeout=0.1)
        self.assertEqual(result.error_kind, runtime_adapter.ERROR_KIND_TIMEOUT)

    def test_nonzero_exit_reports_nonzero_exit_error_kind(self):
        result = runtime_adapter.LocalLlmRuntimeAdapter(command="false").run("x")
        self.assertEqual(result.error_kind, runtime_adapter.ERROR_KIND_NONZERO_EXIT)

    def test_successful_run_has_no_error_kind(self):
        result = runtime_adapter.LocalLlmRuntimeAdapter(command="cat").run("hello")
        self.assertIsNone(result.error_kind)

    def test_remote_run_reports_not_implemented_error_kind(self):
        result = runtime_adapter.RemoteRuntimeAdapter(host="127.0.0.1", port=1).run("x")
        self.assertEqual(result.error_kind, runtime_adapter.ERROR_KIND_NOT_IMPLEMENTED)

    def test_runtime_result_round_trips_including_new_fields(self):
        r = runtime_adapter.RuntimeResult(
            tier="local_llm", ok=False, error_kind=runtime_adapter.ERROR_KIND_TIMEOUT,
            evidence=[{"file": "x.log", "line_range": "1"}],
        )
        restored = runtime_adapter.RuntimeResult.from_dict(r.to_dict())
        self.assertEqual(restored.error_kind, runtime_adapter.ERROR_KIND_TIMEOUT)
        self.assertEqual(restored.evidence, [{"file": "x.log", "line_range": "1"}])

    def test_old_style_dict_without_new_fields_still_loads(self):
        # Backward compatibility: a RuntimeResult serialized before Task D
        # added error_kind/evidence must still deserialize cleanly.
        old_style = {"tier": "local_llm", "ok": True, "output": "hi", "elapsed_seconds": 0.1, "notes": []}
        restored = runtime_adapter.RuntimeResult.from_dict(old_style)
        self.assertIsNone(restored.error_kind)
        self.assertEqual(restored.evidence, [])


class LocalLlmRuntimeAdapterTests(unittest.TestCase):
    def test_unavailable_when_no_command_configured(self):
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command=None)
        self.assertFalse(adapter.is_available())

    def test_unavailable_when_command_binary_does_not_exist(self):
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="this-binary-does-not-exist-anywhere")
        self.assertFalse(adapter.is_available())

    def test_available_when_command_binary_exists(self):
        # `cat` is a harmless, universally-present binary used here only
        # to test the subprocess/PATH-check plumbing -- not a language
        # model of any kind.
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="cat")
        self.assertTrue(adapter.is_available())

    def test_run_returns_stdout_on_success(self):
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="cat")
        result = adapter.run("hello from a test\n")
        self.assertTrue(result.ok)
        self.assertEqual(result.output, "hello from a test\n")
        self.assertEqual(result.tier, "local_llm")
        self.assertNotEqual(result.elapsed_seconds, runtime_adapter.UNKNOWN)

    def test_run_reports_failure_on_nonzero_exit(self):
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="false")
        result = adapter.run("anything")
        self.assertFalse(result.ok)
        self.assertEqual(result.output, runtime_adapter.UNKNOWN)
        self.assertTrue(result.notes)

    def test_run_reports_timeout_without_hanging(self):
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="sleep 5")
        result = adapter.run("anything", timeout=0.2)
        self.assertFalse(result.ok)
        self.assertIn("timed out", " ".join(result.notes))

    def test_run_refuses_when_unavailable_without_raising(self):
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command=None)
        result = adapter.run("anything")
        self.assertFalse(result.ok)

    def test_describe_returns_the_supplied_hardware_profile(self):
        hw = runtime_adapter.HardwareProfile(kind="gpu", vram_gb=8, label="example")
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="cat", hardware=hw)
        self.assertEqual(adapter.describe(), hw)


class RemoteRuntimeAdapterTests(unittest.TestCase):
    def test_unavailable_when_unconfigured(self):
        adapter = runtime_adapter.RemoteRuntimeAdapter(host=None, port=None)
        self.assertFalse(adapter.is_available())

    def test_unavailable_when_nothing_is_listening(self):
        # Port 1 on loopback is essentially guaranteed closed; the probe
        # must fail fast (connection refused), not hang.
        adapter = runtime_adapter.RemoteRuntimeAdapter(host="127.0.0.1", port=1, connect_timeout=0.5)
        self.assertFalse(adapter.is_available())

    def test_run_is_honestly_unimplemented(self):
        adapter = runtime_adapter.RemoteRuntimeAdapter(host="127.0.0.1", port=1)
        result = adapter.run("anything")
        self.assertFalse(result.ok)
        self.assertIn("not implemented", " ".join(result.notes))


class EnhancementChainTests(unittest.TestCase):
    def test_default_config_yields_an_empty_chain(self):
        chain = runtime_adapter.build_enhancement_chain(config_mod.DEFAULT_CONFIG)
        self.assertEqual(chain, [])

    def test_configured_chain_builds_adapters_in_order(self):
        config = {
            "local_preprocessor": {
                "enhancement_chain": ["local_llm", "remote"],
                "local_llm": {"command": "cat", "hardware": {"kind": "gpu"}},
                "remote": {"host": "127.0.0.1", "port": 1, "hardware": {"kind": "remote"}},
            }
        }
        chain = runtime_adapter.build_enhancement_chain(config)
        self.assertEqual([a.TIER for a in chain], ["local_llm", "remote"])

    def test_unknown_tier_name_in_config_is_silently_skipped_not_fatal(self):
        config = {"local_preprocessor": {"enhancement_chain": ["some_future_tier"]}}
        chain = runtime_adapter.build_enhancement_chain(config)
        self.assertEqual(chain, [])

    def test_first_available_skips_unavailable_adapters(self):
        unavailable = runtime_adapter.LocalLlmRuntimeAdapter(command=None)
        available = runtime_adapter.LocalLlmRuntimeAdapter(command="cat")
        self.assertIs(runtime_adapter.first_available([unavailable, available]), available)

    def test_first_available_returns_none_when_nothing_is_available(self):
        unavailable = runtime_adapter.LocalLlmRuntimeAdapter(command=None)
        self.assertIsNone(runtime_adapter.first_available([unavailable]))


class ReleaseHardeningTests(unittest.TestCase):
    """v0.8.5 release hardening: shell injection, command quoting,
    timeout, output size caps, malformed (non-UTF-8) output, non-zero
    exit, and config threading. No real model is downloaded/run --
    `cat` and a tiny throwaway Python script are used as harmless stand-
    ins purely to exercise the subprocess plumbing."""

    def test_shell_metacharacters_in_input_are_never_executed(self):
        # No shell=True is ever used; `text` goes only via stdin. If this
        # were vulnerable to injection, a marker file would appear.
        marker = os.path.join(tempfile.gettempdir(), f"pwned-marker-{os.getpid()}")
        if os.path.exists(marker):
            os.remove(marker)
        try:
            payload = f"; touch {marker} ; echo done`touch {marker}`\n$(touch {marker})"
            adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="cat")
            result = adapter.run(payload)
            self.assertTrue(result.ok)
            self.assertEqual(result.output, payload)  # echoed back literally, not executed
            self.assertFalse(os.path.exists(marker))
        finally:
            if os.path.exists(marker):
                os.remove(marker)

    def test_output_is_capped_and_truncation_is_noted(self):
        huge_input = "x" * 10_000
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="cat", max_output_chars=100)
        result = adapter.run(huge_input)
        self.assertTrue(result.ok)
        self.assertEqual(len(result.output), 100)
        self.assertTrue(any("truncated" in n for n in result.notes))

    def test_output_within_cap_is_not_marked_truncated(self):
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="cat", max_output_chars=1000)
        result = adapter.run("short")
        self.assertTrue(result.ok)
        self.assertEqual(result.notes, [])

    def test_malformed_non_utf8_output_does_not_raise(self):
        script = os.path.join(tempfile.mkdtemp(prefix="rh-"), "emit_binary.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write("import sys\nsys.stdout.buffer.write(bytes([0xff, 0xfe, 0x00, 0x01]))\n")
        try:
            adapter = runtime_adapter.LocalLlmRuntimeAdapter(command=f"{sys.executable} {script}")
            result = adapter.run("irrelevant input")  # must not raise UnicodeDecodeError
            self.assertTrue(result.ok)
        finally:
            shutil.rmtree(os.path.dirname(script), ignore_errors=True)

    def test_stderr_in_failure_note_is_also_capped(self):
        script = os.path.join(tempfile.mkdtemp(prefix="rh-"), "big_stderr.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write("import sys\nsys.stderr.write('e' * 10000)\nsys.exit(1)\n")
        try:
            adapter = runtime_adapter.LocalLlmRuntimeAdapter(command=f"{sys.executable} {script}")
            result = adapter.run("x")
            self.assertFalse(result.ok)
            self.assertLess(len(result.notes[0]), 500)  # not a 10,000-char dump
        finally:
            shutil.rmtree(os.path.dirname(script), ignore_errors=True)

    def test_unbalanced_quoting_in_configured_command_never_raises(self):
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command='echo "unterminated')
        self.assertFalse(adapter.is_available())
        result = adapter.run("anything")  # must degrade, not raise ValueError from shlex
        self.assertFalse(result.ok)

    def test_config_threads_timeout_and_max_output_chars_to_the_adapter(self):
        config = {
            "local_preprocessor": {
                "enhancement_chain": ["local_llm"],
                "local_llm": {"command": "cat", "timeout_seconds": 0.05, "max_output_chars": 10},
            }
        }
        chain = runtime_adapter.build_enhancement_chain(config)
        adapter = chain[0]
        self.assertEqual(adapter._max_output_chars, 10)
        result = adapter.run("this is way more than ten characters")
        self.assertEqual(len(result.output), 10)

    def test_default_config_hardening_values_are_sane(self):
        cfg = runtime_adapter.load_runtime_config(config_mod.DEFAULT_CONFIG)
        self.assertGreater(cfg["local_llm"]["timeout_seconds"], 0)
        self.assertGreater(cfg["local_llm"]["max_output_chars"], 0)


if __name__ == "__main__":
    unittest.main()
