from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from database import SessionLocal
from services.auth_service import require_edit_pin
from services.connections_service import connections_summary, explore_connections, search_connections


router = APIRouter(prefix="/api/connections", tags=["connections"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.get("/summary")
def summary(db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    return connections_summary(db)


@router.get("/search")
def search(query: str = Query(min_length=1, max_length=120), db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    return {"results": search_connections(db, query)}


@router.get("/explore/{entity_type}/{entity_id}")
def explore(entity_type: str, entity_id: int, db: Session = Depends(get_db), _: None = Depends(require_edit_pin)):
    result = explore_connections(db, entity_type, entity_id)
    if not result:
        raise HTTPException(status_code=404, detail="Connection record not found.")
    return result
