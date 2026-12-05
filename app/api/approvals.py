from fastapi import APIRouter, Depends, HTTPException

from app import actions
from app.actor import current_actor
from app.db import store
from app.db.models import Approval, Campaign, SocialPost, now
from app.security import require_admin
from app.util.redact import redact

router = APIRouter(prefix="/api/approvals", tags=["approvals"])


@router.get("")
def list_approvals(status: str = "pending"):
    """status = pending | approved | rejected | executing | all. Each row includes the campaign name."""
    rows = store.find(Approval, {} if status == "all" else {"status": status}, sort=[("_id", -1)])
    names = {c.id: c.name for c in store.find(Campaign, {"_id": {"$in": list({a.campaign_id for a in rows})}})}
    found = store.find(SocialPost, {"_id": {"$in": [a.post_id for a in rows if a.post_id]}})
    kinds = {p.id: p.kind for p in found}
    platforms = {p.id: p.platform for p in found}
    return [a.model_dump() | {"campaign_name": names.get(a.campaign_id, ""), "post_kind": kinds.get(a.post_id, ""),
                              "post_platform": platforms.get(a.post_id, "")}
            for a in rows]


def _claim(approval_id: int, new_status: str) -> Approval:
    """Atomically move pending -> new_status. A second click, a retry or a concurrent reject gets 409."""
    changes = {"status": new_status, "executing_since": now() if new_status == "executing" else None,
               "decided_by": current_actor()}
    a = store.claim(Approval, approval_id, {"status": "pending"}, changes)
    if a is None:
        current = store.get(Approval, approval_id)
        if current is None:
            raise HTTPException(404, "approval not found")
        raise HTTPException(409, f"approval already {current.status}")
    return a


@router.post("/{approval_id}/approve", dependencies=[Depends(require_admin)])
async def approve(approval_id: int):
    a = _claim(approval_id, "executing")
    try:
        campaign = await actions.execute(a)
    except Exception as exc:  # noqa: BLE001 - any failure: record it and let the user retry
        store.claim(Approval, a.id, {"status": "executing"},
                    {"status": "pending", "executing_since": None, "decided_by": ""})
        store.audit("action_failed", approval_id=a.id, error=redact(exc))
        post = store.get(SocialPost, a.post_id) if a.post_id else None
        where = {"linkedin": "LinkedIn", "x": "X"}.get(post.platform if post else "", "Meta")
        raise HTTPException(502, f"{where} call failed: {redact(exc)}") from exc
    done = {"status": "approved", "decided_at": now(), "executing_since": None}
    # If recovery already put a slow run back to pending, the change still happened on Meta: record it as approved.
    a = (store.claim(Approval, a.id, {"status": "executing"}, done)
         or store.claim(Approval, a.id, {"status": "pending"}, done) or a)
    if a.action == "publish_post":
        return {"approval": a, "post": campaign}
    return {"approval": a, "campaign": campaign}


@router.post("/{approval_id}/reject", dependencies=[Depends(require_admin)])
def reject(approval_id: int):
    a = _claim(approval_id, "rejected")
    a.decided_at = now()
    store.save(a)
    if a.action == "publish_post" and a.post_id:
        store.claim(SocialPost, a.post_id, {"status": "pending_approval"}, {"status": "draft"})
    c = store.get(Campaign, a.campaign_id) if a.campaign_id else None
    if a.action == "publish_campaign" and c and c.status == "pending_approval":
        c.status = "draft"
        store.save(c)
    store.audit("approval_rejected", approval_id=a.id)
    return {"approval": a}
