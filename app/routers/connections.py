from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from database import SessionLocal
from services.auth_service import require_edit_pin
from services.connections_service import connections_summary, explore_connections, search_connections, set_horse_associate, set_horse_stable, set_person_stable
from services.connections_intelligence_service import build_intelligence_graph


router = APIRouter(prefix="/api/connections", tags=["connections"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _optional_date(value) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError("Dates must use YYYY-MM-DD.") from exc


@router.get("/summary")
def summary(db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    return connections_summary(db)


@router.get("/intelligence/graph")
def intelligence_graph(entity_type: str | None = Query(default=None, pattern="^(person|horse|stable)$"),
                       entity_id: int | None = Query(default=None, ge=1),
                       minimum_strength: int = Query(default=0, ge=0, le=100),
                       db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    if bool(entity_type) != bool(entity_id):
        raise HTTPException(422, "Entity type and ID must be supplied together.")
    return build_intelligence_graph(db, entity_type, entity_id, minimum_strength)


@router.get("/search")
def search(query: str = Query(min_length=1, max_length=120), db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    return {"results": search_connections(db, query)}


@router.get("/explore/{entity_type}/{entity_id}")
def explore(entity_type: str, entity_id: int, db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    result = explore_connections(db, entity_type, entity_id)
    if not result:
        raise HTTPException(status_code=404, detail="Connection record not found.")
    return result


@router.post("/people/{person_id}/stable")
def update_person_stable(person_id: int, body: dict, db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    try:
        return set_person_stable(db, person_id, body.get("stable_id"), end_current=bool(body.get("end_current")))
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@router.post("/horses/{horse_id}/stable")
def update_horse_stable(horse_id: int, body: dict, db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    try:
        return set_horse_stable(db, horse_id, body.get("stable_id"))
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@router.post("/horses/{horse_id}/associates")
def update_horse_associate(horse_id: int, body: dict, db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    try:
        return set_horse_associate(
            db, horse_id, int(body.get("person_id") or 0), str(body.get("role") or ""),
            end=bool(body.get("end")), start_date=_optional_date(body.get("start_date")), end_date=_optional_date(body.get("end_date")),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
