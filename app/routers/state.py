from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from database import SessionLocal
from services.auth_service import director_pin_matches
from services.region_service import default_region
from services.selection_context_service import build_selection_context
from services.system_settings_service import get_setting_value, set_setting_value

router = APIRouter(prefix="/api/viewer-state", tags=["viewer-state"])
SHOW_PEOPLE_WITHOUT_IMAGES_KEY = "viewer_show_people_without_images"
DIRECTOR_LEASE_SECONDS = 90
DIRECTOR_FAILURE_LIMIT = 5
DIRECTOR_FAILURE_WINDOW_SECONDS = 300
DIRECTOR_COOLDOWN_SECONDS = 300


class ViewerStateUpdate(BaseModel):
    selected_person_id: int | None = None
    selected_entity_type: str | None = None
    selected_horse_id: int | None = None
    operator_highlight_person_id: int | None = None
    viewer_highlight_person_id: int | None = None
    selected_track: str | None = None
    selected_race_id: int | None = None
    pre_mode: bool | None = None
    race_date: str | None = None
    clear_selected: bool = False
    clear_selection_context: bool = False
    clear_operator_highlight: bool = False
    clear_viewer_highlight: bool = False
    mutation_id: int | None = None
    auto_transition: bool = False
    auto_mutation_id: int | None = None


class DirectorTakeControl(BaseModel):
    pin: str
    client_id: str | None = None


class ViewerPreferencesUpdate(BaseModel):
    show_people_without_images: bool | None = None


def _blank_state() -> dict:
    return {"selected_person_id": None, "selected_entity_type": None, "selected_horse_id": None,
            "operator_highlight_person_id": None, "operator_highlight_expires_at": None,
            "viewer_highlight_person_id": None, "viewer_highlight_expires_at": None,
            "selected_track": None, "selected_race_id": None, "pre_mode": True, "race_date": None,
            "director_token": None, "director_lease_expires_at": None,
            "auto_control_token": None,
            "director_mutation_id": 0, "auto_mutation_id": 0,
            "selection_context": None}


_states: dict[str, dict] = {}
_state_revisions: dict[str, int] = {}
_director_failures: dict[tuple[str, str], list[datetime]] = {}
_director_cooldowns: dict[tuple[str, str], datetime] = {}
_state_runtime_id = uuid4().hex


def _region() -> str:
    return default_region()


def _state_for(region: str) -> dict:
    return _states.setdefault(region, _blank_state())


def _revision_for(region: str) -> int:
    return _state_revisions.setdefault(region, 0)


def _increment_revision(region: str) -> None:
    _state_revisions[region] = _revision_for(region) + 1


def _refresh_selection_context(state: dict) -> None:
    """Maintain private, derived race context; it is never returned by the API."""
    db = SessionLocal()
    try:
        context = build_selection_context(db, {**state, "revision": 0, "region": _region()})
    finally:
        db.close()
    state["selection_context"] = context
    horse = context.get("horse") if context else None
    if horse:
        state["selected_horse_id"] = horse["id"]
    elif state.get("selected_person_id"):
        state["selected_horse_id"] = None


def _prune(region: str) -> None:
    state, now = _state_for(region), datetime.now(timezone.utc)
    for key, value in _blank_state().items():
        state.setdefault(key, value)
    if state["operator_highlight_expires_at"] and now >= state["operator_highlight_expires_at"]:
        state["operator_highlight_person_id"] = None
        state["operator_highlight_expires_at"] = None
        _increment_revision(region)
    if state["viewer_highlight_expires_at"] and now >= state["viewer_highlight_expires_at"]:
        state["viewer_highlight_person_id"] = None
        state["viewer_highlight_expires_at"] = None
        _increment_revision(region)
    if state["director_lease_expires_at"] and now >= state["director_lease_expires_at"]:
        state["director_token"] = None
        state["director_lease_expires_at"] = None
        _increment_revision(region)


def _is_director(region: str, token: str | None, *, renew: bool = False) -> bool:
    _prune(region)
    state = _state_for(region)
    valid = bool(token and state["director_token"] and token == state["director_token"])
    if valid and renew:
        state["director_lease_expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=DIRECTOR_LEASE_SECONDS)
    return valid


def _has_auto_control(region: str, token: str | None) -> bool:
    """The Auto capability survives an interactive Director lease expiry.

    It is runtime-only and is replaced whenever control is taken, so a former
    controller cannot continue automatic progression after a takeover.
    """
    state = _state_for(region)
    return bool(token and state["auto_control_token"] and token == state["auto_control_token"])


def _serialise_state(region: str, token: str | None = None) -> dict:
    _prune(region)
    state = _state_for(region)
    for key, value in _blank_state().items():
        state.setdefault(key, value)
    is_director = _is_director(region, token, renew=True)
    payload = {key: value for key, value in state.items()
               if key not in {"operator_highlight_expires_at", "viewer_highlight_expires_at", "director_token", "director_lease_expires_at",
                              "auto_control_token", "director_mutation_id", "auto_mutation_id", "selection_context"}}
    payload.update({
        "region": region,
        "operator_highlight_expires_at": state["operator_highlight_expires_at"].isoformat() if state["operator_highlight_expires_at"] else None,
        "viewer_highlight_expires_at": state["viewer_highlight_expires_at"].isoformat() if state["viewer_highlight_expires_at"] else None,
        "director": {"active": bool(state["director_token"]), "is_director": is_director,
                     "lease_expires_at": state["director_lease_expires_at"].isoformat() if state["director_lease_expires_at"] else None,
                     "mutation_id": state["director_mutation_id"] if is_director else None},
        "revision": _revision_for(region), "runtime_id": _state_runtime_id,
        "server_time": datetime.now(timezone.utc).isoformat(),
    })
    return payload


def _setting_as_bool(value: str | None, default: bool = False) -> bool:
    return default if value is None else str(value).strip().lower() in {"1", "true", "yes", "on"}


def _viewer_preferences_payload(db) -> dict:
    return {"show_people_without_images": _setting_as_bool(get_setting_value(db, SHOW_PEOPLE_WITHOUT_IMAGES_KEY))}


@router.get("")
def get_viewer_state(x_director_control: str | None = Header(default=None)):
    return _serialise_state(_region(), x_director_control)


@router.post("/director/take-control")
def take_director_control(payload: DirectorTakeControl):
    region, now = _region(), datetime.now(timezone.utc)
    client_id = (payload.client_id or "anonymous").strip()[:128] or "anonymous"
    throttle_key = (region, client_id)
    cooldown = _director_cooldowns.get(throttle_key)
    if cooldown and now < cooldown:
        raise HTTPException(status_code=429, detail="Director Control is temporarily locked after repeated failed attempts.")
    failures = [item for item in _director_failures.get(throttle_key, []) if now - item < timedelta(seconds=DIRECTOR_FAILURE_WINDOW_SECONDS)]
    if not director_pin_matches(payload.pin, region):
        failures.append(now)
        _director_failures[throttle_key] = failures
        if len(failures) >= DIRECTOR_FAILURE_LIMIT:
            _director_cooldowns[throttle_key] = now + timedelta(seconds=DIRECTOR_COOLDOWN_SECONDS)
            _director_failures[throttle_key] = []
            raise HTTPException(status_code=429, detail="Director Control is temporarily locked after repeated failed attempts.")
        raise HTTPException(status_code=401, detail="Director Control PIN was not accepted.")
    _director_failures[throttle_key] = []
    _director_cooldowns.pop(throttle_key, None)
    state = _state_for(region)
    state["director_token"] = token_urlsafe(24)
    state["auto_control_token"] = token_urlsafe(24)
    state["director_lease_expires_at"] = now + timedelta(seconds=DIRECTOR_LEASE_SECONDS)
    state["director_mutation_id"] = 0
    state["auto_mutation_id"] = 0
    _increment_revision(region)
    return {
        "director_control_token": state["director_token"],
        "auto_control_token": state["auto_control_token"],
        "state": _serialise_state(region, state["director_token"]),
    }


@router.get("/preferences")
def get_viewer_preferences():
    db = SessionLocal()
    try:
        return _viewer_preferences_payload(db)
    finally:
        db.close()


@router.post("/preferences")
def update_viewer_preferences(payload: ViewerPreferencesUpdate):
    db = SessionLocal()
    try:
        if payload.show_people_without_images is not None:
            set_setting_value(db, SHOW_PEOPLE_WITHOUT_IMAGES_KEY, "true" if payload.show_people_without_images else "false")
        db.commit()
        return _viewer_preferences_payload(db)
    finally:
        db.close()


@router.post("")
def update_viewer_state(
    payload: ViewerStateUpdate,
    x_director_control: str | None = Header(default=None),
    x_auto_control: str | None = Header(default=None),
):
    region, state = _region(), _state_for(_region())
    for key, value in _blank_state().items():
        state.setdefault(key, value)
    fields_set = getattr(payload, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(payload, "__fields_set__", set())
    director_fields = {"selected_person_id", "selected_entity_type", "selected_horse_id", "selected_track", "selected_race_id", "pre_mode", "race_date"}
    viewer_highlight_fields = {"viewer_highlight_person_id", "clear_viewer_highlight"}
    changes_primary = payload.clear_selected or payload.clear_selection_context or bool(director_fields & set(fields_set))
    if payload.auto_transition:
        auto_fields = {"auto_transition", "auto_mutation_id", "selected_track", "selected_race_id", "pre_mode", "race_date", "clear_selection_context"}
        if not _has_auto_control(region, x_auto_control):
            raise HTTPException(status_code=403, detail="Valid Auto Control is required for automatic race transitions.")
        if set(fields_set) - auto_fields:
            raise HTTPException(status_code=403, detail="Automatic race transitions may only change the race context.")
        if payload.auto_mutation_id is None or payload.auto_mutation_id <= state["auto_mutation_id"]:
            raise HTTPException(status_code=409, detail="Stale automatic race transition ignored.")
        state["auto_mutation_id"] = payload.auto_mutation_id
    elif viewer_highlight_fields & set(fields_set):
        if set(fields_set) - viewer_highlight_fields:
            raise HTTPException(status_code=403, detail="Viewer highlights may only change the temporary blue highlight.")
    elif changes_primary:
        if not _is_director(region, x_director_control, renew=True):
            raise HTTPException(status_code=403, detail="Active Director Control is required to change shared race or primary selection.")
        if payload.mutation_id is None or payload.mutation_id <= state["director_mutation_id"]:
            raise HTTPException(status_code=409, detail="Stale Director mutation ignored.")
        state["director_mutation_id"] = payload.mutation_id
    before = {key: state[key] for key in _blank_state() if key not in {"director_token", "director_lease_expires_at"}}
    if payload.clear_selected:
        state["selected_person_id"] = state["selected_entity_type"] = state["selected_horse_id"] = None
    elif payload.clear_selection_context:
        state["selected_entity_type"] = state["selected_horse_id"] = None
    elif payload.selected_person_id is not None:
        state["selected_person_id"] = payload.selected_person_id
        state["selected_entity_type"] = payload.selected_entity_type or "person"
        state["selected_horse_id"] = payload.selected_horse_id
    if payload.clear_operator_highlight:
        state["operator_highlight_person_id"] = state["operator_highlight_expires_at"] = None
    elif payload.operator_highlight_person_id is not None:
        state["operator_highlight_person_id"] = payload.operator_highlight_person_id
        state["operator_highlight_expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=30)
    if payload.clear_viewer_highlight:
        state["viewer_highlight_person_id"] = state["viewer_highlight_expires_at"] = None
    elif payload.viewer_highlight_person_id is not None:
        state["viewer_highlight_person_id"] = payload.viewer_highlight_person_id
        state["viewer_highlight_expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=30)
    for key in ("selected_track", "selected_race_id", "pre_mode", "race_date"):
        if key in fields_set:
            state[key] = getattr(payload, key)
    if changes_primary:
        _refresh_selection_context(state)
    after = {key: state[key] for key in before}
    if before != after:
        _increment_revision(region)
    return _serialise_state(region, x_director_control)
