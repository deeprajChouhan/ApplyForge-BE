"""
Operator-facing management for the recruiter platform.

Guarded by the app's existing `require_admin`, so the platform operator manages
agencies and provisions/manages recruiter logins straight from the admin panel.
Recruiter credentials are hashed with the shared security helpers and stored in
rec_recruiters.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.recruiter.ids import PublicIdRoute
from app.api.deps import require_admin
from app.core.security import hash_password
from app.db.session import get_db
from app.models.models import User
from app.recruiter.enums import PLAN_FEATURES, AgencyPlan, AgencyStatus, RecruiterSeatRole, default_seat_limit
from app.recruiter.models import Agency, Recruiter
from app.recruiter.schemas import (
    AgencyAdminOut,
    AgencyCreate,
    AgencyPilotStart,
    AgencyPlanUpdate,
    AgencyStatusUpdate,
    BillingSummaryOut,
    RecruiterAdminOut,
    RecruiterCreate,
    RecruiterPasswordReset,
    RecruiterUpdate,
    UsageSummaryOut,
)
from app.recruiter.services import access as access_service
from app.recruiter.services import usage as usage_service
from app.services.admin.audit import diff, log_admin_action


def effective_seat_limit(agency: Agency) -> int | None:
    """Per-agency override if set, else the plan default. None = unlimited."""
    return agency.seat_limit if agency.seat_limit is not None else default_seat_limit(agency.plan)

router = APIRouter(
    route_class=PublicIdRoute,
    prefix="/admin",
    tags=["recruiter: admin"],
    dependencies=[Depends(require_admin)],
)


def _agency_out(db: Session, agency: Agency) -> AgencyAdminOut:
    count = int(
        db.query(func.count(Recruiter.id)).filter(Recruiter.agency_id == agency.id).scalar() or 0
    )
    return AgencyAdminOut(
        id=agency.id,
        name=agency.name,
        slug=agency.slug,
        plan=agency.plan,
        billing_model=agency.billing_model,
        subscription_status=agency.subscription_status,
        status=agency.status,
        trial_ends_at=agency.trial_ends_at,
        locked=access_service.is_locked(agency),
        seat_limit=effective_seat_limit(agency),
        seats_used=count,
        features=sorted(PLAN_FEATURES.get(agency.plan, set())),
        recruiter_count=count,
        created_at=agency.created_at,
    )


def _agency_snapshot(agency: Agency) -> dict:
    return {
        "plan": getattr(agency.plan, "value", agency.plan),
        "seat_limit": agency.seat_limit,
        "billing_model": getattr(agency.billing_model, "value", agency.billing_model),
        "status": getattr(agency.status, "value", agency.status),
    }


def _recruiter_snapshot(r: Recruiter) -> dict:
    return {
        "full_name": r.full_name,
        "role": getattr(r.role, "value", r.role),
        "is_active": r.is_active,
    }


def _recruiter_out(recruiter: Recruiter) -> RecruiterAdminOut:
    return RecruiterAdminOut(
        id=recruiter.id,
        agency_id=recruiter.agency_id,
        agency_name=recruiter.agency.name if recruiter.agency else None,
        email=recruiter.email,
        full_name=recruiter.full_name,
        role=recruiter.role,
        is_active=recruiter.is_active,
        created_at=recruiter.created_at,
    )


# ── Agencies ───────────────────────────────────────────────────────────────
@router.get("/agencies", response_model=list[AgencyAdminOut])
def list_agencies(db: Session = Depends(get_db)):
    agencies = db.query(Agency).order_by(Agency.name).all()
    return [_agency_out(db, a) for a in agencies]


@router.get("/agencies/{agency_id}/usage", response_model=UsageSummaryOut)
def agency_usage(agency_id: int, month: str | None = None, db: Session = Depends(get_db)):
    """This-month (or given YYYY-MM) usage rollup for an agency."""
    if db.get(Agency, agency_id) is None:
        raise HTTPException(status_code=404, detail="Agency not found")
    s = usage_service.summary(db, agency_id, month)
    return UsageSummaryOut(agency_id=s.agency_id, month=s.month, by_kind=s.by_kind, total=s.total)


@router.patch("/agencies/{agency_id}", response_model=AgencyAdminOut)
def update_agency_plan(
    agency_id: int,
    payload: AgencyPlanUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Change an agency's plan (and optional per-agency seat override)."""
    agency = db.get(Agency, agency_id)
    if agency is None:
        raise HTTPException(status_code=404, detail="Agency not found")
    before = _agency_snapshot(agency)
    agency.plan = payload.plan
    # An explicit seat_limit overrides the plan default; otherwise reset to
    # plan-default behaviour (stored NULL → effective limit follows the plan).
    agency.seat_limit = payload.seat_limit
    if payload.billing_model is not None:
        agency.billing_model = payload.billing_model
    db.commit()
    db.refresh(agency)
    b, a = diff(before, _agency_snapshot(agency))
    if b or a:
        log_admin_action(db, admin, "admin.agency.plan_update", "rec_agency", agency.id,
                         before=b, after=a, metadata={"agency": agency.name}, request=request)
    return _agency_out(db, agency)


@router.get("/billing/summary", response_model=BillingSummaryOut)
def billing_summary(db: Session = Depends(get_db)):
    """Cross-agency oversight snapshot for the operator console (Phase 5.6)."""
    agencies = db.query(Agency).all()
    by_status: dict[str, int] = {}
    by_plan: dict[str, int] = {}
    pending = locked = active_subs = 0
    for a in agencies:
        by_status[a.status.value] = by_status.get(a.status.value, 0) + 1
        by_plan[a.plan.value] = by_plan.get(a.plan.value, 0) + 1
        if a.status == AgencyStatus.pending:
            pending += 1
        if access_service.is_locked(a):
            locked += 1
        if a.subscription_status == "active":
            active_subs += 1
    seats_used = int(db.query(func.count(Recruiter.id)).scalar() or 0)
    now = datetime.utcnow()
    soon = now + timedelta(days=7)
    trials_ending_soon = sum(
        1 for a in agencies
        if a.trial_ends_at is not None and now <= a.trial_ends_at <= soon and a.status != AgencyStatus.suspended
    )
    return BillingSummaryOut(
        trials_ending_soon=trials_ending_soon,
        agencies_total=len(agencies),
        by_status=by_status,
        by_plan=by_plan,
        pending_approval=pending,
        locked=locked,
        active_subscriptions=active_subs,
        seats_used=seats_used,
    )


@router.post("/agencies/{agency_id}/approve", response_model=AgencyAdminOut)
def approve_agency(
    agency_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Approve a pending self-serve signup so its owner can log in (Phase 5.6)."""
    agency = db.get(Agency, agency_id)
    if agency is None:
        raise HTTPException(status_code=404, detail="Agency not found")
    was = getattr(agency.status, "value", agency.status)
    agency.status = AgencyStatus.active
    db.commit()
    db.refresh(agency)
    log_admin_action(db, admin, "admin.agency.approve", "rec_agency", agency.id,
                     before={"status": was}, after={"status": "active"},
                     metadata={"agency": agency.name}, request=request)
    return _agency_out(db, agency)


@router.post("/agencies/{agency_id}/pilot", response_model=AgencyAdminOut)
def start_pilot(
    agency_id: int,
    payload: AgencyPilotStart,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Start (or extend) a time-boxed pilot: plan features on, trial clock set, agency active.

    Uses the existing trial machinery — `subscription_status="trialing"` with no
    Stripe subscription means the trial_ends_at clock governs access, so the
    agency locks automatically when the pilot ends unless it converts.
    """
    agency = db.get(Agency, agency_id)
    if agency is None:
        raise HTTPException(status_code=404, detail="Agency not found")
    if agency.subscription_status == "active" and agency.stripe_subscription_id:
        raise HTTPException(status_code=409, detail="This agency already has a paid subscription.")
    before = _agency_snapshot(agency) | {"trial_ends_at": agency.trial_ends_at.isoformat() if agency.trial_ends_at else None}
    now = datetime.utcnow()
    if payload.mode == "extend" and agency.trial_ends_at is not None:
        agency.trial_ends_at = max(now, agency.trial_ends_at) + timedelta(days=payload.days)
    else:
        agency.trial_ends_at = now + timedelta(days=payload.days)
        if agency.plan != AgencyPlan.enterprise:
            agency.plan = payload.plan
    agency.subscription_status = "trialing"
    agency.status = AgencyStatus.active
    db.commit()
    db.refresh(agency)
    log_admin_action(db, admin, f"admin.agency.pilot_{payload.mode}", "rec_agency", agency.id,
                     before=before,
                     after=_agency_snapshot(agency) | {"trial_ends_at": agency.trial_ends_at.isoformat()},
                     metadata={"agency": agency.name, "days": payload.days}, request=request)
    return _agency_out(db, agency)


@router.patch("/agencies/{agency_id}/status", response_model=AgencyAdminOut)
def set_agency_status(
    agency_id: int,
    payload: AgencyStatusUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Operator lifecycle control: approve, suspend, or reactivate an agency."""
    agency = db.get(Agency, agency_id)
    if agency is None:
        raise HTTPException(status_code=404, detail="Agency not found")
    was = getattr(agency.status, "value", agency.status)
    agency.status = payload.status
    db.commit()
    db.refresh(agency)
    now = getattr(agency.status, "value", agency.status)
    if was != now:
        log_admin_action(db, admin, "admin.agency.status", "rec_agency", agency.id,
                         before={"status": was}, after={"status": now},
                         metadata={"agency": agency.name}, request=request)
    return _agency_out(db, agency)


@router.post("/agencies", response_model=AgencyAdminOut, status_code=status.HTTP_201_CREATED)
def create_agency(
    payload: AgencyCreate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if db.query(Agency).filter(Agency.slug == payload.slug).first():
        raise HTTPException(status_code=409, detail="An agency with this slug already exists")
    agency = Agency(name=payload.name, slug=payload.slug)
    db.add(agency)
    db.commit()
    db.refresh(agency)
    log_admin_action(db, admin, "admin.agency.create", "rec_agency", agency.id,
                     after={"name": agency.name, "slug": agency.slug}, request=request)
    return _agency_out(db, agency)


# ── Recruiter logins ─────────────────────────────────────────────────────
@router.get("/recruiters", response_model=list[RecruiterAdminOut])
def list_recruiters(
    agency_id: int | None = Query(default=None),
    search: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    q = db.query(Recruiter)
    if agency_id is not None:
        q = q.filter(Recruiter.agency_id == agency_id)
    if search:
        like = f"%{search}%"
        q = q.filter((Recruiter.email.ilike(like)) | (Recruiter.full_name.ilike(like)))
    return [_recruiter_out(r) for r in q.order_by(Recruiter.id.desc()).all()]


@router.post("/recruiters", response_model=RecruiterAdminOut, status_code=status.HTTP_201_CREATED)
def create_recruiter(
    payload: RecruiterCreate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    agency = db.get(Agency, payload.agency_id)
    if agency is None:
        raise HTTPException(status_code=404, detail="Agency not found")
    if db.query(Recruiter).filter(Recruiter.email == payload.email).first():
        raise HTTPException(status_code=409, detail="A recruiter with this email already exists")

    # Enforce the agency's seat cap (Phase 5.1).
    limit = effective_seat_limit(agency)
    if limit is not None:
        used = db.query(func.count(Recruiter.id)).filter(Recruiter.agency_id == agency.id).scalar() or 0
        if used >= limit:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Seat limit reached for the {agency.plan.value} plan ({limit} seats). Upgrade to add more.",
            )

    recruiter = Recruiter(
        agency_id=payload.agency_id,
        email=str(payload.email),
        full_name=payload.full_name,
        role=payload.role,
        password_hash=hash_password(payload.password),
        is_active=True,
    )
    db.add(recruiter)
    db.commit()
    db.refresh(recruiter)
    log_admin_action(db, admin, "admin.recruiter.create", "rec_recruiter", recruiter.id,
                     after={"email": recruiter.email, "role": getattr(recruiter.role, "value", recruiter.role)},
                     metadata={"agency": agency.name}, request=request)
    return _recruiter_out(recruiter)


def _guard_last_owner(db: Session, recruiter: Recruiter) -> None:
    """An agency must always keep at least one active owner — otherwise nobody
    can manage its team, plan, API keys or webhooks."""
    if recruiter.role != RecruiterSeatRole.owner or not recruiter.is_active:
        return
    others = (
        db.query(func.count(Recruiter.id))
        .filter(
            Recruiter.agency_id == recruiter.agency_id,
            Recruiter.id != recruiter.id,
            Recruiter.role == RecruiterSeatRole.owner,
            Recruiter.is_active.is_(True),
        )
        .scalar()
        or 0
    )
    if others == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This is the agency's only active owner. Make someone else owner first.",
        )


@router.patch("/recruiters/{recruiter_id}", response_model=RecruiterAdminOut)
def update_recruiter(
    recruiter_id: int,
    payload: RecruiterUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    recruiter = db.get(Recruiter, recruiter_id)
    if recruiter is None:
        raise HTTPException(status_code=404, detail="Recruiter not found")
    before = _recruiter_snapshot(recruiter)
    demoting = payload.role is not None and payload.role != RecruiterSeatRole.owner
    deactivating = payload.is_active is False
    if demoting or deactivating:
        _guard_last_owner(db, recruiter)
    if payload.full_name is not None:
        recruiter.full_name = payload.full_name
    if payload.is_active is not None:
        recruiter.is_active = payload.is_active
    if payload.role is not None:
        recruiter.role = payload.role
    db.commit()
    db.refresh(recruiter)
    b, a = diff(before, _recruiter_snapshot(recruiter))
    if b or a:
        log_admin_action(db, admin, "admin.recruiter.update", "rec_recruiter", recruiter.id,
                         before=b, after=a, metadata={"email": recruiter.email}, request=request)
    return _recruiter_out(recruiter)


@router.post("/recruiters/{recruiter_id}/reset-password", response_model=RecruiterAdminOut)
def reset_password(
    recruiter_id: int,
    payload: RecruiterPasswordReset,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    recruiter = db.get(Recruiter, recruiter_id)
    if recruiter is None:
        raise HTTPException(status_code=404, detail="Recruiter not found")
    recruiter.password_hash = hash_password(payload.password)
    db.commit()
    db.refresh(recruiter)
    # Never log the password itself.
    log_admin_action(db, admin, "admin.recruiter.reset_password", "rec_recruiter", recruiter.id,
                     metadata={"email": recruiter.email}, request=request)
    return _recruiter_out(recruiter)


@router.delete("/recruiters/{recruiter_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_recruiter(
    recruiter_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    recruiter = db.get(Recruiter, recruiter_id)
    if recruiter is None:
        raise HTTPException(status_code=404, detail="Recruiter not found")
    _guard_last_owner(db, recruiter)
    snapshot = {"email": recruiter.email, "agency_id": recruiter.agency_id, **_recruiter_snapshot(recruiter)}
    db.delete(recruiter)
    db.commit()
    log_admin_action(db, admin, "admin.recruiter.delete", "rec_recruiter", recruiter_id,
                     before=snapshot, request=request)
