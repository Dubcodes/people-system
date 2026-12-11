import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, str(__file__).rsplit("\\tests\\", 1)[0])
from routers import state
from services.auth_service import director_pin_matches


class DirectorSelectionStateTest(unittest.TestCase):
    def setUp(self):
        state._states.clear()
        state._state_revisions.clear()
        state._director_failures.clear()
        state._director_cooldowns.clear()
        self.mutation_id = 0
        self.context_refresh = patch.object(state, "_refresh_selection_context")
        self.context_refresh.start()
        self.addCleanup(self.context_refresh.stop)

    def take_response(self, region="Northern", client_id="viewer-a"):
        with patch.object(state, "_region", return_value=region), patch("routers.state.director_pin_matches", return_value=True):
            return state.take_director_control(state.DirectorTakeControl(pin="1234", client_id=client_id))

    def take(self, region="Northern", client_id="viewer-a"):
        return self.take_response(region, client_id)["director_control_token"]

    def update(self, payload, token=None, auto_token=None, region="Northern"):
        if not payload.get("auto_transition") and "viewer_highlight_person_id" not in payload and "clear_viewer_highlight" not in payload:
            self.mutation_id += 1
            payload.setdefault("mutation_id", self.mutation_id)
        with patch.object(state, "_region", return_value=region):
            return state.update_viewer_state(state.ViewerStateUpdate(**payload), token, auto_token)

    def test_r4_a_then_r5_b_is_one_atomic_primary_selection_then_clear(self):
        token = self.take()
        self.update({"selected_race_id": 4, "pre_mode": False, "race_date": "2026-11-05", "selected_person_id": 101}, token)
        self.update({"clear_selection_context": True, "selected_race_id": 5, "pre_mode": False}, token)
        current = state._state_for("Northern")
        self.assertEqual(current["selected_person_id"], 101)
        self.assertIsNone(current["selected_horse_id"])
        self.assertIsNone(current["selected_entity_type"])
        self.update({"clear_selected": True}, token)
        self.assertIsNone(state._state_for("Northern")["selected_person_id"])

    def test_rapid_a_then_b_cannot_restore_a(self):
        token = self.take()
        self.update({"selected_person_id": 2, "mutation_id": 2}, token)
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_person_id": 1, "mutation_id": 1}, token)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(state._state_for("Northern")["selected_person_id"], 2)

    def test_takeover_demotes_previous_director_and_is_region_isolated(self):
        first = self.take("Northern")
        second = self.take("Northern")
        self.assertFalse(state._is_director("Northern", first))
        self.assertTrue(state._is_director("Northern", second))
        central = self.take("Central")
        self.assertTrue(state._is_director("Central", central))
        self.assertTrue(state._is_director("Northern", second))

    def test_shared_primary_write_requires_director_token(self):
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_person_id": 7}, "not-a-director")
        self.assertEqual(error.exception.status_code, 403)

    def test_unauthenticated_auto_transition_is_rejected(self):
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_race_id": 7, "pre_mode": False, "auto_transition": True, "auto_mutation_id": 1})
        self.assertEqual(error.exception.status_code, 403)

    def test_invalid_auto_token_is_rejected(self):
        self.take_response()
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_race_id": 7, "pre_mode": False, "auto_transition": True, "auto_mutation_id": 1}, auto_token="not-an-auto-token")
        self.assertEqual(error.exception.status_code, 403)

    def test_valid_auto_token_changes_race_state(self):
        auto_token = self.take_response()["auto_control_token"]
        self.update({"selected_race_id": 7, "pre_mode": False, "auto_transition": True, "auto_mutation_id": 1}, auto_token=auto_token)
        self.assertEqual(state._state_for("Northern")["selected_race_id"], 7)

    def test_auto_token_remains_valid_after_director_lease_expiry(self):
        response = self.take_response()
        state._state_for("Northern")["director_lease_expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.update({"selected_race_id": 7, "pre_mode": False, "auto_transition": True, "auto_mutation_id": 1}, auto_token=response["auto_control_token"])
        self.assertEqual(state._state_for("Northern")["selected_race_id"], 7)

    def test_expired_director_token_cannot_mutate_manually(self):
        response = self.take_response()
        state._state_for("Northern")["director_lease_expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_person_id": 4}, response["director_control_token"])
        self.assertEqual(error.exception.status_code, 403)

    def test_auto_token_cannot_set_selected_person(self):
        auto_token = self.take_response()["auto_control_token"]
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_person_id": 4, "auto_transition": True, "auto_mutation_id": 1}, auto_token=auto_token)
        self.assertEqual(error.exception.status_code, 403)

    def test_auto_token_cannot_set_selected_entity_type(self):
        auto_token = self.take_response()["auto_control_token"]
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_entity_type": "horse", "auto_transition": True, "auto_mutation_id": 1}, auto_token=auto_token)
        self.assertEqual(error.exception.status_code, 403)

    def test_auto_token_cannot_set_selected_horse(self):
        auto_token = self.take_response()["auto_control_token"]
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_horse_id": 4, "auto_transition": True, "auto_mutation_id": 1}, auto_token=auto_token)
        self.assertEqual(error.exception.status_code, 403)

    def test_auto_token_cannot_clear_primary_person(self):
        response = self.take_response()
        self.update({"selected_person_id": 4}, response["director_control_token"])
        with self.assertRaises(HTTPException) as error:
            self.update({"clear_selected": True, "auto_transition": True, "auto_mutation_id": 1}, auto_token=response["auto_control_token"])
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(state._state_for("Northern")["selected_person_id"], 4)

    def test_auto_token_cannot_mutate_operator_highlight(self):
        auto_token = self.take_response()["auto_control_token"]
        with self.assertRaises(HTTPException) as error:
            self.update({"operator_highlight_person_id": 4, "auto_transition": True, "auto_mutation_id": 1}, auto_token=auto_token)
        self.assertEqual(error.exception.status_code, 403)

    def test_stale_auto_mutation_is_rejected(self):
        auto_token = self.take_response()["auto_control_token"]
        self.update({"selected_race_id": 7, "auto_transition": True, "auto_mutation_id": 10}, auto_token=auto_token)
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_race_id": 8, "auto_transition": True, "auto_mutation_id": 10}, auto_token=auto_token)
        self.assertEqual(error.exception.status_code, 409)

    def test_takeover_invalidates_previous_auto_token_and_new_token_works(self):
        first = self.take_response(client_id="viewer-a")
        second = self.take_response(client_id="viewer-b")
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_race_id": 7, "auto_transition": True, "auto_mutation_id": 1}, auto_token=first["auto_control_token"])
        self.assertEqual(error.exception.status_code, 403)
        self.update({"selected_race_id": 8, "auto_transition": True, "auto_mutation_id": 1}, auto_token=second["auto_control_token"])
        self.assertEqual(state._state_for("Northern")["selected_race_id"], 8)

    def test_auto_token_is_absent_from_viewer_state_response(self):
        response = self.take_response()
        with patch.object(state, "_region", return_value="Northern"):
            viewer_state = state.get_viewer_state()
        self.assertNotIn("auto_control_token", viewer_state)
        self.assertNotIn(response["auto_control_token"], repr(viewer_state))

    def test_follower_cannot_acquire_or_derive_auto_token(self):
        response = self.take_response()
        with patch.object(state, "_region", return_value="Northern"):
            follower_state = state.get_viewer_state()
        self.assertNotIn("auto_control_token", follower_state)
        self.assertNotIn(response["auto_control_token"], repr(follower_state))

    def test_runtime_reset_invalidates_auto_token(self):
        auto_token = self.take_response()["auto_control_token"]
        state._states.clear()
        with self.assertRaises(HTTPException) as error:
            self.update({"selected_race_id": 7, "auto_transition": True, "auto_mutation_id": 1}, auto_token=auto_token)
        self.assertEqual(error.exception.status_code, 403)

    def test_shared_viewer_blue_highlight_is_regional_latest_wins_and_expires(self):
        self.update({"viewer_highlight_person_id": 10})
        self.assertEqual(state._state_for("Northern")["viewer_highlight_person_id"], 10)
        self.update({"viewer_highlight_person_id": 11})
        self.assertEqual(state._state_for("Northern")["viewer_highlight_person_id"], 11)
        self.update({"viewer_highlight_person_id": 20}, region="Central")
        self.assertEqual(state._state_for("Central")["viewer_highlight_person_id"], 20)
        self.assertEqual(state._state_for("Northern")["viewer_highlight_person_id"], 11)
        state._state_for("Northern")["viewer_highlight_expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
        with patch.object(state, "_region", return_value="Northern"):
            self.assertIsNone(state.get_viewer_state()["viewer_highlight_person_id"])

    def test_viewer_blue_highlight_cannot_change_authoritative_state(self):
        forbidden = {
            "selected_person_id": 99, "selected_track": "Te Rapa", "selected_race_id": 6,
            "pre_mode": False, "race_date": "2026-12-11", "auto_transition": True,
            "selected_entity_type": "horse", "selected_horse_id": 3,
        }
        for field, value in forbidden.items():
            with self.assertRaises(HTTPException) as error:
                self.update({"viewer_highlight_person_id": 10, field: value})
            self.assertEqual(error.exception.status_code, 403, field)

    def test_viewer_blue_is_independent_of_primary_and_orange_state(self):
        token = self.take()
        self.update({"selected_person_id": 3}, token)
        self.update({"operator_highlight_person_id": 7})
        response = self.update({"viewer_highlight_person_id": 10})
        current = state._state_for("Northern")
        self.assertEqual(current["selected_person_id"], 3)
        self.assertEqual(current["operator_highlight_person_id"], 7)
        self.assertEqual(current["viewer_highlight_person_id"], 10)
        self.assertEqual(response["viewer_highlight_person_id"], 10)

    def test_selection_context_is_refreshed_privately(self):
        self.context_refresh.stop()
        context = {"horse": {"id": 88}, "race": {"id": 5}}
        with patch.object(state, "_refresh_selection_context", side_effect=lambda value: value.update(selection_context=context, selected_horse_id=88)) as refresh:
            token = self.take()
            response = self.update({"selected_person_id": 6, "selected_race_id": 5, "pre_mode": False}, token)
        self.assertEqual(state._state_for("Northern")["selection_context"], context)
        self.assertEqual(state._state_for("Northern")["selected_horse_id"], 88)
        self.assertNotIn("selection_context", response)
        refresh.assert_called_once()

    def test_failed_director_pin_is_rate_limited_and_default_is_1234(self):
        with patch("services.auth_service.get_setting_value_safe", return_value=None), patch.dict(os.environ, {}, clear=True):
            self.assertTrue(director_pin_matches("1234", "Northern"))
        with patch.object(state, "_region", return_value="Northern"), patch("routers.state.director_pin_matches", return_value=False):
            for _ in range(state.DIRECTOR_FAILURE_LIMIT - 1):
                with self.assertRaises(HTTPException) as error:
                    state.take_director_control(state.DirectorTakeControl(pin="0000", client_id="viewer-a"))
                self.assertEqual(error.exception.status_code, 401)
            with self.assertRaises(HTTPException) as error:
                state.take_director_control(state.DirectorTakeControl(pin="0000", client_id="viewer-a"))
            self.assertEqual(error.exception.status_code, 429)

    def test_director_override_replaces_default_pin(self):
        with patch("services.auth_service.get_setting_value_safe", side_effect=lambda key: "2468" if key == "director_control_pin:northern" else None), patch.dict(os.environ, {}, clear=True):
            self.assertTrue(director_pin_matches("2468", "Northern"))
            self.assertFalse(director_pin_matches("1234", "Northern"))

    def test_director_pin_limit_is_scoped_to_client_and_region(self):
        with patch.object(state, "_region", return_value="Northern"), patch("routers.state.director_pin_matches", return_value=False):
            for _ in range(state.DIRECTOR_FAILURE_LIMIT):
                with self.assertRaises(HTTPException):
                    state.take_director_control(state.DirectorTakeControl(pin="0000", client_id="viewer-a"))
            with self.assertRaises(HTTPException) as error:
                state.take_director_control(state.DirectorTakeControl(pin="0000", client_id="viewer-b"))
            self.assertEqual(error.exception.status_code, 401)


class ViewerDirectorSourceTest(unittest.TestCase):
    def test_viewer_contract_has_compact_control_colours_and_tooltip(self):
        source = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("DIRECTOR", source)
        self.assertIn("FOLLOWING", source)
        self.assertIn("follower-selected", source)
        self.assertIn("operator-highlight", source)
        self.assertIn("viewerHighlightPersonId", source)
        self.assertIn("publishViewerHighlight", source)
        self.assertIn(".card.operator-highlight.follower-selected { outline-color: #f08c00; }", source)
        self.assertIn(".card.selected-person.operator-highlight, .card.selected-person.follower-selected { outline-color: #2f9e44; }", source)
        self.assertIn("race-time-tooltip", source)
        self.assertIn("Time unavailable", source)
        self.assertIn("pointerenter", source)
        self.assertIn("2500", source)
        self.assertIn("selected_horse_id", source)
        self.assertIn("clear_selected: true", source)
        self.assertIn("clear_selection_context: true", source)
        self.assertIn("currentMutation", source)
        detail = source[source.index("async function loadPersonDetail"):source.index("function updateRoleButtons")]
        self.assertLess(detail.index("renderQuickLookLoading(personId)"), detail.index("fetchWithTimeout("))
        self.assertIn("if (requestId !== detailRequestId) return;", detail)
        self.assertIn("renderQuickLookFailure(personId)", detail)
        tooltip = source[source.index("const showRaceTime"):source.index("function renderHorseNumberStrip")]
        self.assertIn("raceTimeTimer = null;", tooltip)
        self.assertIn("if (raceTimeTimer) clearTimeout(raceTimeTimer);", tooltip)


if __name__ == "__main__":
    unittest.main()
