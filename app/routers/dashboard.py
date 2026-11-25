"""Dashboard page."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.services.project_service import dashboard_stats
from app.web import render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return render(request, "dashboard.html", {"stats": dashboard_stats(db), "nav": "dashboard"})
