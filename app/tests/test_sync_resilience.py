import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException


ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, str(ROOT))
from routers import state


class SyncResilienceSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.viewer = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        cls.operator = (ROOT / "static" / "operator.html").read_text(encoding="utf-8")
        cls.state_router = (ROOT / "routers" / "state.py").read_text(encoding="utf-8")

    def test_sync_health_is_time_based_and_has_bounded_backoff(self):
        for page in (self.viewer, self.operator):
            self.assertIn("SYNC_LOST_AFTER_MS = 15000", page)
            self.assertIn("STATE_REQUEST_TIMEOUT_MS = 8000", page)
            self.assertIn("STATE_RETRY_MAX_MS = 10000", page)
            self.assertIn("Date.now() - lastKnownActivity >= SYNC_LOST_AFTER_MS", page)
            self.assertIn("Math.min(STATE_RETRY_MAX_MS", page)

    def test_reconnect_uses_authoritative_state_and_cancels_active_refreshes(self):
        self.assertIn("reconcileAuthoritativeViewerState(state)", self.viewer)
        self.assertIn('loadPersonDetail(nextSelectedPersonId, { publishState: false, controller: statePollController, authority: "director" })', self.viewer)
        self.assertIn('loadOverview(searchInput.value, { skipAuto: true, publishState: false, controller: statePollController })', self.viewer)
        self.assertIn("stateMatchesEffectiveRaceDay(state, effectiveRaceDay)", self.viewer)
        self.assertIn("needsAuthoritativeReconcile = true", self.viewer)
        self.assertIn("currentMutation", self.viewer)
        self.assertIn("controller: statePollController", self.viewer)
        self.assertIn("applyOperatorHighlight(state)", self.viewer)

    def test_viewer_keeps_selection_priority_and_follower_timeout(self):
        self.assertIn(".card.selected-person.follower-selected", self.viewer)
        self.assertIn(".card.operator-highlight.follower-selected", self.viewer)
        self.assertIn("}, 30000);", self.viewer)
        self.assertIn("clearFollowerSelection({ restoreDirector: true })", self.viewer)
        self.assertIn("renderQuickLookLoading(personId)", self.viewer)
        self.assertIn("renderQuickLookFailure(personId)", self.viewer)

    def test_auto_transition_uses_its_own_control_capability(self):
        auto = self.viewer[self.viewer.index("async function maybeAutoSelectRace"):self.viewer.index("async function loadPersonDetail")]
        self.assertNotIn("directorState.is_director", auto)
        self.assertIn("auto_transition: true", self.viewer)
        self.assertIn("auto_mutation_id", self.viewer)
        self.assertIn("X-Auto-Control", self.viewer)
        self.assertIn("Valid Auto Control is required for automatic race transitions.", self.state_router)
        self.assertIn("auto_control_token", self.state_router)

    def test_state_router_exposes_per_region_revision_and_response_time(self):
        self.assertIn("_state_revisions: dict[str, int] = {}", self.state_router)
        self.assertIn('"revision": _revision_for(region)', self.state_router)
        self.assertIn('"runtime_id": _state_runtime_id', self.state_router)
        self.assertIn('"server_time": datetime.now(timezone.utc).isoformat()', self.state_router)
        self.assertIn("_state_revisions[region] = _revision_for(region) + 1", self.state_router)
        self.assertNotIn("_state_revision =", self.state_router)


class StateRouterBehaviourTest(unittest.TestCase):
    def setUp(self):
        state._states.clear()
        state._state_revisions.clear()
        state._director_failures.clear()
        state._director_cooldowns.clear()
        self.context_refresh = patch.object(state, "_refresh_selection_context")
        self.context_refresh.start()
        self.addCleanup(self.context_refresh.stop)

    def take(self, region="Northern"):
        with patch.object(state, "_region", return_value=region), patch("routers.state.director_pin_matches", return_value=True):
            return state.take_director_control(state.DirectorTakeControl(pin="1234", client_id="resilience"))["director_control_token"]

    def update(self, payload, token=None, region="Northern"):
        with patch.object(state, "_region", return_value=region):
            return state.update_viewer_state(state.ViewerStateUpdate(**payload), token)

    def test_explicit_null_clears_stale_race_when_entering_pre_mode(self):
        token = self.take()
        self.update({"selected_race_id": 42, "pre_mode": False, "mutation_id": 1}, token)
        result = self.update({"selected_race_id": None, "pre_mode": True, "mutation_id": 2}, token)
        self.assertIsNone(result["selected_race_id"])
        self.assertTrue(result["pre_mode"])
        self.assertEqual(result["revision"], 3)

    def test_stale_director_write_is_rejected_without_overwriting_newer_state(self):
        token = self.take()
        self.update({"selected_person_id": 12, "mutation_id": 2}, token)
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_person_id": 11, "mutation_id": 1}, token)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(state._state_for("Northern")["selected_person_id"], 12)

    def test_process_revision_reset_still_returns_current_authoritative_state(self):
        state._states["Northern"] = {**state._blank_state(), "selected_person_id": 7}
        state._state_revisions["Northern"] = 1
        with patch.object(state, "_region", return_value="Northern"):
            result = state.get_viewer_state()
        self.assertEqual(result["revision"], 1)
        self.assertEqual(result["selected_person_id"], 7)
        self.assertEqual(result["runtime_id"], state._state_runtime_id)
        self.assertIn("server_time", result)


if __name__ == "__main__":
    unittest.main()
