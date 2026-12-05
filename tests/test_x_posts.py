"""Organic X (Twitter) posts (text, photo, up to 4 images): drafts, 280-character limit, approval gate, OAuth 1.0a
signing, publishing over the X API v2 (HTTP mocked), never-twice, paid reads only on Refresh, agent tool."""
import asyncio
import io
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Settings, get_settings
from app.db import store
from app.db.models import SocialPost, now
from app.main import app
from app.social import insights, instagram, posts, x
from app.util.redact import redact
from app.x.client import PostMayBeLiveError, XAPIError, XClient, oauth1_header, post_url
from tests.conftest import WEB

KEYS = {"x_api_key": "XKEY-1234567890", "x_api_secret": "XSECRET-1234567890",
        "x_access_token": "111-XTOKEN-123456", "x_access_token_secret": "XTOKENSECRET-123456"}


def png(w=1200, h=675, color=(24, 24, 27)):
    b = io.BytesIO()
    Image.new("RGB", (w, h), color).save(b, "PNG")
    return b.getvalue()


def _draft(kind="text", n=0, text="Plant-care workshop this Saturday, free entry 🌿 #plantcare", when=None):
    p = posts.create(kind, text, when, platform="x")
    for i in range(n):
        posts.add_image(p.id, png(color=(20 + i * 40, 24, 27)))
    return posts.get(p.id)


def _approved(p):
    r = posts.request_publish(p.id)
    assert r["status"] == "pending_approval"
    return posts.get(p.id)


def _live(**kw):
    return Settings(**{**dict(_env_file=None, x_dry_run=False, x_username="milo_demo", **KEYS), **kw})


class FakeX:
    """httpx transport that plays X's v2 media upload + posts API and records every request."""

    def __init__(self, post_status=201, post_timeout=False, post_id=True, processing=None):
        self.calls, self.n = [], 0
        self.post_status, self.post_timeout, self.post_id = post_status, post_timeout, post_id
        self.processing = processing  # e.g. "in_progress": finalize says the image is still being processed

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        path = req.url.path
        if path == "/2/media/upload/initialize":
            self.n += 1
            return httpx.Response(200, json={"data": {"id": f"MEDIA{self.n}", "media_key": f"3_MEDIA{self.n}"}})
        if path.endswith("/append"):
            return httpx.Response(204)
        if path.endswith("/finalize"):
            info = {"processing_info": {"state": self.processing, "check_after_secs": 1}} if self.processing else {}
            return httpx.Response(200, json={"data": {"id": path.split("/")[3], **info}})
        if path == "/2/media/upload" and req.method == "GET":
            return httpx.Response(200, json={"data": {"processing_info": {"state": "succeeded"}}})
        if path == "/2/tweets" and req.method == "POST":
            if self.post_timeout:
                raise httpx.ReadTimeout("timed out", request=req)
            if self.post_status >= 400:
                return httpx.Response(self.post_status, json={"title": "Boom", "detail": "boom"})
            return httpx.Response(201, json={"data": {"id": "1880000000000000001", "text": "x"}}
                                  if self.post_id else {"data": {}})
        if path.startswith("/2/tweets/") and req.method == "GET":
            return httpx.Response(200, json={"data": {"id": "1", "public_metrics": {
                "like_count": 12, "retweet_count": 3, "reply_count": 2, "quote_count": 1, "bookmark_count": 4,
                "impression_count": 950}}})
        return httpx.Response(404, json={"title": "unexpected " + path})

    def client(self, **kw):
        async def no_sleep(_):
            return None
        return XClient(_live(**kw), transport=httpx.MockTransport(self), sleep=no_sleep)

    def tweet_bodies(self):
        return [json.loads(r.content) for r in self.calls if r.url.path == "/2/tweets" and r.method == "POST"]


# --- OAuth 1.0a ---

def test_oauth1_signature_matches_the_documented_example():
    """The worked example from X's "Creating a signature" docs."""
    h = oauth1_header("POST", "https://api.twitter.com/1.1/statuses/update.json",
                      {"include_entities": "true", "status": "Hello Ladies + Gentlemen, a signed OAuth request!"},
                      api_key="xvz1evFS4wEEPTGEFPHBog", api_secret="kAcSOqF21Fu85e7zjz7ZN2U4ZRhfV3WpwPAoE3Z7kBw",
                      token="370773112-GmHxMAgYyLbNEtIKZeRNFsMKPR9EyMZeS9weJAEb",
                      token_secret="LswwdoUaIvS8ltyTt5jkRh4J50vUPVVHtR2YPi5kE",
                      nonce="kYjzVBB8Y0ZFabxSWbWovY3uYSQ2pTgmZeNu2VS4cg", timestamp="1318622958")
    assert h.startswith("OAuth ") and 'oauth_signature="hCtSmYh%2BiHYCEqBWrE7C7hYmtUk%3D"' in h


def test_every_request_is_signed_and_secrets_are_redacted():
    fake = FakeX()
    asyncio.run(x.publish(_approved(_draft("text")).id, fake.client()))
    (req,) = fake.calls
    auth = req.headers["Authorization"]
    assert auth.startswith("OAuth ") and 'oauth_consumer_key="XKEY-1234567890"' in auth
    assert "XSECRET" not in auth and "XTOKENSECRET" not in auth  # secrets only sign, never travel
    assert "XKEY-1234567890" not in redact(auth) and "oauth_signature=***" in redact(auth)


# --- drafts and limits ---

def test_x_length_counts_links_as_23_and_emoji_as_2():
    assert posts.x_length("hello") == 5
    assert posts.x_length("see https://example.com/a/very/long/path/that/is/long") == 4 + 23
    assert posts.x_length("🌿") == 2 and posts.x_length("नमस्ते") == 6  # Devanagari counts as 1 each


def test_x_types_and_limits():
    with pytest.raises(posts.PostError, match="X allows 280"):
        posts.create("text", "a" * 281, platform="x")
    posts.create("text", "a" * 280, platform="x")
    with pytest.raises(posts.PostError, match="X post type"):
        posts.create("reel", "hi", platform="x")
    p = _draft("multi_image", n=4)
    with pytest.raises(posts.PostError, match="at most 4"):
        posts.add_image(p.id, png())
    with pytest.raises(posts.PostError, match="X text post has no images"):
        posts.add_image(_draft("text").id, png())
    with pytest.raises(posts.PostError, match="X posts need text"):
        posts.request_publish(posts.create("text", "", platform="x").id)


def test_switching_between_linkedin_and_x_keeps_the_type():
    p = posts.create("multi_image", "Two plants", platform="linkedin", alt_text="ferns")
    posts.add_image(p.id, png())
    posts.add_image(p.id, png())
    got = posts.update(p.id, platform="x")
    assert (got.platform, got.kind, got.alt_text) == ("x", "multi_image", "")
    ig = posts.update(p.id, platform="instagram")
    assert ig.kind == "carousel"


def test_live_request_needs_the_four_keys(monkeypatch):
    monkeypatch.setenv("X_DRY_RUN", "false")
    get_settings.cache_clear()
    p = _draft("text")
    with pytest.raises(posts.PostError, match="X_API_KEY"):
        posts.request_publish(p.id)
    for k, v in KEYS.items():
        monkeypatch.setenv(k.upper(), v)
    monkeypatch.setenv("X_USERNAME", "@milo_demo")
    get_settings.cache_clear()
    r = posts.request_publish(p.id)
    assert r["status"] == "pending_approval" and "your X account @milo_demo" in r["summary"]


# --- approval gate (dry run) ---

def test_approve_in_dry_run_marks_published_without_x():
    c = TestClient(app, headers=WEB)
    p = _draft("photo", n=1)
    aid = posts.request_publish(p.id)["approval_id"]
    row = c.get("/api/approvals").json()[0]
    assert row["post_platform"] == "x" and row["post_kind"] == "photo"
    r = c.post(f"/api/approvals/{aid}/approve").json()
    assert r["post"]["status"] == "published" and r["post"]["meta_mode"] == "dry_run"
    got = posts.get(p.id)
    assert got.x_post_id.startswith("dry_") and got.permalink == ""


def test_api_creates_x_drafts_and_status_shows_x():
    c = TestClient(app, headers=WEB)
    d = c.post("/api/posts", json={"platform": "x", "kind": "text", "caption": "Hello X"}).json()
    assert d["platform"] == "x" and d["kind_label"] == "Text" and d["max_images"] == 0
    d = c.patch(f"/api/posts/{d['id']}", json={"kind": "multi_image"}).json()
    assert d["max_images"] == 4
    s = c.get("/api/status").json()["x"]
    assert s == {"dry_run": True, "configured": False, "username": "", "ready": True}


# --- publishing (HTTP mocked) ---

def test_live_publish_uploads_images_then_posts_with_media_ids():
    fake = FakeX()
    p = _approved(_draft("multi_image", n=2))
    got = asyncio.run(x.publish(p.id, fake.client()))
    assert got.status == "published" and got.meta_mode == "live" and got.x_post_id == "1880000000000000001"
    assert got.permalink == "https://x.com/milo_demo/status/1880000000000000001"
    inits = [json.loads(r.content) for r in fake.calls if r.url.path == "/2/media/upload/initialize"]
    assert [i["media_category"] for i in inits] == ["tweet_image"] * 2 and inits[0]["media_type"] == "image/jpeg"
    appends = [r for r in fake.calls if r.url.path.endswith("/append")]
    assert len(appends) == 2 and b"segment_index" in appends[0].content and b"\xff\xd8" in appends[0].content
    (body,) = fake.tweet_bodies()
    assert body == {"text": p.caption, "media": {"media_ids": ["MEDIA1", "MEDIA2"]}}


def test_text_post_has_no_media_and_link_without_username():
    fake = FakeX()
    got = asyncio.run(x.publish(_approved(_draft("text")).id, fake.client(x_username="")))
    (body,) = fake.tweet_bodies()
    assert "media" not in body and got.permalink == "https://x.com/i/web/status/1880000000000000001"


def test_image_still_processing_is_waited_for():
    fake = FakeX(processing="in_progress")
    got = asyncio.run(x.publish(_approved(_draft("photo", n=1)).id, fake.client()))
    assert got.status == "published"
    assert any(r.url.path == "/2/media/upload" and r.url.params["command"] == "STATUS" for r in fake.calls)


def test_server_error_on_create_is_not_retried_and_says_check_x():
    fake = FakeX(post_status=503)
    p = _approved(_draft("text"))
    with pytest.raises(PostMayBeLiveError):
        asyncio.run(x.publish(p.id, fake.client()))
    assert len(fake.tweet_bodies()) == 1
    got = posts.get(p.id)
    assert got.status == "failed" and "Check X before retrying" in got.error and "XKEY" not in got.error


def test_refused_create_is_a_plain_failure():
    fake = FakeX(post_status=403)
    p = _approved(_draft("text"))
    with pytest.raises(XAPIError) as err:
        asyncio.run(x.publish(p.id, fake.client()))
    assert not isinstance(err.value, PostMayBeLiveError)
    got = posts.get(p.id)
    assert got.status == "failed" and "Check X" not in got.error and "Read and write" in got.error


def test_no_credits_left_is_explained():
    fake = FakeX(post_status=402)
    p = _approved(_draft("text"))
    with pytest.raises(XAPIError):
        asyncio.run(x.publish(p.id, fake.client()))
    assert "API credits" in posts.get(p.id).error


def test_timeout_or_missing_id_on_create_says_the_post_may_be_live():
    for fake in (FakeX(post_timeout=True), FakeX(post_id=False)):
        p = _approved(_draft("text", text=f"Workshop {id(fake)}"))
        with pytest.raises(PostMayBeLiveError):
            asyncio.run(x.publish(p.id, fake.client()))
        assert "Check X before retrying" in posts.get(p.id).error


def test_rate_limit_on_create_is_retried():
    fake = FakeX(post_status=429)
    p = _approved(_draft("text"))
    with pytest.raises(XAPIError):
        asyncio.run(x.publish(p.id, fake.client()))
    assert len(fake.tweet_bodies()) == 4  # 1 + 3 retries; a 429 means nothing was created


def test_never_posted_twice():
    fake = FakeX()
    p = _approved(_draft("text"))
    store.update(SocialPost, p.id, {"meta_mode": "live", "x_post_id": "1"})
    got = asyncio.run(x.publish(p.id, fake.client()))
    assert got.status == "published" and fake.calls == []


def test_instagram_publish_hands_x_posts_over_and_recovery_names_x():
    p = _approved(_draft("text"))
    got = asyncio.run(instagram.publish(p.id))  # dry run by default
    assert got.platform == "x" and got.status == "published" and got.x_post_id.startswith("dry_")
    q = _approved(_draft("text", text="Second one"))
    store.update(SocialPost, q.id, {"status": "publishing", "publishing_started_at": now() - timedelta(hours=1)})
    assert instagram.fail_stuck_posts() == [q.id]
    assert "Check X" in posts.get(q.id).error


# --- results: paid reads, only on Refresh ---

def test_results_read_public_metrics():
    fake = FakeX()
    p = _approved(_draft("text"))
    p = asyncio.run(x.publish(p.id, fake.client()))
    got = asyncio.run(x.fetch_results(p, fake.client()))
    assert got.insights == {"likes": 12, "reposts": 3, "replies": 2, "quotes": 1, "bookmarks": 4,
                            "impressions": 950}
    assert "paid" in got.insights_note


def test_results_in_dry_run_never_call_x():
    p = _approved(_draft("text"))
    p = asyncio.run(instagram.publish(p.id))
    got = asyncio.run(insights.fetch(p.id))
    assert "Dry run" in got.insights_note and got.insights == {}


def test_scheduler_never_reads_x_results_on_its_own(monkeypatch):
    p = _approved(_draft("text"))
    store.update(SocialPost, p.id, {"status": "published", "meta_mode": "live", "x_post_id": "1",
                                    "published_at": now() - timedelta(hours=3)})
    called = []

    async def fake_fetch(post_id, *a, **k):
        called.append(post_id)
    monkeypatch.setattr(insights, "fetch", fake_fetch)
    asyncio.run(insights.refresh_due())
    assert p.id not in called


# --- agent tool ---

def test_agent_drafts_x_posts(monkeypatch):
    from app.creative import imagegen
    from app.mcp_server import server

    async def fake_flux(prompt, *a, **k):
        return png()
    monkeypatch.setattr(imagegen, "generate_image", fake_flux)
    r = asyncio.run(server.create_x_post("New workshop dates are out 🌿 #plantcare"))
    assert r["status"] == "draft_saved" and r["kind"] == "text" and r["platform"] == "x"
    r2 = asyncio.run(server.create_x_post("Before and after", ["wilted fern", "healthy fern", "a", "b", "c"]))
    p = posts.get(r2["post_id"])
    assert (p.platform, p.kind, len(p.images), p.source) == ("x", "multi_image", 4, "agent")  # capped at 4
    assert server.request_post_publish(p.id)["status"] == "pending_approval"
    bad = asyncio.run(server.create_x_post("a" * 300))
    assert bad["status"] == "invalid" and "280" in bad["errors"][0]
    assert "create_x_post" in server.TOOL_NAMES


def test_post_url():
    assert post_url("dry_abc", "milo_demo") == "" and post_url("", "") == ""
    assert post_url("12", "@milo_demo") == "https://x.com/milo_demo/status/12"
