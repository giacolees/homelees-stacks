"""Authelia-backed session authentication for homelees Telegram bot.

Security layers:
1. Public unlock URL lives on *.homelees.party (NetBird private IP only).
2. Caddy enforces Authelia two_factor (passkey / 2FA) and strips spoofed headers.
3. Callback server binds strictly to loopback (127.0.0.1:8787 on host).
4. Caddy injects X-Bot-Auth-Secret, verified in constant time.
5. Single-use 2-minute nonce bound 1-to-1 to Telegram user_id <-> Authelia Remote-User
   (+ admins group check).
6. Sessions live in memory only with short TTL and immediate /lock revocation.
"""
import asyncio
import hmac
import html
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional
from urllib.parse import parse_qs, urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application

log = logging.getLogger("homelees-bot.auth")

NONCE_TTL = 120
RATE_WINDOW = 60
RATE_MAX_CALLS = 15


def parse_user_map(raw: str) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        uid_s, uname = entry.split(":", 1)
        uid_s, uname = uid_s.strip(), uname.strip().lower()
        if uid_s and uname:
            mapping[int(uid_s)] = uname
    return mapping


@dataclass
class PendingAuth:
    tg_user_id: int
    chat_id: int
    expected_user: str
    resume_fn: Optional[Callable[[], Awaitable[None]]]
    prompt_msg_id: Optional[int]
    command_label: str
    expires_at: float


class AuthManager:
    def __init__(self) -> None:
        self.user_map: dict[int, str] = parse_user_map(os.environ.get("TG_USER_MAP", ""))
        self.shared_secret: str = os.environ.get("BOT_AUTH_SECRET", "").strip()
        self.listen_port: int = int(os.environ.get("AUTH_LISTEN_PORT", "8787"))
        self.public_url: str = os.environ.get("AUTH_PUBLIC_URL", "").strip()
        self.session_ttl: int = int(os.environ.get("AUTH_SESSION_TTL", "900"))
        self.bot_username: str = os.environ.get("BOT_USERNAME", "homelees_bot").lstrip("@")

        self.sessions: dict[int, float] = {}
        self.pending: dict[str, PendingAuth] = {}
        self._rate_hits: dict[int, list[float]] = {}
        self._server: Optional[asyncio.AbstractServer] = None
        self._app: Optional[Application] = None

    @property
    def configured(self) -> bool:
        return bool(self.user_map and self.shared_secret and self.public_url)

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self.pending.items() if v.expires_at <= now]
        for k in expired:
            del self.pending[k]

    def is_unlocked(self, user_id: int) -> bool:
        exp = self.sessions.get(user_id, 0.0)
        if exp > time.monotonic():
            return True
        self.sessions.pop(user_id, None)
        return False

    def remaining_seconds(self, user_id: int) -> int:
        rem = int(self.sessions.get(user_id, 0.0) - time.monotonic())
        return max(0, rem)

    def lock(self, user_id: int) -> bool:
        was = self.is_unlocked(user_id)
        self.sessions.pop(user_id, None)
        for k in [n for n, p in self.pending.items() if p.tg_user_id == user_id]:
            del self.pending[k]
        return was

    def check_rate_limit(self, user_id: int) -> bool:
        now = time.monotonic()
        hits = [t for t in self._rate_hits.get(user_id, []) if now - t < RATE_WINDOW]
        if len(hits) >= RATE_MAX_CALLS:
            self._rate_hits[user_id] = hits
            return False
        hits.append(now)
        self._rate_hits[user_id] = hits
        return True

    async def start_unlock(
        self,
        update: Update,
        resume_fn: Optional[Callable[[], Awaitable[None]]] = None,
        command_label: str = "",
    ) -> None:
        self._prune()
        u = update.effective_user
        chat = update.effective_chat
        if not u or not chat:
            return
        if not self.configured:
            await update.effective_message.reply_text(
                "⚠️ Authelia session auth is not configured.", parse_mode=ParseMode.HTML
            )
            return
        expected = self.user_map.get(u.id)
        if not expected:
            log.warning("auth denied: tg_user=%s (%s) not in TG_USER_MAP", u.id, u.username)
            await update.effective_message.reply_text(
                "🚫 Your Telegram account is not mapped to an Authelia admin user.",
                parse_mode=ParseMode.HTML,
            )
            return

        nonce = secrets.token_urlsafe(32)
        url = f"{self.public_url}?nonce={nonce}"
        btn_text = "🔓 Unlock & Run" if resume_fn else "🔓 Authenticate via Authelia"
        label_note = f" to run <code>{html.escape(command_label)}</code>" if command_label else ""
        msg = await update.effective_message.reply_text(
            f"🔒 Session locked. Authenticate via Authelia (NetBird){label_note}.\n"
            f"<i>Link expires in 2 minutes.</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(btn_text, url=url)]]),
            disable_web_page_preview=True,
        )
        self.pending[nonce] = PendingAuth(
            tg_user_id=u.id,
            chat_id=chat.id,
            expected_user=expected,
            resume_fn=resume_fn,
            prompt_msg_id=msg.message_id,
            command_label=command_label,
            expires_at=time.monotonic() + NONCE_TTL,
        )
        log.info("AUTH CHALLENGE tg_user=%s expected=%s cmd=%r", u.id, expected, command_label)

    async def ensure_authenticated(
        self,
        update: Update,
        resume_fn: Callable[[], Awaitable[None]],
        command_label: str = "",
        step_up: bool = False,
    ) -> bool:
        """Returns True if caller can proceed immediately; False if unlock prompt was sent."""
        u = update.effective_user
        if not u:
            return False
        if not self.check_rate_limit(u.id):
            target = update.effective_message
            if target:
                await target.reply_text("⏳ Rate limit reached. Please wait a minute.")
            return False
        if not step_up and self.is_unlocked(u.id):
            return True
        await self.start_unlock(update, resume_fn=resume_fn, command_label=command_label)
        return False

    # ------------------------------------------------- loopback HTTP callback
    async def start_server(self, app: Application) -> None:
        self._app = app
        self._server = await asyncio.start_server(self._handle_http, "0.0.0.0", self.listen_port)
        log.info("auth callback server listening on 0.0.0.0:%d", self.listen_port)

    async def stop_server(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _send_http(
        self,
        writer: asyncio.StreamWriter,
        status: str,
        body: str,
        content_type: str = "text/html; charset=utf-8",
    ) -> None:
        data = body.encode("utf-8")
        headers = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(data)}\r\n"
            f"Cache-Control: no-store\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(headers + data)
        await writer.drain()

    def _html_page(self, title: str, message: str, redirect_tg: bool = False) -> str:
        tg_app = f"tg://resolve?domain={self.bot_username}"
        tg_web = f"https://t.me/{self.bot_username}"
        redir = (
            f'<meta http-equiv="refresh" content="0;url={tg_app}">'
            f"<script>setTimeout(function(){{window.location={tg_app!r};}},150);</script>"
            if redirect_tg
            else ""
        )
        btn = (
            f'<p><a class="btn" href="{tg_web}">Open @{html.escape(self.bot_username)} in Telegram</a></p>'
            if redirect_tg
            else ""
        )
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"{redir}<title>{html.escape(title)}</title>"
            "<style>body{font-family:system-ui,sans-serif;background:#111;color:#eee;"
            "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:1rem;}"
            ".card{max-width:420px;background:#1b1d24;border:1px solid #303443;border-radius:12px;"
            "padding:1.5rem;text-align:center;}a.btn{display:inline-block;margin-top:1rem;"
            "padding:.75rem 1.25rem;background:#3b82f6;color:#fff;text-decoration:none;"
            "border-radius:8px;font-weight:600;}</style></head>"
            f"<body><div class='card'><h2>{html.escape(title)}</h2><p>{html.escape(message)}</p>{btn}</div></body></html>"
        )

    async def _complete_unlock(self, pending: PendingAuth, authelia_user: str) -> None:
        if not self._app:
            return
        mins = max(1, self.session_ttl // 60)
        status_text = f"🔓 Authenticated as <b>{html.escape(authelia_user)}</b> (session active for {mins} min)."
        if pending.prompt_msg_id:
            try:
                await self._app.bot.edit_message_text(
                    chat_id=pending.chat_id,
                    message_id=pending.prompt_msg_id,
                    text=status_text,
                    parse_mode=ParseMode.HTML,
                )
            except Exception as e:
                log.debug("could not edit unlock prompt message: %s", e)
                await self._app.bot.send_message(
                    chat_id=pending.chat_id, text=status_text, parse_mode=ParseMode.HTML
                )
        else:
            await self._app.bot.send_message(
                chat_id=pending.chat_id, text=status_text, parse_mode=ParseMode.HTML
            )

        if pending.resume_fn:
            try:
                await pending.resume_fn()
            except Exception as e:
                log.exception("error resuming command after unlock: %s", e)
                await self._app.bot.send_message(
                    chat_id=pending.chat_id,
                    text=f"⚠️ Failed to run pending command: <code>{html.escape(str(e))}</code>",
                    parse_mode=ParseMode.HTML,
                )

    async def _handle_http(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            if len(raw) > 8192:
                await self._send_http(writer, "431 Request Header Fields Too Large", "Too large", "text/plain")
                return
            lines = raw.decode("iso-8859-1", errors="replace").split("\r\n")
            if not lines:
                return
            parts = lines[0].split()
            if len(parts) < 2:
                await self._send_http(writer, "400 Bad Request", "Bad request", "text/plain")
                return
            method, target = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            parsed = urlsplit(target)
            if method == "GET" and parsed.path == "/health":
                await self._send_http(writer, "200 OK", "ok", "text/plain")
                return

            if method != "GET" or parsed.path != "/unlock":
                await self._send_http(writer, "404 Not Found", "Not found", "text/plain")
                return

            # 1. Verify shared secret injected by Caddy
            got_secret = headers.get("x-bot-auth-secret", "")
            if not self.shared_secret or not hmac.compare_digest(got_secret, self.shared_secret):
                log.warning("AUTH REJECT bad/missing X-Bot-Auth-Secret")
                await self._send_http(writer, "403 Forbidden", self._html_page("Forbidden", "Unauthorized request."))
                return

            # 2. Extract and consume single-use nonce
            self._prune()
            qs = parse_qs(parsed.query)
            nonce = (qs.get("nonce") or [""])[0].strip()
            pending = self.pending.pop(nonce, None) if nonce else None
            if not pending or pending.expires_at <= time.monotonic():
                log.warning("AUTH REJECT invalid/expired nonce")
                await self._send_http(
                    writer,
                    "410 Gone",
                    self._html_page(
                        "Link Expired",
                        "This unlock link has expired or was already used. Return to Telegram and run your command again.",
                        redirect_tg=True,
                    ),
                )
                return

            # 3. Verify 1-to-1 Authelia user binding + admins group
            remote_user = headers.get("remote-user", "").strip().lower()
            remote_groups = {
                g.strip().lower() for g in headers.get("remote-groups", "").split(",") if g.strip()
            }
            if not remote_user or remote_user != pending.expected_user or "admins" not in remote_groups:
                log.warning(
                    "AUTH REJECT user mismatch: remote_user=%r expected=%r groups=%s tg_user=%s",
                    remote_user,
                    pending.expected_user,
                    sorted(remote_groups),
                    pending.tg_user_id,
                )
                await self._send_http(
                    writer,
                    "403 Forbidden",
                    self._html_page(
                        "User Mismatch",
                        f"Signed in as '{remote_user or 'unknown'}', expected '{pending.expected_user}' (admins).",
                    ),
                )
                return

            # 4. Unlock session & schedule pending command
            self.sessions[pending.tg_user_id] = time.monotonic() + self.session_ttl
            log.info(
                "AUTH UNLOCK tg_user=%s authelia_user=%s ttl=%ds cmd=%r",
                pending.tg_user_id,
                remote_user,
                self.session_ttl,
                pending.command_label,
            )
            asyncio.create_task(self._complete_unlock(pending, remote_user))
            await self._send_http(
                writer,
                "200 OK",
                self._html_page(
                    "Authenticated",
                    f"Unlocked as {remote_user}. Returning to Telegram now...",
                    redirect_tg=True,
                ),
            )
        except asyncio.IncompleteReadError:
            pass
        except asyncio.TimeoutError:
            pass
        except Exception as e:
            log.exception("auth callback http error: %s", e)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
