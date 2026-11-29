"""Aggregate router mounted once in the application factory."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    auth,
    project_defects,
    project_images,
    project_model3d,
    project_report,
    projects,
    users,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(projects.router)
api_router.include_router(project_images.router)
api_router.include_router(project_defects.router)
api_router.include_router(project_model3d.router)
api_router.include_router(project_report.router)

__all__ = ["api_router"]
