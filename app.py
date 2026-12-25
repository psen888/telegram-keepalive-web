#!/usr/bin/env python3
"""Web UI for managing your own Telegram sessions.

- Admin password required (ADMIN_PASSWORD).
- Add accounts in the browser: phone -> login code -> optional 2FA password.
- Keeps sessions online and watches Telegram service chat 777000.
- If a new-device login code arrives, displays it in the web UI for the owner.
  It does not request a replacement code.
Codes are kept only in memory for display, never written to disk or logs.
"""
import asyncio
import base64
import io
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from telethon import TelegramClient, events, functions, types
from telethon.errors import (
    CodeInvalidError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("telegram-web")

def _is_placeholder(value: str) -> bool:
    return not value or value.lower().startswith(("replace", "change_me", "your_"))


try:
    API_ID = int(os.environ["TG_API_ID"])
except (KeyError, ValueError):
    raise RuntimeError("TG_API_ID must be set to your numeric api_id") from None
API_HASH = os.environ.get("TG_API_HASH", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
COOKIE_SECRET = os.getenv("COOKIE_SECRET", "")
if API_ID == 123456 or _is_placeholder(API_HASH):
    raise RuntimeError("TG_API_ID / TG_API_HASH still contain placeholder values")
if len(ADMIN_PASSWORD) < 12 or _is_placeholder(ADMIN_PASSWORD):
    raise RuntimeError("ADMIN_PASSWORD must be a real password of at least 12 characters")
if len(COOKIE_SECRET) < 32 or _is_placeholder(COOKIE_SECRET):
    raise RuntimeError("COOKIE_SECRET must be a random string of at least 32 characters")
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "0") == "1"
ACCOUNTS_FILE = Path(os.getenv("ACCOUNTS_FILE", "data/accounts.json"))
SESSION_DIR = Path(os.getenv("SESSION_DIR", "data/sessions"))
CODE_RE = re.compile(r"(?:login code|verification code|your code|验证码|登录代码)[:：\s]*(\d{5,6})\b", re.I)
CODE_HINT = re.compile(r"(login code|verification code|your code|验证码|登录代码)", re.I)
NAME_RE = re.compile(r"[A-Za-z0-9_-]+")

app = FastAPI(title="Telegram 挂机版")


@dataclass
class Account:
    name: str
    phone: str
    client: TelegramClient = None
    online: bool = False
    user_id: int = None
    latest_code: str = ""
    latest_code_at: float = 0
    last_event: str = ""
    pending_code_hash: str = ""
    pending_password: bool = False
    need_email_code: bool = False
    avatar_bytes: bytes = b""
    avatar_at: float = 0.0
    email_code_future: object = None
    own_login_until: float = 0
    qr_login: object = None
    qr_expires: float = 0
    qr_task: object = None


accounts: dict[str, Account] = {}
_login_failures: dict[str, deque] = {}


def save_accounts() -> None:
    ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = [{"name": a.name, "phone": a.phone} for a in accounts.values()]
    tmp = ACCOUNTS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(ACCOUNTS_FILE)


def load_accounts() -> None:
    if not ACCOUNTS_FILE.exists():
        return
    for item in json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8")):
        accounts[item["name"]] = Account(name=item["name"], phone=item["phone"])


def _token_key() -> bytes:
    # Bind the login cookie to the current admin password as well as the
    # cookie secret, so changing ADMIN_PASSWORD in .env (and restarting)
    # immediately invalidates every previously issued login cookie instead
    # of leaving them valid for up to 7 days.
    pw_digest = hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest()
    return f"{COOKIE_SECRET}:{pw_digest}".encode()


def make_token() -> str:
    exp = str(int(time.time()) + 7 * 86400)
    sig = hmac.new(_token_key(), exp.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def authed(request: Request) -> bool:
    token = request.cookies.get("admin", "")
    if "." not in token:
        return False
    exp, sig = token.split(".", 1)
    expected = hmac.new(_token_key(), exp.encode(), hashlib.sha256).hexdigest()
    return exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, expected)


def require_auth(request: Request) -> None:
    if not authed(request):
        raise HTTPException(401, "未登录")


def public(a: Account) -> dict:
    if a.latest_code and time.time() - a.latest_code_at > 600:
        a.latest_code = ""
        a.latest_code_at = 0
        if a.online and a.last_event == "检测到新设备登录验证码":
            a.last_event = "在线"
    return {
        "name": a.name,
        "phone": a.phone,
        "online": a.online,
        "user_id": a.user_id,
        "latest_code": a.latest_code,
        "latest_code_at": a.latest_code_at,
        "last_event": a.last_event,
        "pending_password": a.pending_password,
        "need_email_code": a.need_email_code,
    }



def attach_handler(a: Account) -> None:
    @a.client.on(events.NewMessage(from_users=777000))
    @a.client.on(events.MessageEdited(from_users=777000))
    async def on_service(event, a=a):
        text = event.raw_text or ""
        if not CODE_HINT.search(text):
            return
        match = CODE_RE.search(text)
        code = match.group(1) if match else ""
        if code:
            a.latest_code = code
            a.latest_code_at = time.time()
        a.last_event = "检测到新设备登录验证码"
        log.info("[%s] login code received msg_id=%s date=%s", a.name, getattr(event, "id", None), getattr(event, "date", None))
        async def _sync_latest(a=a):
            await asyncio.sleep(5)
            try:
                async for msg in a.client.iter_messages(777000, limit=3):
                    text = msg.raw_text or ""
                    if not CODE_HINT.search(text):
                        continue
                    if time.time() - msg.date.timestamp() > 600:
                        break
                    m = CODE_RE.search(text)
                    if m and m.group(1) != a.latest_code:
                        a.latest_code = m.group(1)
                        a.latest_code_at = msg.date.timestamp()
                        log.info("[%s] login code synced to newest msg_id=%s", a.name, msg.id)
                    break
            except Exception:
                pass
        asyncio.create_task(_sync_latest())


async def connect_account(a: Account) -> None:
    SESSION_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    if a.client is None:
        a.client = TelegramClient(str(SESSION_DIR / a.name), API_ID, API_HASH)
        attach_handler(a)
    if not a.client.is_connected():
        await a.client.connect()
    a.online = await a.client.is_user_authorized()
    if a.online:
        me = await a.client.get_me()
        a.user_id = me.id
        if getattr(me, "phone", None):
            a.phone = "+" + me.phone
        a.last_event = a.last_event or "在线"


async def keepalive_loop() -> None:
    while True:
        await asyncio.sleep(300)
        for a in list(accounts.values()):
            try:
                if a.online and a.client:
                    await a.client.get_me()
            except Exception:
                a.online = False
                log.exception("[%s] keepalive failed", a.name)


@app.on_event("startup")
async def startup() -> None:
    load_accounts()
    for a in accounts.values():
        try:
            await connect_account(a)
        except Exception:
            log.exception("[%s] connect failed", a.name)
    asyncio.create_task(keepalive_loop())


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTML


@app.post("/api/login")
async def login(request: Request, payload: dict):
    client_ip = request.client.host if request.client else "unknown"
    failures = _login_failures.setdefault(client_ip, deque())
    now = time.monotonic()
    while failures and now - failures[0] > 600:
        failures.popleft()
    if len(failures) >= 10:
        raise HTTPException(429, "登录失败次数过多，请 10 分钟后再试")
    if not hmac.compare_digest(str(payload.get("password", "")), ADMIN_PASSWORD):
        failures.append(now)
        raise HTTPException(401, "管理员密码错误")
    failures.clear()
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        "admin", make_token(), httponly=True, samesite="strict",
        secure=COOKIE_SECURE, max_age=7 * 86400,
    )
    return resp


@app.post("/api/logout")
async def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("admin")
    return resp


@app.get("/api/accounts")
async def list_accounts(request: Request):
    require_auth(request)
    for a in accounts.values():
        if not a.online and a.client and a.client.is_connected():
            try:
                if await a.client.is_user_authorized():
                    await _finish_login(a)
            except Exception:
                pass
    return [public(a) for a in accounts.values()]


@app.post("/api/accounts")
async def add_account(request: Request, payload: dict):
    require_auth(request)
    name = str(payload.get("name", "")).strip()
    phone = str(payload.get("phone", "")).strip()
    if not NAME_RE.fullmatch(name):
        raise HTTPException(400, "名称只能包含字母、数字、下划线和连字符")
    if not re.fullmatch(r"\+\d{7,15}", phone):
        raise HTTPException(400, "手机号必须带国家区号，例如 +15551234567")
    a = accounts.get(name) or Account(name=name, phone=phone)
    a.phone = phone
    accounts[name] = a
    save_accounts()
    await connect_account(a)
    if a.online:
        return {"ok": True, "already_online": True, "account": public(a)}
    try:
        sent = await a.client.send_code_request(phone)
    except FloodWaitError as exc:
        raise HTTPException(429, f"Telegram 限流，需等待 {exc.seconds} 秒") from exc
    except PhoneNumberInvalidError as exc:
        raise HTTPException(400, "手机号无效，请检查国家区号和号码") from exc
    except Exception as exc:
        log.exception("[%s] send_code_request failed", name)
        raise HTTPException(502, f"发送验证码失败：{type(exc).__name__}") from exc
    a.pending_code_hash = sent.phone_code_hash
    a.own_login_until = time.time() + 300
    a.last_event = "登录验证码已发送"
    return {"ok": True, "need_code": True, "account": public(a)}


@app.post("/api/accounts/{name}/verify")
async def verify_account(name: str, request: Request, payload: dict):
    require_auth(request)
    a = accounts.get(name)
    if not a:
        raise HTTPException(404, "账号不存在")
    await connect_account(a)
    code = str(payload.get("code", "")).strip()
    password = str(payload.get("password", ""))
    try:
        if await a.client.is_user_authorized():
            return await _finish_login(a)
        if a.pending_password:
            await a.client.sign_in(password=password)
        else:
            await a.client.sign_in(phone=a.phone, code=code, phone_code_hash=a.pending_code_hash)
    except SessionPasswordNeededError:
        a.pending_password = True
        return {"ok": False, "need_password": True, "message": "需要输入两步验证密码"}
    except PhoneCodeInvalidError as exc:
        raise HTTPException(400, "验证码错误") from exc
    except PhoneCodeExpiredError as exc:
        raise HTTPException(400, "验证码已过期，请重新发送") from exc
    except PasswordHashInvalidError as exc:
        raise HTTPException(400, "两步验证密码错误") from exc
    except FloodWaitError as exc:
        raise HTTPException(429, f"Telegram 限流，需等待 {exc.seconds} 秒") from exc
    a.pending_password = False
    a.online = True
    me = await a.client.get_me()
    a.user_id = me.id
    if getattr(me, "phone", None):
        a.phone = "+" + me.phone
    a.last_event = "登录成功，在线守护中"
    a.latest_code = ""
    a.latest_code_at = 0
    return {"ok": True, "account": public(a)}



def _qr_image_data_url(url: str) -> str:
    import qrcode
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


async def _finish_login(a: Account) -> dict:
    a.pending_password = False
    a.qr_login = None
    a.online = True
    me = await a.client.get_me()
    a.user_id = me.id
    if getattr(me, "phone", None):
        a.phone = "+" + me.phone
    a.last_event = "登录成功，在线守护中"
    a.latest_code = ""
    a.latest_code_at = 0
    save_accounts()
    return {"ok": True, "status": "online", "account": public(a)}



async def _qr_background_wait(a: Account) -> None:
    # Wait server-side, independent of browser polling, so a scanned login
    # completes even if the page stops polling or is refreshed.
    for _ in range(20):
        if a.qr_login is None or a.online:
            return
        try:
            await a.qr_login.wait(timeout=30)
            await _finish_login(a)
            return
        except SessionPasswordNeededError:
            a.pending_password = True
            a.last_event = "扫码成功，等待两步验证密码"
            return
        except (asyncio.TimeoutError, TimeoutError):
            try:
                if await a.client.is_user_authorized():
                    await _finish_login(a)
                    return
                await a.qr_login.recreate()
                a.qr_expires = a.qr_login.expires.timestamp() if getattr(a.qr_login, "expires", None) else time.time() + 30
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("[%s] qr recreate failed", a.name)
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("[%s] qr background wait failed", a.name)
            return


@app.post("/api/accounts/qr/start")
async def qr_start(request: Request, payload: dict):
    require_auth(request)
    name = str(payload.get("name", "")).strip()
    if not NAME_RE.fullmatch(name):
        raise HTTPException(400, "名称只能包含字母、数字、下划线和连字符")
    a = accounts.get(name) or Account(name=name, phone="")
    accounts[name] = a
    save_accounts()
    await connect_account(a)
    if a.online:
        return {"ok": True, "status": "online", "account": public(a)}
    try:
        a.qr_login = await a.client.qr_login()
    except FloodWaitError as exc:
        raise HTTPException(429, f"Telegram 限流，需等待 {exc.seconds} 秒") from exc
    except Exception as exc:
        log.exception("[%s] qr_login failed", name)
        raise HTTPException(502, f"生成二维码失败：{type(exc).__name__}") from exc
    a.qr_expires = a.qr_login.expires.timestamp() if getattr(a.qr_login, "expires", None) else time.time() + 30
    a.last_event = "等待扫码登录"
    if a.qr_task and not a.qr_task.done():
        a.qr_task.cancel()
    a.qr_task = asyncio.create_task(_qr_background_wait(a))
    return {"ok": True, "status": "waiting", "qr_image": _qr_image_data_url(a.qr_login.url), "expires_at": a.qr_expires}


@app.post("/api/accounts/qr/wait")
async def qr_wait(request: Request, payload: dict):
    require_auth(request)
    name = str(payload.get("name", "")).strip()
    a = accounts.get(name)
    if not a:
        raise HTTPException(404, "账号不存在")
    password = str(payload.get("password", "")) if payload.get("submit") else ""
    try:
        if a.online or (a.client and await a.client.is_user_authorized()):
            return await _finish_login(a)
    except Exception:
        pass
    if a.pending_password:
        if not password:
            return {"ok": False, "status": "need_password", "message": "需要输入两步验证密码"}
        try:
            await a.client.sign_in(password=password)
        except PasswordHashInvalidError:
            return {"ok": False, "status": "wrong_password", "message": "两步验证密码错误，请重新输入"}
        return await _finish_login(a)
    if a.qr_login is None:
        return {"ok": False, "status": "expired", "message": "二维码已过期，请重新生成"}
    return {"ok": True, "status": "waiting", "qr_image": _qr_image_data_url(a.qr_login.url), "expires_at": a.qr_expires}


def get_online_account(name: str) -> Account:
    a = accounts.get(name)
    if not a:
        raise HTTPException(404, "账号不存在")
    return a


@app.get("/api/accounts/{name}/devices")
async def list_devices(name: str, request: Request):
    require_auth(request)
    a = get_online_account(name)
    await connect_account(a)
    if not a.online:
        raise HTTPException(400, "账号未登录")
    result = await a.client(functions.account.GetAuthorizationsRequest())
    devices = []
    for d in result.authorizations:
        devices.append({
            "hash": str(d.hash),
            "current": bool(getattr(d, "current", False)),
            "device_model": getattr(d, "device_model", ""),
            "platform": getattr(d, "platform", ""),
            "system_version": getattr(d, "system_version", ""),
            "app_name": getattr(d, "app_name", ""),
            "app_version": getattr(d, "app_version", ""),
            "date_created": d.date_created.isoformat() if getattr(d, "date_created", None) else "",
            "date_active": d.date_active.isoformat() if getattr(d, "date_active", None) else "",
            "ip": getattr(d, "ip", ""),
            "country": getattr(d, "country", ""),
            "region": getattr(d, "region", ""),
        })
    return devices


@app.post("/api/accounts/{name}/devices/kick")
async def kick_device(name: str, request: Request, payload: dict):
    require_auth(request)
    a = get_online_account(name)
    await connect_account(a)
    try:
        device_hash = int(str(payload.get("hash", "")))
    except ValueError:
        raise HTTPException(400, "设备标识无效") from None
    await a.client(functions.account.ResetAuthorizationRequest(hash=device_hash))
    a.last_event = "已踢出一个登录设备"
    return {"ok": True}


@app.post("/api/accounts/{name}/devices/kick-others")
async def kick_other_devices(name: str, request: Request):
    require_auth(request)
    a = get_online_account(name)
    await connect_account(a)
    await a.client(functions.auth.ResetAuthorizationsRequest())
    a.last_event = "已踢出全部其他登录设备"
    return {"ok": True}



@app.get("/api/accounts/{name}/avatar")
async def get_avatar(name: str, request: Request):
    require_auth(request)
    a = get_online_account(name)
    await connect_account(a)
    if not a.online:
        raise HTTPException(404, "账号未登录")
    if a.avatar_bytes and time.time() - a.avatar_at < 3600:
        return Response(a.avatar_bytes, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})
    if not a.avatar_bytes and time.time() - a.avatar_at < 60:
        return Response(bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6360000000020001e221bc330000000049454e44ae426082"), media_type="image/png", headers={"Cache-Control": "private, max-age=60"})
    try:
        me = await asyncio.wait_for(a.client.get_me(), timeout=10)
        data = await asyncio.wait_for(
            a.client.download_profile_photo(me, file=bytes, download_big=False), timeout=15
        ) if me else None
    except Exception:
        log.exception("[%s] download avatar failed", name)
        data = None
    a.avatar_at = time.time()
    if not data:
        a.avatar_bytes = b""
        return Response(bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6360000000020001e221bc330000000049454e44ae426082"), media_type="image/png", headers={"Cache-Control": "private, max-age=60"})
    a.avatar_bytes = data
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/accounts/{name}/username")
async def get_username(name: str, request: Request):
    require_auth(request)
    a = get_online_account(name)
    await connect_account(a)
    if not a.online:
        raise HTTPException(400, "账号未登录")
    me = await a.client.get_me()
    return {"username": (me.username or "") if me else ""}


@app.post("/api/accounts/{name}/username")
async def update_username(name: str, request: Request, payload: dict):
    require_auth(request)
    a = get_online_account(name)
    await connect_account(a)
    if not a.online:
        raise HTTPException(400, "账号未登录")
    username = str(payload.get("username", "")).strip().lstrip("@")
    if username and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username):
        raise HTTPException(400, "用户名需 5-32 位，以字母开头，只能含字母、数字、下划线")
    try:
        if username:
            available = await a.client(functions.account.CheckUsernameRequest(username=username))
            if not available:
                raise HTTPException(400, "该用户名已被占用或不可用")
        me = await a.client(functions.account.UpdateUsernameRequest(username=username))
    except HTTPException:
        raise
    except FloodWaitError as exc:
        raise HTTPException(429, f"Telegram 限流，需等待 {exc.seconds} 秒") from exc
    except Exception as exc:
        log.exception("[%s] update username failed", name)
        raise HTTPException(502, f"修改用户名失败：{type(exc).__name__}") from exc
    a.last_event = "用户名已修改" if username else "用户名已清空"
    return {"ok": True, "username": (me.username or "") if me else username}


@app.post("/api/accounts/{name}/security")
async def update_security(name: str, request: Request, payload: dict):
    """Modify recovery email and/or 2FA password.

    If an email is supplied, Telegram sends a code to it; this request waits
    while the UI polls need_email_code and posts the code to /email-code.
    """
    require_auth(request)
    a = get_online_account(name)
    await connect_account(a)
    if not a.online:
        raise HTTPException(400, "账号未登录")
    current_password = str(payload.get("current_password", "")) or None
    new_password = str(payload.get("new_password", ""))
    hint = str(payload.get("hint", ""))
    email = str(payload.get("email", "")).strip() or None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(400, "邮箱格式不正确")
    if new_password:
        new_value = new_password
    elif current_password:
        new_value = current_password  # redo same password to update email/hint
    else:
        raise HTTPException(400, "请填写新两步验证密码；只改邮箱时也要填当前密码")

    async def email_code_callback(length: int) -> str:
        a.need_email_code = True
        a.last_event = "邮箱验证码已发送，请在网页填写"
        a.email_code_future = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(a.email_code_future, timeout=300)
        finally:
            a.need_email_code = False
            a.email_code_future = None

    try:
        await a.client.edit_2fa(
            current_password=current_password,
            new_password=new_value,
            hint=hint,
            email=email,
            email_code_callback=email_code_callback if email else None,
        )
    except PasswordHashInvalidError as exc:
        raise HTTPException(400, "当前两步验证密码错误") from exc
    except (CodeInvalidError, asyncio.TimeoutError) as exc:
        # Telegram applies the password settings before asking for the
        # email confirmation code, so they may already have changed.
        raise HTTPException(
            400, "邮箱验证码错误或超时；两步验证密码可能已更新，"
                 "请用新密码确认后再重试邮箱") from exc
    except FloodWaitError as exc:
        raise HTTPException(429, f"Telegram 限流，需等待 {exc.seconds} 秒") from exc
    except Exception as exc:
        log.exception("[%s] update security failed", name)
        raise HTTPException(502, f"修改邮箱/两步验证失败：{type(exc).__name__}") from exc
    a.last_event = "邮箱/两步验证已更新"
    return {"ok": True, "account": public(a)}


@app.post("/api/accounts/{name}/email-code")
async def submit_email_code(name: str, request: Request, payload: dict):
    require_auth(request)
    a = get_online_account(name)
    code = str(payload.get("code", "")).strip()
    if not code:
        raise HTTPException(400, "请输入邮箱验证码")
    if a.email_code_future and not a.email_code_future.done():
        a.email_code_future.set_result(code)
        return {"ok": True}
    raise HTTPException(400, "当前没有等待中的邮箱验证码")


@app.delete("/api/accounts/{name}")
async def delete_account(name: str, request: Request):
    require_auth(request)
    a = accounts.pop(name, None)
    if not a:
        raise HTTPException(404, "账号不存在")
    save_accounts()
    try:
        if a.client:
            await a.client.log_out()
    except Exception:
        pass
    for suffix in (".session", ".session-journal"):
        p = SESSION_DIR / f"{name}{suffix}"
        if p.exists():
            p.unlink()
    return {"ok": True}


HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telegram 挂机版</title>
<style>
body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:radial-gradient(circle at 8% 4%,rgba(253,230,138,.75),transparent 36%),radial-gradient(circle at 92% 6%,rgba(199,210,254,.85),transparent 40%),linear-gradient(135deg,#f7f5ff,#eef1fb);color:#0f172a}
.wrap{max-width:1040px;margin:0 auto;padding:22px}
.card{background:#fff;border-radius:24px;box-shadow:0 12px 35px rgba(15,23,42,.06);padding:20px;margin-bottom:16px}
h1{margin:0 0 6px;font-size:32px}.muted{color:#64748b;font-weight:600}
input{padding:12px 14px;border:1px solid #dbe3f0;border-radius:14px;font-size:16px;margin:4px;box-sizing:border-box;min-width:240px}.modal input{width:calc(50% - 12px)}@media(max-width:640px){.modal input{width:calc(100% - 12px)}}
button{padding:12px 20px;border:0;border-radius:999px;background:#0f172a;color:#fff;font-weight:800;cursor:pointer;margin:4px}
button.light{background:#fff8e1;color:#0f172a;border:1px solid rgba(251,191,36,.45)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}
.code{font-size:52px;font-weight:900;letter-spacing:6px;color:#c2410c;margin:10px 0}
.badge{display:inline-block;padding:4px 10px;border-radius:999px;background:#dcfce7;color:#15803d;font-weight:800;font-size:13px}
.badge.off{background:#fee2e2;color:#b91c1c}
.modal-backdrop{display:none;position:fixed;inset:0;background:rgba(15,23,42,.45);backdrop-filter:blur(4px);z-index:50;align-items:center;justify-content:center;padding:18px}
.modal{background:#fff;border-radius:26px;box-shadow:0 24px 60px rgba(15,23,42,.25);max-width:860px;width:100%;max-height:92vh;overflow:auto;padding:24px}
.modal-head{display:flex;justify-content:space-between;align-items:center;gap:16px}
.card-hint{position:absolute;top:14px;right:16px;color:#000;font-weight:900;font-size:16px}.avatar{width:64px;height:64px;border-radius:50%;object-fit:cover;background:#e2e8f0;display:block;margin-bottom:8px}.avatar-sm{width:44px;height:44px;border-radius:50%;object-fit:cover;background:#e2e8f0}.account-card{position:relative;cursor:pointer;transition:transform .15s,box-shadow .15s}.account-card:hover{transform:translateY(-2px);box-shadow:0 18px 42px rgba(15,23,42,.12)}
</style></head><body><div class="wrap">
<div style="padding:6px 6px 14px"><h1>Telegram 挂机版</h1><div class="muted">保持账号在线；收到新设备登录验证码时显示在这里。</div></div>
<div class="card" id="loginCard"><h2>管理员登录</h2><input id="adminPassword" type="password" placeholder="管理员密码"><button onclick="adminLogin()">登录</button></div>
<div id="app" style="display:none">
<div class="card"><h2>添加 / 登录账号</h2>
<div style="display:flex;gap:24px;flex-wrap:wrap;align-items:flex-start">
<div style="min-width:320px">
<div><input id="acctName" placeholder="名称" style="width:170px;min-width:0"><input id="acctPhone" placeholder="+15551234567" style="width:170px;min-width:0">
<button onclick="addAccount()">发送登录验证码</button></div>
<div style="margin-top:10px"><input id="acctCode" placeholder="验证码" style="width:170px;min-width:0"><input id="acctPassword" type="password" placeholder="两步验证密码" style="width:170px;min-width:0">
<button onclick="verifyAccount()">确认登录</button></div><div class="muted" id="msg"></div>
</div>
<div id="qrBox" style="text-align:center;flex:1;align-self:flex-start;margin-top:-54px">
<img id="qrImg" alt="" style="width:130px;height:130px;background:#fff;padding:8px;border-radius:16px;border:1px solid #e2e8f0">
<div class="muted" id="qrHint" style="white-space:nowrap;font-size:17px;font-weight:900;color:#0f172a">填写名称后自动生成扫码登录二维码</div>
</div>
</div></div>
<div class="grid" id="accounts"></div>
<div class="modal-backdrop" id="manageModal" onclick="if(event.target===this)closeManage()"><div class="modal"><div class="modal-head"><img class="avatar-sm" id="manageAvatar" alt="" onerror="this.style.display='none'"><h2 id="manageTitle" style="flex:1">账号管理</h2><button class="light" onclick="closeManage()">关闭</button></div>
<div><button onclick="loadDevices()">显示登录设备</button><button class="light" onclick="kickOthers()">踢出全部其他设备</button></div>
<div id="devices" class="muted" style="margin:12px 0"></div>
<h3>修改用户名</h3><div class="muted" id="curUsername"></div><div class="muted">留空确认可清空用户名</div><input id="newUsername" placeholder="新用户名（不带 @）"><button onclick="updateUsername()">确认修改用户名</button>
<h3>修改邮箱 / 两步验证</h3><div class="muted">只改邮箱时新密码可留空；密码提示留空会清空原提示</div>
<input id="cur2fa" type="password" placeholder="当前两步验证密码">
<input id="new2fa" type="password" placeholder="新两步验证密码">
<input id="hint2fa" placeholder="密码提示">
<input id="email2fa" placeholder="恢复邮箱">
<button onclick="updateSecurity()">保存邮箱/两步验证</button>
<div id="emailCodeBox" style="display:none;margin-top:10px"><input id="emailCode" placeholder="邮箱验证码"><button onclick="submitEmailCode()">提交邮箱验证码</button></div>
<div class="muted" id="manageMsg"></div></div></div></div>

</div></div>
<script>
let currentName='';const $=id=>document.getElementById(id);const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path,opt={}){const r=await fetch(path,{headers:{'Content-Type':'application/json'},...opt});const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.detail||'请求失败');return d}
async function adminLogin(){try{await api('/api/login',{method:'POST',body:JSON.stringify({password:$('adminPassword').value})});showApp()}catch(e){alert(e.message)}}
async function showApp(){$('loginCard').style.display='none';$('app').style.display='block';loadAccounts();setInterval(loadAccounts,2000)}
function fmtPhone(ph){if(!ph)return'';const d=String(ph).replace(/\D/g,'');const codes=['1242','1246','1264','1268','1284','1340','1345','1441','1473','1649','1664','1670','1671','1684','1721','1758','1767','1784','1787','1809','1829','1849','1868','1869','1876','1939','852','853','855','856','880','886','960','961','962','963','964','965','966','967','968','970','971','972','973','974','975','976','977','992','993','994','995','996','998','373','374','375','376','377','378','380','381','382','383','385','386','387','389','420','421','423','350','351','352','353','354','355','356','357','358','359','370','371','372','211','212','213','216','218','220','221','222','223','224','225','226','227','228','229','230','231','232','233','234','235','236','237','238','239','240','241','242','243','244','245','246','248','249','250','251','252','253','254','255','256','257','258','260','261','262','263','264','265','266','267','268','269','290','291','297','298','299','500','501','502','503','504','505','506','507','508','509','590','591','592','593','594','595','596','597','598','599','670','672','673','674','675','676','677','678','679','680','681','682','683','685','686','687','688','689','690','691','692','20','27','30','31','32','33','34','36','39','40','41','43','44','45','46','47','48','49','51','52','53','54','55','56','57','58','60','61','62','63','64','65','66','81','82','84','86','90','91','92','93','94','95','98','7','1'];
for(const c of codes){if(d.startsWith(c)&&d.length>c.length)return '+'+c+' '+d.slice(c.length)}return '+'+d}
let lastAccountsJson='';async function loadAccounts(){try{const list=await api('/api/accounts');const sig=JSON.stringify(list);if(sig===lastAccountsJson)return;lastAccountsJson=sig;$('emailCodeBox').style.display=list.some(a=>a.name===selectedAccount&&a.need_email_code)?'block':'none';$('accounts').innerHTML=list.map(a=>`<div class="card account-card" onclick="openManage('${esc(a.name)}')"><div class="card-hint">点击卡片管理账号</div><img class="avatar" src="/api/accounts/${encodeURIComponent(a.name)}/avatar" alt="" data-retry="0" onerror="retryAvatar(this,'${esc(a.name)}')"><h3>${esc(a.name)}</h3><div class="muted">${esc(fmtPhone(a.phone))}</div><span class="badge ${a.online?'':'off'}">${a.online?'在线':'未登录'}</span><div class="code"><span style="font-size:20px;letter-spacing:0;vertical-align:middle">验证码</span> ${esc(a.latest_code||'-----')}</div>${a.latest_code&&a.latest_code_at?`<div class="muted">收到时间 ${new Date(a.latest_code_at*1000).toLocaleString()}</div>`:''}${a.last_event&&!['在线','登录成功，在线守护中'].includes(a.last_event)?`<div class="muted">${esc(a.last_event)}</div>`:''}<button class="light" onclick="event.stopPropagation();copyCode('${esc(a.latest_code)}')">复制验证码</button><button class="light" onclick="event.stopPropagation();delAccount('${esc(a.name)}')">退出并删除</button></div>`).join('')}catch(e){}}
async function addAccount(){currentName=$('acctName').value.trim();try{const d=await api('/api/accounts',{method:'POST',body:JSON.stringify({name:currentName,phone:$('acctPhone').value.trim()})});$('msg').textContent=d.already_online?'账号已在线':'验证码已发送到 Telegram，请填写后确认登录';loadAccounts()}catch(e){alert(e.message)}}
async function verifyAccount(){currentName=currentName||$('acctName').value.trim();try{const d=await api(`/api/accounts/${currentName}/verify`,{method:'POST',body:JSON.stringify({code:$('acctCode').value.trim(),password:$('acctPassword').value})});$('msg').textContent=d.need_password?'请输入两步验证密码后再次确认':'登录成功';if(!d.need_password)location.reload();else loadAccounts()}catch(e){alert(e.message)}}
let qrPolling=false,qrPwValue='',qrPwAt=0;
async function qrAdd(){currentName=$('acctName').value.trim();if(!currentName){alert('请先填写名称');return}
 try{const d=await api('/api/accounts/qr/start',{method:'POST',body:JSON.stringify({name:currentName})});
 if(d.status==='online'){$('msg').textContent='账号已在线';loadAccounts();return}
 $('qrImg').src=d.qr_image;$('qrHint').textContent='用手机 Telegram「设置 → 设备 → 扫码登录」扫描';$('msg').textContent='等待扫码…';qrPoll()}catch(e){alert(e.message)}}
async function qrPoll(){if(qrPolling)return;qrPolling=true;
 while(qrPolling){try{const d=await api('/api/accounts/qr/wait',{method:'POST',body:JSON.stringify({name:currentName,password:''})});
 if(d.qr_image)$('qrImg').src=d.qr_image;
 if(d.status==='online'){$('msg').textContent='扫码登录成功';qrPolling=false;location.reload();break}
 if(d.status==='need_password'){$('msg').innerHTML='<b style="color:#dc2626;font-size:18px">扫码成功！请在上方「两步验证密码」框输入密码，然后点「确认登录」</b>';$('acctPassword').focus();$('acctPassword').style.border='2px solid #dc2626';await new Promise(r=>setTimeout(r,2000));continue}
 if(d.status==='expired'){$('msg').textContent='二维码已过期，请重新点扫码添加';qrPolling=false;break}
 await new Promise(r=>setTimeout(r,2000));
 }catch(e){await new Promise(r=>setTimeout(r,2000));continue}}}
async function delAccount(n){if(confirm('退出并删除 '+n+'？')){await api(`/api/accounts/${n}`,{method:'DELETE'});location.reload()}}

let selectedAccount='';function manageAccount(){return selectedAccount}function clearManageInputs(){['newUsername','cur2fa','new2fa','hint2fa','email2fa','emailCode'].forEach(id=>$(id).value='');$('curUsername').textContent='';$('emailCodeBox').style.display='none';$('manageMsg').textContent=''}function openManage(n){selectedAccount=n;clearManageInputs();$('devices').textContent='正在读取登录设备…';$('manageTitle').textContent='账号管理 · '+n;const av=$('manageAvatar');av.style.display='block';av.src='/api/accounts/'+encodeURIComponent(n)+'/avatar';$('manageModal').style.display='flex';loadDevices();loadUsername()}function closeManage(){$('manageModal').style.display='none';clearManageInputs()}
async function loadDevices(){try{const list=await api(`/api/accounts/${manageAccount()}/devices`);$('devices').innerHTML=list.map(d=>`<div style="border:1px solid #e2e8f0;border-radius:16px;padding:12px;margin:8px 0"><b>${esc(d.device_model||d.platform||'未知设备')}</b> ${d.current?'<span class="badge">当前设备</span>':''}<br>${esc(d.app_name||'')} ${esc(d.app_version||'')} · ${esc(d.system_version||'')}<br>IP ${esc(d.ip||'')} · ${esc(d.country||'')} ${esc(d.region||'')}<br>登录 ${esc(d.date_created||'')} · 活跃 ${esc(d.date_active||'')}<br>${d.current?'':`<button class="light" onclick="kickDevice('${esc(d.hash)}')">踢出此设备</button>`}</div>`).join('')||'无设备'}catch(e){$('devices').textContent=e.message}}
async function kickDevice(h){if(confirm('踢出此设备？')){try{await api(`/api/accounts/${manageAccount()}/devices/kick`,{method:'POST',body:JSON.stringify({hash:h})});$('manageMsg').textContent='已踢出此设备';loadDevices()}catch(e){alert(e.message)}}}
async function kickOthers(){if(confirm('踢出全部其他设备？当前守护 session 会保留。')){try{await api(`/api/accounts/${manageAccount()}/devices/kick-others`,{method:'POST',body:'{}'});$('manageMsg').textContent='已踢出全部其他设备';loadDevices()}catch(e){alert(e.message)}}}
async function loadUsername(){try{const d=await api(`/api/accounts/${manageAccount()}/username`);$('curUsername').textContent=d.username?('当前用户名：@'+d.username):'当前未设置用户名'}catch(e){$('curUsername').textContent=''}}
async function updateUsername(){try{const d=await api(`/api/accounts/${manageAccount()}/username`,{method:'POST',body:JSON.stringify({username:$('newUsername').value.trim()})});$('manageMsg').textContent=d.username?('用户名已修改为 @'+d.username):'用户名已清空';loadUsername()}catch(e){alert(e.message)}}
async function updateSecurity(){$('manageMsg').textContent='正在保存；如填写邮箱，请查收邮箱验证码';try{await api(`/api/accounts/${manageAccount()}/security`,{method:'POST',body:JSON.stringify({current_password:$('cur2fa').value,new_password:$('new2fa').value,hint:$('hint2fa').value,email:$('email2fa').value.trim()})});$('cur2fa').value='';$('new2fa').value='';$('emailCode').value='';$('manageMsg').textContent='邮箱/两步验证已更新'}catch(e){$('cur2fa').value='';$('new2fa').value='';alert(e.message)}}
async function submitEmailCode(){try{await api(`/api/accounts/${manageAccount()}/email-code`,{method:'POST',body:JSON.stringify({code:$('emailCode').value.trim()})});$('manageMsg').textContent='邮箱验证码已提交'}catch(e){alert(e.message)}}
function retryAvatar(img,name){const n=+img.dataset.retry+1;img.dataset.retry=n;if(n>6){img.style.display='none';return}setTimeout(()=>{img.src='/api/accounts/'+encodeURIComponent(name)+'/avatar?t='+Date.now()},5000)}
function copyCode(c){if(c)navigator.clipboard.writeText(c)}
let qrAutoTimer=null,qrAutoName='';
$('acctPassword').addEventListener('input',()=>{if($('msg').textContent.includes('密码错误'))$('msg').textContent=''});
$('acctName').addEventListener('input',()=>{clearTimeout(qrAutoTimer);const n=$('acctName').value.trim();if(!n||n===qrAutoName)return;qrAutoTimer=setTimeout(()=>{qrAutoName=n;qrAdd()},900)});
api('/api/accounts').then(showApp).catch(()=>{});
</script></body></html>"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
