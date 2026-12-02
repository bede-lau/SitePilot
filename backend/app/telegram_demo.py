"""Private-chat interview demo backed by the same sample data and design engine as the web demo."""

import asyncio
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request as ApiRequest, build_opener

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.models import InspectionReport, Project
from app.seed import seed
from app.services.feasibility_engine import run_feasibility_for_project

logger = logging.getLogger("uvicorn.error")
WEBHOOK_PATH = "/webhook/telegram"
MAX_UPDATE_BYTES = 64 * 1024
SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,256}")
TOKEN_PATTERN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_]{1,32}")
HTTPS_ORIGIN_PATTERN = re.compile(r"https://[A-Za-z0-9.-]+(?::(?:443|8443))?")
HELP = (
    "SitePilot · solar feasibility demo\n"
    "Explore a sample Malaysian rooftop project with the SitePilot design engine.\n\n"
    "/status — project and installation progress\n"
    "/inspection — latest sample roof inspection\n"
    "/feasibility — run the 34-panel sample\n"
    "/feasibility 36 — compare a design that fails a check\n\n"
    "All records are sample data. Results are feasibility estimates for installer confirmation."
)


class TelegramError(Exception):
    """A provider failure that can be logged without credentials or chat data."""

    def __init__(self, status: int | None = None):
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BotApi:
    def __init__(self, token: str, origin: str):
        self._base = f"{origin}/bot{token}"
        self._opener = build_opener(NoRedirect())

    async def call(self, method: str, **payload):
        return await asyncio.to_thread(self._request, method, payload)

    def _request(self, method: str, payload: dict):
        request = ApiRequest(
            f"{self._base}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with self._opener.open(request, timeout=5) as response:
                data = json.loads(response.read(128 * 1024))
        except HTTPError as error:
            raise TelegramError(error.code) from None
        except (OSError, ValueError):
            raise TelegramError() from None
        if not isinstance(data, dict) or data.get("ok") is not True or "result" not in data:
            raise TelegramError(data.get("error_code") if isinstance(data, dict) else None)
        return data["result"]


class Chat(BaseModel):
    id: int = Field(strict=True, gt=-(2**52), lt=2**52)
    type: str


class Message(BaseModel):
    chat: Chat
    text: str | None = None


class Update(BaseModel):
    update_id: int = Field(strict=True, ge=0)
    message: Message | None = None


def webhook_url() -> str | None:
    origin = os.getenv("TELEGRAM_WEBHOOK_BASE_URL", "").rstrip("/")
    if not origin:
        domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
        origin = f"https://{domain}" if domain else ""
    return f"{origin}{WEBHOOK_PATH}" if HTTPS_ORIGIN_PATTERN.fullmatch(origin) else None


async def register_webhook(bot: BotApi, target: str, secret: str) -> tuple[str, str | None]:
    try:
        info = await bot.call("getWebhookInfo")
    except TelegramError as error:
        if error.status in (401, 404):
            logger.warning("Telegram demo bot token was rejected")
            return "invalid_bot_token", None
        logger.warning("Telegram demo could not check the current webhook")
        return "registration_failed", None

    try:
        existing = info.get("url") if isinstance(info, dict) else None
        if not isinstance(existing, str):
            raise TelegramError
        if existing and existing != target:
            logger.warning("Telegram demo inactive because this bot already has a different webhook")
            return "webhook_conflict", None
        identity = await bot.call("getMe")
        username = identity.get("username") if isinstance(identity, dict) else None
        if not isinstance(username, str) or not USERNAME_PATTERN.fullmatch(username):
            raise TelegramError
        registered = await bot.call(
            "setWebhook", url=target, secret_token=secret, allowed_updates=["message"], max_connections=4,
        )
        if registered is not True:
            raise TelegramError
        logger.info("Telegram demo webhook ready for @%s", username)
        return "active", username
    except TelegramError:
        logger.warning("Telegram demo webhook registration failed")
        return "registration_failed", None


async def reply_for(db: AsyncSession, project_id: int, username: str, text: str) -> str | None:
    if len(text) > 160:
        return None
    words = text.split(maxsplit=1)
    if not words:
        return None
    command, _, mention = words[0].lower().partition("@")
    if mention and mention != username.lower():
        return None
    arguments = words[1] if len(words) > 1 else ""
    if command not in ("/status", "/project", "/inspection", "/feasibility"):
        return HELP

    project = await db.get(Project, project_id)
    if command in ("/status", "/project", "/inspection"):
        inspection = await db.scalar(
            select(InspectionReport).where(InspectionReport.project_id == project_id)
            .order_by(InspectionReport.created_at.desc()).limit(1),
        )
        if command == "/inspection":
            if inspection is None:
                return f"{project.name}\nNo sample inspections on file."
            findings = "\n".join(f"• {issue}" for issue in inspection.issues) or "No issues recorded."
            return (
                f"{project.name} · sample roof inspection\n"
                f"{inspection.panels_detected} panels detected · {inspection.panels_with_issues} with issues\n"
                f"Installation progress: {inspection.completion_pct:.0f}%\n\n{findings}"
            )
        summary = f"{project.name}\nSample site · {project.site_location}\nStatus: {project.status.title()} · {project.total_panels} planned panels"
        if inspection is not None:
            summary += f"\nLatest sample inspection: {inspection.panels_detected} detected, {inspection.panels_with_issues} with issues."
        return summary
    if arguments and (not re.fullmatch(r"[0-9]{1,4}", arguments) or not 1 <= int(arguments) <= 5000):
        return "Enter a panel count from 1 to 5000, such as /feasibility 34 or /feasibility 36."
    count = int(arguments) if arguments else 34
    result = (await run_feasibility_for_project(db, project_id=project_id, panel_count=count, persist=False)).results
    sizing = result["strings"]
    lines = [
        f"{project.name} · {count} panels",
        f"{result['status'].upper()} · confidence {result['confidence']['score']}/100",
        f"Layout: {sizing['config_label']} · {result['array']['actual_kwp']:g} kWp",
    ]
    for warning in result["warnings"][:3]:
        lines.append(f"• {warning['message']}")
    lines.append("Sample estimate for installer confirmation.")
    return "\n".join(lines)


def create_app(bot_api_origin: str = "https://api.telegram.org") -> FastAPI:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await seed(database_engine=engine, session_factory=sessions, public_demo=True)
            async with sessions() as db:
                app.state.project_id = await db.scalar(
                    select(Project.id).where(Project.monthly_consumption_kwh.is_not(None)).order_by(Project.id).limit(1),
                )
            if app.state.project_id is None:
                raise RuntimeError("Telegram demo could not load a sample project")
            app.state.bot = None
            app.state.username = None
            token = os.getenv("TELEGRAM_BOT_TOKEN", "")
            secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
            target = webhook_url()
            if not token or not secret or not target:
                app.state.webhook_status = "unconfigured"
            elif not TOKEN_PATTERN.fullmatch(token) or not SECRET_PATTERN.fullmatch(secret):
                app.state.webhook_status = "invalid_configuration"
            else:
                bot = BotApi(token, bot_api_origin)
                status, username = await register_webhook(bot, target, secret)
                if status == "registration_failed":
                    await asyncio.sleep(0.5)
                    status, username = await register_webhook(bot, target, secret)
                app.state.webhook_status = status
                app.state.username = username
                if status == "active":
                    app.state.secret = secret.encode("ascii")
                    app.state.bot = bot
            yield
        finally:
            await engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def health():
        return {"status": "ok", "mode": "telegram-demo", "webhook": app.state.webhook_status, "bot_username": app.state.username}

    @app.post(WEBHOOK_PATH)
    async def webhook(request: Request):
        if app.state.bot is None:
            raise HTTPException(status_code=503, detail="Telegram demo webhook is inactive.")
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode("latin-1")
        if not hmac.compare_digest(supplied, app.state.secret):
            raise HTTPException(status_code=403, detail="Invalid webhook secret.")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_UPDATE_BYTES:
                raise HTTPException(status_code=413, detail="Telegram update is too large.")
            body.extend(chunk)
        try:
            update = Update.model_validate_json(body)
        except ValidationError:
            raise HTTPException(status_code=422, detail="Invalid Telegram update.") from None
        message = update.message
        if message is None or message.chat.type != "private" or message.chat.id <= 0 or message.text is None:
            return {"ok": True}
        async with sessions() as db:
            reply = await reply_for(db, app.state.project_id, app.state.username, message.text)
        if reply:
            try:
                await app.state.bot.call("sendMessage", chat_id=message.chat.id, text=reply)
            except TelegramError:
                logger.warning("Telegram demo could not send a reply")
                raise HTTPException(status_code=502, detail="Telegram reply failed.") from None
        return {"ok": True}

    return app


app = create_app()
