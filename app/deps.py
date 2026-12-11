from fastapi import Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import get_session
from .models import Organization


def current_org(x_api_key: str = Header(default=""), db: Session = Depends(get_session)) -> Organization:
    org = db.scalar(select(Organization).where(Organization.api_key == x_api_key)) if x_api_key else None
    if not org:
        raise HTTPException(401, "Invalid or missing X-API-Key")
    return org
