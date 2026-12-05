"""Publishing an approved post to X (X API v2), and reading its results.

Runs only for an approved "publish_post" approval: from app/actions.py when the user approves, or from the
scheduler at the approved time (both go through app/social/instagram.publish, which hands X posts here).
Flow (api.x.com, OAuth 1.0a user context of your X account):
1. per image (up to 4): POST /2/media/upload/initialize, /append, /finalize -> media id;
2. POST /2/tweets with the text and media.media_ids;
3. the new post's id is saved at once, so it is never posted twice.
X_DRY_RUN=true: the same steps are logged, nothing reaches X and no credits are used.
"""
import asyncio
import logging
from pathlib import Path

from app.db import store
from app.db.models import SocialPost, now
from app.util.redact import redact
from app.x.client import PostMayBeLiveError, XAPIError, XClient, post_url

log = logging.getLogger("milo.posts")

MAYBE_LIVE = "Check X before retrying: the post may already be live."


class PublishError(RuntimeError):
    pass


async def publish(post_id: int, client: XClient | None = None, sleep=asyncio.sleep) -> SocialPost:
    """Publish now. The post must already be approved (status scheduled or pending_approval -> publishing)."""
    p = store.claim(SocialPost, post_id, {"status": {"$in": ["pending_approval", "scheduled"]}},
                    {"status": "publishing", "error": "", "publishing_started_at": now()})
    if p is None:
        current = store.get(SocialPost, post_id)
        raise PublishError(f"Post is {current.status if current else 'missing'}; it can't be published now.")
    if p.meta_mode == "live" and p.x_post_id:  # an earlier run already posted it: never twice
        store.audit("post_publish_skipped", post_id=p.id, reason="already on X", x_post_id=p.x_post_id)
        return store.update(SocialPost, p.id, {"status": "published", "published_at": p.published_at or now(),
                                               "error": ""})
    own = client is None
    client = client or XClient(sleep=sleep)
    mode = "dry_run" if client.dry_run else "live"
    creating = False  # True once POST /2/tweets may have reached X
    try:
        media_ids = [await client.upload_image(Path(path).read_bytes()) for path in p.images]
        creating = True
        x_id = await client.create_post(p.caption, media_ids)
        # It is live now: save the id first, so no failure below can lead to a second post.
        store.update(SocialPost, p.id, {"x_post_id": x_id, "meta_mode": mode})
        store.audit("post_published", post_id=p.id, platform="x", kind=p.kind, mode=mode, x_post_id=x_id)
        return store.update(SocialPost, p.id, {"status": "published", "meta_mode": mode, "x_post_id": x_id,
                                               "permalink": post_url(x_id, client.s.x_username),
                                               "published_at": now()})
    except Exception as exc:
        note = f"{type(exc).__name__}: {redact(exc)}"[:300]
        try:
            current = store.get(SocialPost, p.id)
            if current and current.x_post_id and current.meta_mode == "live":
                store.update(SocialPost, p.id, {"status": "published", "published_at": current.published_at or now(),
                                                "error": f"Posted, but Milo hit an error afterwards: {note}"[:300]})
                return store.get(SocialPost, p.id)
            # A 4xx on create means X refused it; anything else at or after create may have posted it.
            refused = isinstance(exc, XAPIError) and not isinstance(exc, PostMayBeLiveError) \
                and 400 <= exc.status < 500
            maybe_live = mode == "live" and creating and not refused
            error = f"{MAYBE_LIVE} {note}"[:300] if maybe_live else note
            store.update(SocialPost, p.id, {"status": "failed", "error": error})
            store.audit("post_failed", post_id=p.id, platform="x", error=note, may_be_live=maybe_live)
        except Exception:
            log.exception("could not record the result of X post %s", p.id)
        raise
    finally:
        if own:
            await client.aclose()


async def fetch_results(p: SocialPost, client: XClient | None = None) -> SocialPost:
    """Read a published X post's public numbers into p.insights (one paid read). Never raises for X errors."""
    if p.meta_mode != "live" or not p.x_post_id:
        return store.update(SocialPost, p.id, {"insights_note": "Dry run: this post isn't on X, so there are "
                                                                "no results."})
    own = client is None
    client = client or XClient()
    try:
        if client.dry_run:
            return store.update(SocialPost, p.id, {"insights_at": now(),
                                                   "insights_note": "X_DRY_RUN is on, so Milo doesn't call X "
                                                                    "for results."})
        try:
            found = {**p.insights, **await client.post_metrics(p.x_post_id)}
            note, blocked = "Each refresh is one paid X API read, so Milo only checks when you click Refresh.", False
        except XAPIError as exc:
            found, blocked = dict(p.insights), exc.status in (401, 402, 403)
            note = f"X didn't share the numbers: {redact(exc)[:160]}"
        found = {k: v for k, v in found.items() if isinstance(v, (int, float))}
        return store.update(SocialPost, p.id, {"insights": found, "insights_at": now(), "insights_note": note,
                                               "insights_blocked": blocked})
    finally:
        if own:
            await client.aclose()
