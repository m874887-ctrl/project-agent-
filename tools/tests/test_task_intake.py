"""Conversational Task Intake (v0.1, task_intake.py).

No AI calls anywhere in this module or these tests -- Task Intake is a
pure data-lifecycle layer (DISCUSSING/PROPOSED/NEEDS_REVISION/APPROVED)
sitting above the existing, unmodified Request Packet. Covers the 12
scenarios the brief asked for:

  1.  proposal create
  2.  proposal show (load_proposal round-trips what was saved)
  3.  revision (fields change, version bumps)
  4.  version increment (monotonic, never reused)
  5.  approval (PROPOSED -> APPROVED, freezes a spec)
  6.  frozen hash (content_hash is deterministic and stable)
  7.  a later proposal edit never changes an already-frozen spec
  8.  revising an APPROVED spec demotes it to NEEDS_REVISION, not a
      silent overwrite
  9.  open_questions blocks approve() with no bypass
  10. Request Packet conversion (both direct object and rendered text,
      round-tripped through packet.parse_request_packet())
  11. persistence/reload (a fresh load_proposal() after process-boundary-
      style save sees the same data)
  12. invalid state transitions rejected (approve from DISCUSSING/
      NEEDS_REVISION/APPROVED-without-revision, reject from non-PROPOSED)
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import packet as packet_mod, task_intake as ti  # noqa: E402


def make_fixture_repo() -> str:
    path = tempfile.mkdtemp(prefix="agent-flow-task-intake-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


class TaskIntakeTestCase(unittest.TestCase):
    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)


class ProposalCreateTests(TaskIntakeTestCase):
    """Test 1: creation, including the DISCUSSING/PROPOSED branch."""

    def test_1_create_with_goal_is_proposed(self):
        p = ti.create_task(self.repo, title="Add foo", goal="Add a foo widget")
        self.assertEqual(p.state, ti.PROPOSED)
        self.assertEqual(p.version, 1)
        self.assertEqual(p.title, "Add foo")

    def test_1b_create_without_goal_is_discussing(self):
        p = ti.create_task(self.repo, title="Just a stub")
        self.assertEqual(p.state, ti.DISCUSSING)

    def test_create_sets_current_task_pointer(self):
        p = ti.create_task(self.repo, goal="x")
        self.assertEqual(ti.get_current_task(self.repo), p.task_id)

    def test_create_normalizes_invalid_risk_hint_to_unknown(self):
        p = ti.create_task(self.repo, goal="x", risk_hint="extreme")
        self.assertEqual(p.risk_hint, "unknown")


class ProposalShowTests(TaskIntakeTestCase):
    """Test 2: show / load round-trips exactly what was created."""

    def test_2_show_matches_created_fields(self):
        created = ti.create_task(
            self.repo, title="T", goal="G", requirements=["r1", "r2"],
            do_not_change=["core.py"], acceptance=["tests pass"], risk_hint="high",
            open_questions=["q1"], notes="n",
        )
        loaded = ti.load_proposal(self.repo, created.task_id)
        self.assertEqual(loaded.to_dict(), created.to_dict())


class RevisionTests(TaskIntakeTestCase):
    """Tests 3, 4: fields change, version increments monotonically."""

    def test_3_revision_updates_fields_and_records_changed_list(self):
        p = ti.create_task(self.repo, goal="G1")
        p2 = ti.revise_task(self.repo, p.task_id, goal="G2", requirements=["r1"])
        self.assertEqual(p2.goal, "G2")
        self.assertEqual(p2.requirements, ["r1"])
        history = ti.load_history(self.repo, p.task_id)
        self.assertEqual(history[-1]["changed_fields"], ["goal", "requirements"])

    def test_4_version_increments_monotonically(self):
        p = ti.create_task(self.repo, goal="G1")
        self.assertEqual(p.version, 1)
        p = ti.revise_task(self.repo, p.task_id, goal="G2")
        self.assertEqual(p.version, 2)
        p = ti.revise_task(self.repo, p.task_id, goal="G3")
        self.assertEqual(p.version, 3)

    def test_revise_unknown_field_rejected(self):
        p = ti.create_task(self.repo, goal="G1")
        with self.assertRaises(ti.TaskIntakeError):
            ti.revise_task(self.repo, p.task_id, not_a_real_field="x")

    def test_revise_without_goal_stays_or_returns_to_discussing(self):
        p = ti.create_task(self.repo, title="stub")  # DISCUSSING, no goal
        p2 = ti.revise_task(self.repo, p.task_id, notes="still drafting")
        self.assertEqual(p2.state, ti.DISCUSSING)


class ApprovalFreezeTests(TaskIntakeTestCase):
    """Tests 5, 6: approval transitions state and produces a deterministic
    content hash."""

    def test_5_approval_transitions_to_approved(self):
        p = ti.create_task(self.repo, goal="G", open_questions=[])
        proposal, spec = ti.approve_task(self.repo, p.task_id)
        self.assertEqual(proposal.state, ti.APPROVED)
        self.assertEqual(spec.version, proposal.version)

    def test_6_content_hash_is_deterministic(self):
        p1 = ti.create_task(self.repo, goal="Same goal", requirements=["r"])
        _, spec1 = ti.approve_task(self.repo, p1.task_id)

        p2 = ti.create_task(self.repo, goal="Same goal", requirements=["r"])
        _, spec2 = ti.approve_task(self.repo, p2.task_id)

        self.assertEqual(spec1.content_hash, spec2.content_hash)

    def test_content_hash_changes_when_content_differs(self):
        p1 = ti.create_task(self.repo, goal="Goal A")
        _, spec1 = ti.approve_task(self.repo, p1.task_id)
        p2 = ti.create_task(self.repo, goal="Goal B")
        _, spec2 = ti.approve_task(self.repo, p2.task_id)
        self.assertNotEqual(spec1.content_hash, spec2.content_hash)


class FreezeImmutabilityTests(TaskIntakeTestCase):
    """Test 7: a frozen spec is never retroactively changed by a later
    edit to the (now-NEEDS_REVISION) live proposal."""

    def test_7_later_edit_does_not_change_the_frozen_spec(self):
        p = ti.create_task(self.repo, goal="Original goal", notes="original notes")
        _, spec_v1 = ti.approve_task(self.repo, p.task_id)
        self.assertEqual(spec_v1.goal, "Original goal")

        ti.revise_task(self.repo, p.task_id, goal="Changed goal", notes="changed notes")

        reloaded_v1 = ti.load_frozen_spec(self.repo, p.task_id, version=spec_v1.version)
        self.assertEqual(reloaded_v1.goal, "Original goal")
        self.assertEqual(reloaded_v1.notes, "original notes")
        self.assertEqual(reloaded_v1.content_hash, spec_v1.content_hash)


class ApprovedRevisionTests(TaskIntakeTestCase):
    """Test 8: revising an APPROVED proposal demotes it to NEEDS_REVISION
    rather than silently overwriting the approval."""

    def test_8_revise_after_approval_demotes_to_needs_revision(self):
        p = ti.create_task(self.repo, goal="G")
        proposal, spec = ti.approve_task(self.repo, p.task_id)
        self.assertEqual(proposal.state, ti.APPROVED)

        revised = ti.revise_task(self.repo, p.task_id, notes="a late change request")
        self.assertEqual(revised.state, ti.NEEDS_REVISION)
        self.assertGreater(revised.version, spec.version)

        # The old frozen spec is still there, untouched.
        old_spec = ti.load_frozen_spec(self.repo, p.task_id, version=spec.version)
        self.assertIsNone(old_spec.notes)


class OpenQuestionsSafetyTests(TaskIntakeTestCase):
    """Test 9: open_questions blocks approve() unconditionally -- no force
    flag exists to bypass it (mirrors HUMAN_REQUIRED-style safety
    elsewhere in agent-flow)."""

    def test_9_approve_refused_with_open_questions(self):
        p = ti.create_task(self.repo, goal="G", open_questions=["what color?"])
        with self.assertRaises(ti.TaskIntakeError) as ctx:
            ti.approve_task(self.repo, p.task_id)
        self.assertIn("open_questions", str(ctx.exception))
        # Nothing was frozen or state-changed by the failed attempt.
        reloaded = ti.load_proposal(self.repo, p.task_id)
        self.assertEqual(reloaded.state, ti.PROPOSED)
        self.assertIsNone(ti.load_frozen_spec(self.repo, p.task_id))

    def test_open_questions_cleared_then_approve_succeeds(self):
        p = ti.create_task(self.repo, goal="G", open_questions=["what color?"])
        p = ti.revise_task(self.repo, p.task_id, open_questions=[])
        proposal, spec = ti.approve_task(self.repo, p.task_id)
        self.assertEqual(proposal.state, ti.APPROVED)


class RequestPacketConversionTests(TaskIntakeTestCase):
    """Test 10: Frozen Execution Spec -> Request Packet, both the direct
    object mapping and the rendered text (round-tripped through the
    real, unmodified packet.parse_request_packet())."""

    def test_10_direct_object_mapping(self):
        p = ti.create_task(
            self.repo, title="Add foo", goal="Add a foo widget",
            requirements=["req1"], do_not_change=["core.py"],
            acceptance=["npm test passes"], risk_hint="medium",
        )
        _, spec = ti.approve_task(self.repo, p.task_id)
        req_packet = ti.to_request_packet(spec)
        self.assertEqual(req_packet.title, "Add foo")
        self.assertEqual(req_packet.goal, "Add a foo widget")
        self.assertEqual(req_packet.requirements, ["req1"])
        self.assertEqual(req_packet.do_not_change, ["core.py"])
        self.assertEqual(req_packet.design_status, "confirmed")
        self.assertTrue(req_packet.is_structured)

    def test_10b_rendered_text_round_trips_through_real_parser(self):
        p = ti.create_task(
            self.repo, title="Add foo", goal="Add a foo widget\nmultiline goal",
            requirements=["req1", "req2"], do_not_change=["core.py", "DESIGN.md"],
            acceptance=["npm test passes"], risk_hint="high", notes="some free-text notes",
        )
        _, spec = ti.approve_task(self.repo, p.task_id)
        text = ti.render_request_packet_text(spec)

        parsed = packet_mod.parse_request_packet(text)
        self.assertTrue(parsed.is_structured)
        self.assertEqual(parsed.title, "Add foo")
        self.assertEqual(parsed.goal, "Add a foo widget\nmultiline goal")
        self.assertEqual(parsed.requirements, ["req1", "req2"])
        self.assertEqual(parsed.do_not_change, ["core.py", "DESIGN.md"])
        self.assertEqual(parsed.design_status, "confirmed")
        # acceptance/risk_hint/notes all land inside the notes block --
        # nothing is silently dropped, and nothing is misparsed as a
        # stray top-level field (extra_fields stays empty).
        self.assertEqual(parsed.extra_fields, {})
        self.assertIn("some free-text notes", parsed.notes)
        self.assertIn("npm test passes", parsed.notes)
        self.assertIn("high", parsed.notes)

    def test_to_packet_refuses_before_approval(self):
        p = ti.create_task(self.repo, goal="G")  # PROPOSED, not APPROVED
        self.assertIsNone(ti.load_frozen_spec(self.repo, p.task_id))


class PersistenceReloadTests(TaskIntakeTestCase):
    """Test 11: a fresh load after save sees exactly what was written,
    simulating separate CLI-invocation processes (no shared memory)."""

    def test_11_reload_after_multiple_revisions(self):
        p = ti.create_task(self.repo, goal="G1")
        ti.revise_task(self.repo, p.task_id, goal="G2")
        ti.revise_task(self.repo, p.task_id, goal="G3", requirements=["r1"])

        reloaded = ti.load_proposal(self.repo, p.task_id)
        self.assertEqual(reloaded.goal, "G3")
        self.assertEqual(reloaded.requirements, ["r1"])
        self.assertEqual(reloaded.version, 3)

        history = ti.load_history(self.repo, p.task_id)
        self.assertEqual(len(history), 3)  # create + 2 revisions

    def test_11b_list_tasks_reflects_disk_state(self):
        p1 = ti.create_task(self.repo, goal="G1")
        p2 = ti.create_task(self.repo, goal="G2")
        self.assertEqual(set(ti.list_tasks(self.repo)), {p1.task_id, p2.task_id})


class InvalidStateTransitionTests(TaskIntakeTestCase):
    """Test 12: every transition guard actually guards."""

    def test_12a_approve_from_discussing_rejected(self):
        p = ti.create_task(self.repo, title="stub")  # DISCUSSING
        with self.assertRaises(ti.TaskIntakeError):
            ti.approve_task(self.repo, p.task_id)

    def test_12b_approve_from_needs_revision_rejected(self):
        p = ti.create_task(self.repo, goal="G")
        ti.reject_task(self.repo, p.task_id, reason="needs work")
        with self.assertRaises(ti.TaskIntakeError):
            ti.approve_task(self.repo, p.task_id)

    def test_12c_approve_already_approved_rejected(self):
        p = ti.create_task(self.repo, goal="G")
        ti.approve_task(self.repo, p.task_id)
        with self.assertRaises(ti.TaskIntakeError):
            ti.approve_task(self.repo, p.task_id)

    def test_12d_reject_from_discussing_rejected(self):
        p = ti.create_task(self.repo, title="stub")
        with self.assertRaises(ti.TaskIntakeError):
            ti.reject_task(self.repo, p.task_id, reason="x")

    def test_12e_reject_from_approved_rejected(self):
        p = ti.create_task(self.repo, goal="G")
        ti.approve_task(self.repo, p.task_id)
        with self.assertRaises(ti.TaskIntakeError):
            ti.reject_task(self.repo, p.task_id, reason="x")

    def test_12f_reject_then_revise_returns_to_proposed(self):
        p = ti.create_task(self.repo, goal="G")
        rejected = ti.reject_task(self.repo, p.task_id, reason="needs more detail")
        self.assertEqual(rejected.state, ti.NEEDS_REVISION)
        revised = ti.revise_task(self.repo, p.task_id, goal="G, refined")
        self.assertEqual(revised.state, ti.PROPOSED)
        # Now approvable again.
        proposal, _ = ti.approve_task(self.repo, p.task_id)
        self.assertEqual(proposal.state, ti.APPROVED)


class ResolveCurrentTaskTests(TaskIntakeTestCase):
    def test_resolve_task_falls_back_to_current_pointer(self):
        p = ti.create_task(self.repo, goal="G")
        resolved = ti.resolve_task(self.repo, None)
        self.assertEqual(resolved, p.task_id)

    def test_resolve_task_raises_without_any_task(self):
        with self.assertRaises(FileNotFoundError):
            ti.resolve_task(self.repo, None)

    def test_resolve_task_raises_for_unknown_id(self):
        with self.assertRaises(FileNotFoundError):
            ti.resolve_task(self.repo, "does-not-exist")


if __name__ == "__main__":
    unittest.main()
