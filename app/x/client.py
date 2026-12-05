"""X (Twitter) API v2 client for organic posts: POST /2/tweets and the v2 media upload (initialize/append/finalize).

- Auth: OAuth 1.0a user context (X_API_KEY / X_API_SECRET of the app + X_ACCESS_TOKEN / X_ACCESS_TOKEN_SECRET of the
  account that posts; made once in the X developer console, they don't expire). Every request is signed here
  (HMAC-SHA1), so no extra library is needed.
- X_DRY_RUN=true (default) returns fake ids and never touches X, so nothing is posted and no API credits are used.
- The X API is pay-per-use: each post created and each post read costs credits. Milo reads results only when you
  click Refresh, never on a timer.
- Retries 429 and 5xx with exponential backoff (honours x-rate-limit-reset / Retry-After), except creating a post:
  a 5xx or timeout there may still have posted it, so it is never retried (PostMayBeLiveError).
"""
import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import time
import uuid
from typing import Any
from urllib.parse import quote

import httpx

from app.config import Settings, get_settings

log = logging.getLogger("milo.x")
BASE = "https://api.x.com"
RETRY_STATUS = {429, 500, 502, 503, 504}
CHUNK = 4 * 1024 * 1024  # X recommends chunks of 5 MB or less


class XAPIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"X error {status} {code}: {message}".strip())
        self.status, self.code, self.message = status, code, message


class PostMayBeLiveError(XAPIError):
    """Creating the post failed in a way where X may still have published it (5xx, timeout, network error, or a
    success with no post id). Never retry it automatically; a person must check X first."""


def _pct(s: str) -> str:
    return quote(str(s), safe="~")


def oauth1_header(method: str, url: str, params: dict | None, *, api_key: str, api_secret: str, token: str,
                  token_secret: str, nonce: str | None = None, timestamp: str | None = None) -> str:
    """OAuth 1.0a Authorization header (HMAC-SHA1). `params` = query parameters only: a JSON or multipart body is
    not part of the signature."""
    oauth = {"oauth_consumer_key": api_key, "oauth_nonce": nonce or secrets.token_hex(16),
             "oauth_signature_method": "HMAC-SHA1", "oauth_timestamp": timestamp or str(int(time.time())),
             "oauth_token": token, "oauth_version": "1.0"}
    pairs = sorted((_pct(k), _pct(v)) for k, v in {**(params or {}), **oauth}.items())
    base = "&".join([method.upper(), _pct(url), _pct("&".join(f"{k}={v}" for k, v in pairs))])
    key = f"{_pct(api_secret)}&{_pct(token_secret)}".encode()
    oauth["oauth_signature"] = base64.b64encode(hmac.new(key, base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{_pct(k)}="{_pct(v)}"' for k, v in sorted(oauth.items()))


def _error(resp: httpx.Response) -> XAPIError:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    errs = body.get("errors") or []
    first = errs[0] if errs and isinstance(errs[0], dict) else {}
    code = str(first.get("code") or body.get("type") or body.get("title") or "")
    msg = first.get("message") or body.get("detail") or body.get("title") or resp.text[:200] or "unknown error"
    if resp.status_code == 401:
        msg += " (check X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN and X_ACCESS_TOKEN_SECRET in .env)"
    elif resp.status_code == 402:
        msg += " (the X developer account has no API credits left: buy credits in the X developer console)"
    elif resp.status_code == 403:
        msg += (" (the app needs 'Read and write' permission, and the access token must be generated again after "
                "changing it; X also refuses duplicate post text)")
    return XAPIError(resp.status_code, code, msg)


class XClient:
    def __init__(self, settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None,
                 sleep=asyncio.sleep):
        self.s = settings or get_settings()
        self._http = httpx.AsyncClient(timeout=60, transport=transport)
        self._sleep = sleep

    @property
    def dry_run(self) -> bool:
        return self.s.x_dry_run

    @property
    def configured(self) -> bool:
        s = self.s
        return bool(s.x_api_key and s.x_api_secret and s.x_access_token and s.x_access_token_secret)

    def _auth(self, method: str, url: str, params: dict | None) -> str:
        s = self.s
        return oauth1_header(method, url, params, api_key=s.x_api_key, api_secret=s.x_api_secret,
                             token=s.x_access_token, token_secret=s.x_access_token_secret)

    async def request(self, method: str, path: str, *, json: dict | None = None, params: dict | None = None,
                      files: dict | None = None, data: dict | None = None, retries: int = 3,
                      retry_on: set[int] = RETRY_STATUS) -> httpx.Response:
        url = f"{BASE}{path}"
        delay = 2.0
        for attempt in range(retries + 1):
            headers = {"Authorization": self._auth(method, url, params)}  # fresh nonce/timestamp each try
            resp = await self._http.request(method, url, json=json, params=params, files=files, data=data,
                                            headers=headers)
            if resp.status_code < 400:
                return resp
            if resp.status_code in retry_on and attempt < retries:
                wait = _wait_for(resp, delay)
                log.warning("X %s on %s %s, retrying in %.0fs", resp.status_code, method, path, wait)
                await self._sleep(wait)
                delay *= 2
                continue
            raise _error(resp)
        raise XAPIError(0, "", "retries exhausted")

    # --- media (v2 upload: initialize -> append chunks -> finalize) ---

    async def upload_image(self, data: bytes, mime: str = "image/jpeg") -> str:
        if self.dry_run:
            log.info("[dry-run] upload image to X (%d bytes)", len(data))
            return f"dry_{uuid.uuid4().hex[:10]}"
        init = await self.request("POST", "/2/media/upload/initialize",
                                  json={"media_type": mime, "total_bytes": len(data), "media_category": "tweet_image"})
        media_id = str(((init.json() or {}).get("data") or {}).get("id") or "")
        if not media_id:
            raise XAPIError(init.status_code, "", "media upload initialize returned no media id")
        for i, start in enumerate(range(0, len(data), CHUNK)):
            await self.request("POST", f"/2/media/upload/{media_id}/append", data={"segment_index": str(i)},
                               files={"media": ("image.jpg", data[start:start + CHUNK], "application/octet-stream")})
        fin = await self.request("POST", f"/2/media/upload/{media_id}/finalize")
        info = ((fin.json() or {}).get("data") or {}).get("processing_info") or {}
        if info.get("state") not in (None, "", "succeeded"):
            await self._wait_processed(media_id, info)
        return media_id

    async def _wait_processed(self, media_id: str, info: dict, tries: int = 20) -> None:
        for _ in range(tries):
            state = info.get("state")
            if state == "succeeded":
                return
            if state == "failed":
                raise XAPIError(0, "PROCESSING_FAILED", f"X could not process image {media_id}")
            await self._sleep(float(info.get("check_after_secs") or 2))
            resp = await self.request("GET", "/2/media/upload", params={"command": "STATUS", "media_id": media_id})
            info = ((resp.json() or {}).get("data") or {}).get("processing_info") or {"state": "succeeded"}
        raise XAPIError(0, "TIMEOUT", "X took too long to process the image. Try again later.")

    # --- posts ---

    async def create_post(self, text: str, media_ids: list[str] | None = None) -> str:
        """POST /2/tweets -> the new post's id."""
        body: dict[str, Any] = {"text": text}
        if media_ids:
            body["media"] = {"media_ids": list(media_ids)}
        if self.dry_run:
            log.info("[dry-run] create X post (%d characters, %d image(s))", len(text), len(media_ids or []))
            return f"dry_{uuid.uuid4().hex[:10]}"
        try:  # retry only 429 (nothing was created)
            resp = await self.request("POST", "/2/tweets", json=body, retry_on={429})
        except httpx.TransportError as exc:
            raise PostMayBeLiveError(0, type(exc).__name__, "no answer from X while creating the post") from exc
        except XAPIError as exc:
            if exc.status >= 500:
                raise PostMayBeLiveError(exc.status, exc.code, exc.message) from exc
            raise  # 4xx: X refused it, nothing was posted
        post_id = str(((resp.json() or {}).get("data") or {}).get("id") or "")
        if not post_id:
            raise PostMayBeLiveError(resp.status_code, "", "X accepted the post but returned no post id")
        return post_id

    async def delete_post(self, post_id: str) -> None:
        if self.dry_run:
            return
        await self.request("DELETE", f"/2/tweets/{post_id}")

    async def post_metrics(self, post_id: str) -> dict[str, int]:
        """Public numbers for one post (one paid read): likes, reposts, replies, quotes, bookmarks, impressions."""
        resp = await self.request("GET", f"/2/tweets/{post_id}", params={"tweet.fields": "public_metrics"},
                                  retries=1)
        m = ((resp.json() or {}).get("data") or {}).get("public_metrics") or {}
        keys = {"like_count": "likes", "retweet_count": "reposts", "reply_count": "replies",
                "quote_count": "quotes", "bookmark_count": "bookmarks", "impression_count": "impressions"}
        return {out: int(m[k]) for k, out in keys.items() if isinstance(m.get(k), (int, float))}

    async def aclose(self) -> None:
        await self._http.aclose()


def _wait_for(resp: httpx.Response, default: float) -> float:
    if resp.headers.get("retry-after"):
        try:
            return float(resp.headers["retry-after"])
        except ValueError:
            return default
    reset = resp.headers.get("x-rate-limit-reset")
    if reset and reset.isdigit():
        return float(min(max(int(reset) - int(time.time()), 1), 900))
    return default


def post_url(post_id: str, username: str = "") -> str:
    """Public link to a post. Without the account's @username X still resolves /i/web/status/<id>."""
    if not post_id or post_id.startswith("dry_"):
        return ""
    user = username.strip().lstrip("@")
    return f"https://x.com/{user}/status/{post_id}" if user else f"https://x.com/i/web/status/{post_id}"
