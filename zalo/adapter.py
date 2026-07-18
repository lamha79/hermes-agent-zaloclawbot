"""Zalo platform adapter for Hermes Agent — dual mode.

MODE 1 (preferred): Zalo Bot API — Telegram-style.
  Set ZALO_BOT_TOKEN (create at https://bot.zaloplatforms.com).
  Long-polling via getUpdates by default: no OA, no OAuth, no webhook,
  no HTTPS needed. Optional webhook mode via ZALO_BOT_WEBHOOK_URL.

  Zalo user -> Bot API getUpdates (long-poll)
            -> self.handle_message(event) -> Gateway Runner -> AIAgent
            -> self.send() -> Bot API sendMessage

MODE 2 (legacy): Zalo Official Account — webhook-driven.
  Used when ZALO_BOT_TOKEN is absent but OA creds are present.

  Zalo user -> Zalo OA webhook (HTTPS, via Nginx reverse proxy)
            -> local aiohttp server (this adapter)
            -> self.handle_message(event) -> Gateway Runner -> AIAgent
            -> self.send() -> Zalo CS Message API v3

Features:
  - Webhook signature verification (X-ZEvent-Signature, SHA256)
  - OAuth v4 access-token auto-refresh with rotating refresh tokens,
    persisted to ~/.hermes/zalo/tokens.json (refresh tokens are
    SINGLE-USE on Zalo — persistence is mandatory)
  - Standalone sender for out-of-process cron delivery
  - Immediate webhook ACK; agent replies are pushed asynchronously

Zalo constraints to be aware of:
  - CS (free) messages can only be sent within 48h of the user's last
    inbound message. Outside that window, sends fail — cron push to
    idle users requires paid ZNS templates (not implemented here).
  - Text message limit ~2000 chars (handled via max_message_length).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

ZALO_OAUTH_URL = "https://oauth.zaloapp.com/v4/oa/access_token"
ZALO_CS_SEND_URL = "https://openapi.zalo.me/v3.0/oa/message/cs"
ZALO_USER_DETAIL_URL = "https://openapi.zalo.me/v3.0/oa/user/detail"
ZALO_ZNS_SEND_URL = "https://business.openapi.zalo.me/message/template"

# --- Zalo Bot API (Telegram-style, token-based) ---
# Default base URL; override with ZALO_BOT_API_BASE if Zalo changes it.
ZALO_BOT_API_BASE = os.getenv(
    "ZALO_BOT_API_BASE", "https://bot-api.zapps.me"
).rstrip("/")
BOT_POLL_TIMEOUT_S = 20       # long-poll timeout per getUpdates call
BOT_POLL_ERROR_BACKOFF_S = 5  # wait after a failed poll before retrying

DEFAULT_WEBHOOK_PORT = 8647
DEFAULT_WEBHOOK_PATH = "/zalo/webhook"

TOKEN_FILE = Path(os.path.expanduser("~/.hermes/zalo/tokens.json"))

# Refresh proactively when the access token has < 10 minutes left.
TOKEN_REFRESH_MARGIN_S = 600

# Zalo error codes that mean "access token invalid/expired".
_TOKEN_ERROR_CODES = {-216, -124, -204}

# Inbound events we turn into agent messages.
_TEXT_EVENTS = {"user_send_text"}
_MEDIA_EVENTS = {
    "user_send_image": "[User sent an image]",
    "user_send_file": "[User sent a file]",
    "user_send_audio": "[User sent an audio message]",
    "user_send_video": "[User sent a video]",
    "user_send_sticker": "[User sent a sticker]",
    "user_send_location": "[User shared a location]",
    "user_send_link": "[User sent a link]",
}


# --------------------------------------------------------------------------
# Token manager (shared by live adapter and standalone cron sender)
# --------------------------------------------------------------------------

class ZaloTokenManager:
    """Manages the OAuth v4 access/refresh token pair with file persistence.

    Zalo access tokens live ~25h. Refresh tokens are single-use (each
    refresh returns a NEW refresh token, valid ~3 months), so every
    rotation must be written to disk immediately.
    """

    def __init__(self) -> None:
        self.app_id = os.getenv("ZALO_APP_ID", "").strip()
        self.app_secret = os.getenv("ZALO_APP_SECRET", "").strip()
        self._lock = asyncio.Lock()
        self._state = self._load_state()

    # -- persistence -------------------------------------------------------

    def _load_state(self) -> dict:
        if TOKEN_FILE.exists():
            try:
                state = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
                if state.get("refresh_token"):
                    return state
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("zalo: could not read token file: %s", exc)
        # First run: seed from env vars.
        return {
            "access_token": os.getenv("ZALO_ACCESS_TOKEN", "").strip(),
            "refresh_token": os.getenv("ZALO_REFRESH_TOKEN", "").strip(),
            # Unknown expiry for env-seeded token -> treat as stale soon.
            "expires_at": time.time() + TOKEN_REFRESH_MARGIN_S,
        }

    def _save_state(self) -> None:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = TOKEN_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(TOKEN_FILE)

    # -- refresh -----------------------------------------------------------

    async def _refresh(self, session: aiohttp.ClientSession) -> None:
        refresh_token = self._state.get("refresh_token", "")
        if not (self.app_id and self.app_secret and refresh_token):
            raise RuntimeError(
                "zalo: missing ZALO_APP_ID / ZALO_APP_SECRET / refresh token"
            )
        async with session.post(
            ZALO_OAUTH_URL,
            headers={
                "secret_key": self.app_secret,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "app_id": self.app_id,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            body = await resp.json(content_type=None)

        if "access_token" not in body:
            raise RuntimeError(f"zalo: token refresh failed: {body}")

        expires_in = int(body.get("expires_in", 90000))  # ~25h default
        self._state = {
            "access_token": body["access_token"],
            # Zalo rotates the refresh token on every use.
            "refresh_token": body.get("refresh_token", refresh_token),
            "expires_at": time.time() + expires_in,
        }
        self._save_state()
        logger.info("zalo: access token refreshed (expires in %ss)", expires_in)

    async def get_token(
        self, session: aiohttp.ClientSession, force: bool = False
    ) -> str:
        """Return a valid access token, refreshing if needed."""
        async with self._lock:
            stale = (
                force
                or not self._state.get("access_token")
                or time.time() >= self._state.get("expires_at", 0) - TOKEN_REFRESH_MARGIN_S
            )
            if stale:
                await self._refresh(session)
            return self._state["access_token"]


# --------------------------------------------------------------------------
# Low-level send helper (shared by adapter and standalone sender)
# --------------------------------------------------------------------------

async def _zalo_send_text(
    session: aiohttp.ClientSession,
    tokens: ZaloTokenManager,
    user_id: str,
    text: str,
) -> dict:
    """Send one CS text message; auto-retry once on token expiry."""
    for attempt in (1, 2):
        token = await tokens.get_token(session, force=(attempt == 2))
        async with session.post(
            ZALO_CS_SEND_URL,
            headers={
                "access_token": token,
                "Content-Type": "application/json",
            },
            json={
                "recipient": {"user_id": user_id},
                "message": {"text": text},
            },
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            body = await resp.json(content_type=None)

        error = int(body.get("error", 0))
        if error == 0:
            return {"success": True, "message_id": str(
                (body.get("data") or {}).get("message_id", "")
            )}
        if error in _TOKEN_ERROR_CODES and attempt == 1:
            logger.info("zalo: token rejected (%s), forcing refresh", error)
            continue
        return {"error": f"zalo error {error}: {body.get('message', '')}"}
    return {"error": "zalo: unreachable"}


# --------------------------------------------------------------------------
# ZNS fallback — paid template push for users outside the 48h CS window
# --------------------------------------------------------------------------

class ZnsConfig:
    """Reads ZNS fallback settings from env each time (so systemd restarts
    pick up .env changes without code edits)."""

    def __init__(self) -> None:
        self.enabled = (
            os.getenv("ZALO_ZNS_FALLBACK", "false").strip().lower() == "true"
        )
        self.template_id = os.getenv("ZALO_ZNS_TEMPLATE_ID", "").strip()
        self.param_key = os.getenv("ZALO_ZNS_PARAM_KEY", "message").strip()
        self.param_max_len = int(os.getenv("ZALO_ZNS_PARAM_MAX_LEN", "200"))
        # user_id -> phone map, JSON in env or file path.
        # Example: ZALO_ZNS_PHONE_MAP={"8419...userid":"84901234567"}
        # or       ZALO_ZNS_PHONE_MAP=/home/ubuntu/.hermes/zalo/phones.json
        self._phone_map = self._load_phone_map()
        self.default_phone = os.getenv("ZALO_ZNS_DEFAULT_PHONE", "").strip()

    @staticmethod
    def _load_phone_map() -> dict:
        raw = os.getenv("ZALO_ZNS_PHONE_MAP", "").strip()
        if not raw:
            return {}
        try:
            if raw.startswith("{"):
                return json.loads(raw)
            return json.loads(Path(raw).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("zalo: cannot load ZNS phone map: %s", exc)
            return {}

    def phone_for(self, user_id: str) -> str:
        return self._phone_map.get(str(user_id), "") or self.default_phone

    def ready(self) -> bool:
        return self.enabled and bool(self.template_id)


async def _zalo_send_zns(
    session: aiohttp.ClientSession,
    tokens: ZaloTokenManager,
    phone: str,
    text: str,
    zns: ZnsConfig,
) -> dict:
    """Send one ZNS template message (paid, phone-number based)."""
    # ZNS text params have a hard length cap — truncate cleanly.
    if len(text) > zns.param_max_len:
        text = text[: zns.param_max_len - 3] + "..."
    for attempt in (1, 2):
        token = await tokens.get_token(session, force=(attempt == 2))
        async with session.post(
            ZALO_ZNS_SEND_URL,
            headers={
                "access_token": token,
                "Content-Type": "application/json",
            },
            json={
                "phone": phone,
                "template_id": zns.template_id,
                "template_data": {zns.param_key: text},
                "tracking_id": f"hermes-{int(time.time())}",
            },
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            body = await resp.json(content_type=None)

        error = int(body.get("error", 0))
        if error == 0:
            return {
                "success": True,
                "message_id": str((body.get("data") or {}).get("msg_id", "")),
                "via": "zns",
            }
        if error in _TOKEN_ERROR_CODES and attempt == 1:
            continue
        return {"error": f"zns error {error}: {body.get('message', '')}"}
    return {"error": "zns: unreachable"}


async def _zalo_send_with_fallback(
    session: aiohttp.ClientSession,
    tokens: ZaloTokenManager,
    user_id: str,
    text: str,
) -> dict:
    """CS first (free); if it fails and ZNS fallback is configured, retry
    as a paid ZNS template push. This is what makes Zalo behave like
    Telegram for cron/proactive delivery."""
    result = await _zalo_send_text(session, tokens, user_id, text)
    if result.get("success"):
        return result

    zns = ZnsConfig()
    if not zns.ready():
        return result  # original CS error — no fallback configured

    phone = zns.phone_for(user_id)
    if not phone:
        result["error"] = (
            f"{result.get('error')} | ZNS fallback skipped: no phone "
            f"mapped for user_id {user_id} (set ZALO_ZNS_PHONE_MAP)"
        )
        return result

    logger.info(
        "zalo: CS send failed (%s) — falling back to ZNS for %s",
        result.get("error"), phone,
    )
    return await _zalo_send_zns(session, tokens, phone, text, zns)


def _verify_signature(raw_body: bytes, signature: str, app_id: str, secret: str) -> bool:
    """Verify X-ZEvent-Signature: mac = SHA256(appId + data + timestamp + secretKey)."""
    sig = signature.strip()
    if sig.startswith("mac="):
        sig = sig[4:]
    try:
        payload = json.loads(raw_body)
        timestamp = str(payload.get("timestamp", ""))
    except json.JSONDecodeError:
        return False
    mac = hashlib.sha256(
        app_id.encode() + raw_body + timestamp.encode() + secret.encode()
    ).hexdigest()
    return mac == sig


# --------------------------------------------------------------------------
# Zalo Bot API helpers (Telegram-style; shared by adapter and cron sender)
# --------------------------------------------------------------------------

def _bot_url(token: str, method: str) -> str:
    return f"{ZALO_BOT_API_BASE}/bot{token}/{method}"


async def _bot_api_call(
    session: aiohttp.ClientSession,
    token: str,
    method: str,
    payload: dict | None = None,
    timeout_s: int = 25,
) -> dict:
    """POST one Bot API method; returns {"ok": bool, "result"/"description"}."""
    try:
        async with session.post(
            _bot_url(token, method),
            json=payload or {},
            timeout=aiohttp.ClientTimeout(total=timeout_s),
        ) as resp:
            return await resp.json(content_type=None)
    except asyncio.TimeoutError:
        return {"ok": False, "description": f"{method}: timeout"}
    except aiohttp.ClientError as exc:
        return {"ok": False, "description": f"{method}: {exc}"}


async def _bot_send_text(
    session: aiohttp.ClientSession, token: str, chat_id: str, text: str
) -> dict:
    body = await _bot_api_call(
        session, token, "sendMessage",
        {"chat_id": str(chat_id), "text": text},
    )
    if body.get("ok"):
        result = body.get("result") or {}
        return {"success": True,
                "message_id": str(result.get("message_id", ""))}
    return {"error": f"bot sendMessage failed: {body.get('description', body)}"}


class ZaloBotAdapter(BasePlatformAdapter):
    """Zalo Bot API adapter — long-polling by default (like Telegram).

    Set ZALO_BOT_WEBHOOK_URL to switch to webhook mode instead; per Zalo
    docs, getUpdates and webhook are mutually exclusive, so the adapter
    runs exactly one of the two.
    """

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("zalo"))
        self.token = os.environ["ZALO_BOT_TOKEN"].strip()
        self.webhook_url = os.getenv("ZALO_BOT_WEBHOOK_URL", "").strip()
        self.webhook_secret = os.getenv("ZALO_BOT_WEBHOOK_SECRET", "").strip()
        self.port = int(os.getenv("ZALO_WEBHOOK_PORT", str(DEFAULT_WEBHOOK_PORT)))
        self._session: aiohttp.ClientSession | None = None
        self._poll_task: asyncio.Task | None = None
        self._runner: web.AppRunner | None = None
        self._offset: int = 0

    # -- lifecycle ---------------------------------------------------------

    async def connect(self, **kwargs) -> bool:
        self._session = aiohttp.ClientSession()

        me = await _bot_api_call(self._session, self.token, "getMe")
        if not me.get("ok"):
            logger.error("zalo-bot: getMe failed: %s", me.get("description"))
            await self._session.close()
            self._session = None
            return False
        info = me.get("result") or {}
        logger.info(
            "zalo-bot: authenticated as %s (id=%s)",
            info.get("account_name") or info.get("display_name") or "?",
            info.get("id", "?"),
        )

        if self.webhook_url:
            ok = await self._start_webhook_mode()
        else:
            # Polling mode: make sure no stale webhook blocks getUpdates.
            await _bot_api_call(self._session, self.token, "deleteWebhook")
            self._poll_task = asyncio.create_task(self._poll_loop())
            logger.info("zalo-bot: long-polling started (getUpdates)")
            ok = True

        if ok:
            self._mark_connected()
        return ok

    async def disconnect(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._session:
            await self._session.close()
            self._session = None
        self._mark_disconnected()

    # -- polling mode --------------------------------------------------------

    async def _poll_loop(self) -> None:
        while True:
            try:
                body = await _bot_api_call(
                    self._session, self.token, "getUpdates",
                    {"timeout": BOT_POLL_TIMEOUT_S},
                    timeout_s=BOT_POLL_TIMEOUT_S + 15,
                )
                if not body.get("ok"):
                    desc = str(body.get("description", ""))
                    if "timeout" in desc.lower():
                        continue  # empty long-poll — normal, loop again
                    logger.warning("zalo-bot: getUpdates error: %s", desc)
                    await asyncio.sleep(BOT_POLL_ERROR_BACKOFF_S)
                    continue
                result = body.get("result")
                # Zalo Bot API returns a single update object (not a list,
                # no update_id). Normalize to a list either way.
                if isinstance(result, dict):
                    updates = [result]
                elif isinstance(result, list):
                    updates = result
                else:
                    updates = []
                for update in updates:
                    if isinstance(update, dict):
                        await self._process_update(update)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("zalo-bot: poll loop error")
                await asyncio.sleep(BOT_POLL_ERROR_BACKOFF_S)

    # -- webhook mode ----------------------------------------------------------

    async def _start_webhook_mode(self) -> bool:
        app = web.Application()
        path = "/" + self.webhook_url.split("://", 1)[-1].split("/", 1)[-1] \
            if "/" in self.webhook_url.split("://", 1)[-1] else "/zalo/webhook"
        app.router.add_post(path, self._on_bot_webhook)
        app.router.add_get(path, lambda r: web.Response(text="ok"))
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", self.port).start()

        payload = {"url": self.webhook_url}
        if self.webhook_secret:
            payload["secret_token"] = self.webhook_secret
        body = await _bot_api_call(
            self._session, self.token, "setWebhook", payload
        )
        if not body.get("ok"):
            logger.error("zalo-bot: setWebhook failed: %s", body.get("description"))
            return False
        logger.info("zalo-bot: webhook mode on %s (local port %s)",
                    self.webhook_url, self.port)
        return True

    async def _on_bot_webhook(self, request: web.Request) -> web.Response:
        if self.webhook_secret:
            got = request.headers.get("X-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(got, self.webhook_secret):
                return web.Response(status=403, text="bad secret")
        try:
            update = await request.json()
        except json.JSONDecodeError:
            return web.Response(status=400, text="bad json")
        asyncio.create_task(self._process_update(update))
        return web.Response(text="ok")

    # -- shared inbound ------------------------------------------------------

    async def _process_update(self, update: dict) -> None:
        try:
            message = update.get("message") or {}
            text = message.get("text", "")
            chat = message.get("chat") or {}
            sender = message.get("from") or {}
            chat_id = str(chat.get("id") or sender.get("id") or "")
            if not chat_id or not text:
                return
            user_name = (
                sender.get("display_name")
                or sender.get("account_name")
                or str(sender.get("id", chat_id))
            )
            chat_type = "group" if chat.get("chat_type") == "GROUP" else "dm"
            source = self.build_source(
                chat_id=chat_id,
                chat_name=user_name if chat_type == "dm" else str(chat.get("id")),
                chat_type=chat_type,
                user_id=str(sender.get("id", chat_id)),
                user_name=user_name,
            )
            event = MessageEvent(
                text=text,
                message_type=MessageType.TEXT,
                source=source,
                message_id=str(message.get("message_id", "")),
            )
            await self.handle_message(event)
        except Exception:
            logger.exception("zalo-bot: failed to process update")

    # -- outbound ------------------------------------------------------------

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        if not self._session:
            return SendResult(success=False, error="zalo-bot: not connected")
        result = await _bot_send_text(self._session, self.token, chat_id, content)
        if result.get("success"):
            return SendResult(success=True, message_id=result.get("message_id", ""))
        logger.error("zalo-bot: %s", result.get("error"))
        return SendResult(success=False, error=result.get("error", "unknown"))

    async def get_chat_info(self, chat_id):
        return {"name": str(chat_id), "type": "dm"}


# --------------------------------------------------------------------------
# OA Adapter (legacy mode)
# --------------------------------------------------------------------------

class ZaloAdapter(BasePlatformAdapter):
    """Webhook-driven Zalo OA adapter."""

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("zalo"))
        extra = config.extra or {}
        self.port = int(
            os.getenv("ZALO_WEBHOOK_PORT")
            or extra.get("webhook_port", DEFAULT_WEBHOOK_PORT)
        )
        self.path = (
            os.getenv("ZALO_WEBHOOK_PATH")
            or extra.get("webhook_path", DEFAULT_WEBHOOK_PATH)
        )
        self.verify_sig = (
            os.getenv("ZALO_VERIFY_SIGNATURE", "true").strip().lower() != "false"
        )
        self.tokens = ZaloTokenManager()
        self._session: aiohttp.ClientSession | None = None
        self._runner: web.AppRunner | None = None
        self._user_names: dict[str, str] = {}  # user_id -> display_name cache

    # -- lifecycle ---------------------------------------------------------

    async def connect(self, **kwargs) -> bool:
        self._session = aiohttp.ClientSession()

        # Fail fast if OAuth credentials are broken.
        try:
            await self.tokens.get_token(self._session)
        except Exception as exc:
            logger.error("zalo: cannot obtain access token: %s", exc)
            await self._session.close()
            self._session = None
            return False

        app = web.Application()
        app.router.add_post(self.path, self._on_webhook)
        app.router.add_get(self.path, self._on_verify_get)  # Zalo domain check
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self.port)
        await site.start()

        logger.info("zalo: webhook listening on 0.0.0.0:%s%s", self.port, self.path)
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._session:
            await self._session.close()
            self._session = None
        self._mark_disconnected()

    # -- webhook handlers ----------------------------------------------------

    async def _on_verify_get(self, request: web.Request) -> web.Response:
        # Zalo pings the URL when you save the webhook in the dev console.
        return web.Response(text="ok")

    async def _on_webhook(self, request: web.Request) -> web.Response:
        raw = await request.read()

        if self.verify_sig:
            sig = request.headers.get("X-ZEvent-Signature", "")
            if not _verify_signature(
                raw, sig, self.tokens.app_id, self.tokens.app_secret
            ):
                logger.warning("zalo: webhook signature verification FAILED")
                return web.Response(status=403, text="bad signature")

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return web.Response(status=400, text="bad json")

        # ACK immediately; process in the background. Agent runs can take
        # minutes — never reply inline in the webhook response window.
        asyncio.create_task(self._process_event(payload))
        return web.Response(text="ok")

    async def _process_event(self, payload: dict) -> None:
        try:
            event_name = payload.get("event_name", "")
            sender = payload.get("sender") or {}
            user_id = str(sender.get("id", ""))
            if not user_id:
                return  # OA-originated or system event — ignore

            message = payload.get("message") or {}
            if event_name in _TEXT_EVENTS:
                text = message.get("text", "")
            elif event_name in _MEDIA_EVENTS:
                # Attach URLs when Zalo provides them so the agent can fetch.
                urls = [
                    att.get("payload", {}).get("url", "")
                    for att in message.get("attachments", [])
                    if att.get("payload", {}).get("url")
                ]
                text = _MEDIA_EVENTS[event_name]
                if urls:
                    text += " " + " ".join(urls)
            else:
                return  # follow/unfollow/tag events etc. — ignore for now

            if not text:
                return

            user_name = await self._get_user_name(user_id)
            source = self.build_source(
                chat_id=user_id,
                chat_name=user_name,
                chat_type="dm",  # Zalo OA CS conversations are 1-1
                user_id=user_id,
                user_name=user_name,
            )
            event = MessageEvent(
                text=text,
                message_type=MessageType.TEXT,
                source=source,
                message_id=str(message.get("msg_id", "")),
            )
            await self.handle_message(event)
        except Exception:
            logger.exception("zalo: failed to process inbound event")

    async def _get_user_name(self, user_id: str) -> str:
        if user_id in self._user_names:
            return self._user_names[user_id]
        name = user_id
        try:
            token = await self.tokens.get_token(self._session)
            async with self._session.get(
                ZALO_USER_DETAIL_URL,
                headers={"access_token": token},
                params={"data": json.dumps({"user_id": user_id})},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                body = await resp.json(content_type=None)
            if int(body.get("error", -1)) == 0:
                name = (body.get("data") or {}).get("display_name") or user_id
        except Exception:
            pass  # name lookup is cosmetic — never block message handling
        self._user_names[user_id] = name
        return name

    # -- outbound ------------------------------------------------------------

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        if not self._session:
            return SendResult(success=False, error="zalo: not connected")
        result = await _zalo_send_with_fallback(
            self._session, self.tokens, str(chat_id), content
        )
        if result.get("success"):
            return SendResult(success=True, message_id=result.get("message_id", ""))
        logger.error("zalo: send failed: %s", result.get("error"))
        return SendResult(success=False, error=result.get("error", "unknown"))

    async def get_chat_info(self, chat_id):
        return {"name": await self._get_user_name(str(chat_id)), "type": "dm"}


# --------------------------------------------------------------------------
# Standalone cron sender (runs OUTSIDE the gateway process)
# --------------------------------------------------------------------------

async def _standalone_send(
    pconfig,
    chat_id,
    message,
    *,
    thread_id=None,
    media_files=None,
    force_document=False,
):
    """Ephemeral send for `hermes cron run` when the gateway is a separate
    process. Bot API mode (ZALO_BOT_TOKEN): plain sendMessage — no 48h
    window, works Telegram-style. OA mode: tries free CS first, then the
    paid ZNS template fallback if configured."""
    bot_token = os.getenv("ZALO_BOT_TOKEN", "").strip()
    async with aiohttp.ClientSession() as session:
        if bot_token:
            return await _bot_send_text(
                session, bot_token, str(chat_id), str(message)
            )
        tokens = ZaloTokenManager()
        return await _zalo_send_with_fallback(
            session, tokens, str(chat_id), str(message)
        )


# --------------------------------------------------------------------------
# Plugin registration
# --------------------------------------------------------------------------

def check_requirements() -> bool:
    """Only stdlib + aiohttp needed; aiohttp ships with Hermes."""
    return True


def _bot_mode() -> bool:
    return bool(os.getenv("ZALO_BOT_TOKEN", "").strip())


def _make_adapter(cfg):
    """Pick Bot API mode when ZALO_BOT_TOKEN is set; else legacy OA mode."""
    return ZaloBotAdapter(cfg) if _bot_mode() else ZaloAdapter(cfg)


def validate_config(config) -> bool:
    if _bot_mode():
        return True
    have_oauth = bool(os.getenv("ZALO_APP_ID") and os.getenv("ZALO_APP_SECRET"))
    have_token = bool(
        os.getenv("ZALO_REFRESH_TOKEN")
        or os.getenv("ZALO_ACCESS_TOKEN")
        or TOKEN_FILE.exists()
    )
    return have_oauth and have_token


def _env_enablement() -> dict | None:
    """Auto-enable the platform when env vars are present."""
    if not validate_config(None):
        return None
    seed: dict = {"mode": "bot" if _bot_mode() else "oa"}
    if not _bot_mode():
        seed.update({
            "webhook_port": os.getenv("ZALO_WEBHOOK_PORT", str(DEFAULT_WEBHOOK_PORT)),
            "webhook_path": os.getenv("ZALO_WEBHOOK_PATH", DEFAULT_WEBHOOK_PATH),
        })
    home = os.getenv("ZALO_HOME_CHAT_ID", "").strip()
    if home:
        seed["home_channel"] = {"chat_id": home, "name": "Zalo Home"}
    return seed


def register(ctx):
    """Plugin entry point — called by the Hermes plugin system."""
    ctx.register_platform(
        name="zalo",
        label="Zalo",
        adapter_factory=_make_adapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        required_env=[],  # validated dynamically: bot token OR OA creds
        install_hint=(
            "Easiest: create a bot at https://bot.zaloplatforms.com and set "
            "ZALO_BOT_TOKEN. Legacy OA mode: set ZALO_APP_ID, "
            "ZALO_APP_SECRET, ZALO_REFRESH_TOKEN."
        ),
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="ZALO_HOME_CHAT_ID",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="ZALO_ALLOWED_USERS",
        allow_all_env="ZALO_ALLOW_ALL_USERS",
        max_message_length=2000,
        platform_hint=(
            "You are chatting via Zalo. Respond in plain text only — Zalo "
            "does NOT render markdown (no **bold**, no code blocks, no "
            "headers). Keep responses concise; messages over 2000 "
            "characters are split. Most users are Vietnamese — match the "
            "user's language."
        ),
        emoji="💙",
    )
