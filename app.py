import asyncio
from datetime import datetime
import hashlib
import hmac
import io
import json
import os
import random
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import xlsxwriter

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

import database as db
from soop_connector import SoopConnector

BASE_DIR = Path(__file__).resolve().parent
EXCEL_DIR = BASE_DIR / "EXCEL"
SECRET_FILE = BASE_DIR / ".session_secret"
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _load_or_create_secret() -> str:
    env_secret = os.environ.get("SOOP_EXCEL_SECRET")
    if env_secret:
        return env_secret
    if SECRET_FILE.exists():
        return SECRET_FILE.read_text(encoding="utf-8").strip()
    secret = secrets.token_hex(32)
    SECRET_FILE.write_text(secret, encoding="utf-8")
    return secret


SESSION_SECRET = _load_or_create_secret()
COOKIE_NAME = "soop_excel_session"


def sign_session(username: str) -> str:
    sig = hmac.new(SESSION_SECRET.encode("utf-8"), username.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{username}.{sig}"


def verify_session(token: Optional[str]) -> Optional[str]:
    if not token or "." not in token:
        return None
    username, sig = token.rsplit(".", 1)
    expected = hmac.new(SESSION_SECRET.encode("utf-8"), username.encode("utf-8"), hashlib.sha256).hexdigest()
    if hmac.compare_digest(sig, expected):
        return username
    return None


def get_current_user(request: Request) -> Optional[str]:
    return verify_session(request.cookies.get(COOKIE_NAME))


def require_user(request: Request) -> str:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    return user


class ConnectionManager:
    def __init__(self) -> None:
        self.clients: Set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def broadcast(self, payload: Dict[str, Any]) -> None:
        if not self.clients:
            return
        msg = json.dumps(payload, ensure_ascii=False)
        dead: List[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


ws_manager = ConnectionManager()


def build_snapshot() -> Dict[str, Any]:
    return {
        "type": "snapshot",
        "state": db.get_all_state(),
        "members": db.list_members(),
        "teams": db.get_team_totals(),
        "donations": db.list_donations(limit=500),
        "pladan": db.get_pladan_summary(limit=200),
        "soop": soop_client.get_status(),
    }


async def broadcast_snapshot(event: Optional[Dict[str, Any]] = None) -> None:
    snap = build_snapshot()
    if event:
        snap["event"] = event
    await ws_manager.broadcast(snap)


def match_member(members: List[Dict[str, Any]], _selected_id: str, note: str) -> Optional[Dict[str, Any]]:
    # Keyword match in note/chat if provided; otherwise remain '미지정'
    if note:
        lowered = note.lower()
        for m in members:
            kws = [k.strip().lower() for k in (m.get("keyword") or "").split(",") if k.strip()]
            kws.append(m["name"].lower())
            if any(k in lowered for k in kws):
                return m
    return None


async def process_donation(
    donor_name: str,
    amount: int,
    donor_id: str = "",
    member_id: Optional[int] = None,
    sign: int = 1,
    source: str = "SOOP",
    note: str = "",
) -> Dict[str, Any]:
    state = db.get_all_state()
    min_count = max(1, int(state.get("min_balloon_count", "10") or "10"))
    if abs(amount) < min_count:
        return {
            "kind": "ignored",
            "reason": f"최소 {min_count}개 이상부터 카운트됩니다.",
            "amount": amount,
        }

    members = db.list_members()
    multiplier = max(1, int(state.get("multiplier", "1") or "1"))
    points = abs(amount) * multiplier
    norm_sign = -1 if sign < 0 else 1

    target: Optional[Dict[str, Any]] = None
    if member_id is not None:
        target = next((m for m in members if m["id"] == member_id), None)
    if target is None:
        target = match_member(members, state.get("selected_member_id", ""), note)

    target_id = target["id"] if target else None
    target_name = target["name"] if target else "미지정"
    target_team = target["team"] if target else ""

    # Check Jackpot (works in any mode whenever 잭팟 ON is enabled)
    jackpot_enabled = state.get("jackpot_enabled", "1") == "1"
    jackpot_mode = state.get("jackpot_mode", "roulette")
    jackpot_digits = [d.strip() for d in state.get("jackpot_digits", "").split(",") if d.strip()]
    try:
        prob_pct = max(0.0, min(100.0, float(state.get("jackpot_prob_pct", "10") or "10")))
    except ValueError:
        prob_pct = 10.0

    # Match tiered probability by balloon amount if configured
    raw_tiers = state.get("jackpot_tiers", "").strip()
    if raw_tiers:
        try:
            tiers = json.loads(raw_tiers)
            if isinstance(tiers, list):
                for t in tiers:
                    t_min = int(t.get("min", 0))
                    t_max = int(t.get("max", 0))
                    if t_min <= amount <= t_max:
                        prob_pct = max(0.0, min(100.0, float(t.get("prob", prob_pct))))
                        break
        except Exception:
            pass

    is_roulette = jackpot_enabled and norm_sign > 0 and (jackpot_mode == "roulette" or len(jackpot_digits) == 0)
    if is_roulette:
        is_jackpot = (random.random() * 100.0) < prob_pct
    else:
        is_jackpot = jackpot_enabled and norm_sign > 0 and str(amount) in jackpot_digits

    jackpot_pool = int(state.get("jackpot_pool", "0") or "0")
    try:
        rate_pct = max(0.0, min(100.0, float(state.get("jackpot_rate_pct", "5") or "5")))
    except ValueError:
        rate_pct = 5.0
    pool_gain = round(amount * rate_pct / 100.0) if (jackpot_enabled and norm_sign > 0 and rate_pct > 0) else 0
    if is_jackpot:
        won_pool = jackpot_pool
        new_pool = 0
        points += won_pool
    else:
        won_pool = 0
        new_pool = jackpot_pool + pool_gain

    mode_labels = {
        "multi_excel": "일반",
        "team_battle": "팀배틀",
        "hanbang_jackpot": "잭팟",
    }
    mode_label = mode_labels.get(state.get("active_mode", "multi_excel"), "일반")
    if is_jackpot and not note:
        note = "JACKPOT 당첨"

    with db.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO donations (donor_name, donor_id, amount, sign, member_id, member_name, team, source, mode, note, is_jackpot)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (donor_name, donor_id, points, norm_sign, target_id, target_name, target_team, source, mode_label, note, 1 if is_jackpot else 0),
        )
        db.recalculate_member_scores(conn)

    db.set_state({"jackpot_pool": str(new_pool)})

    event = {
        "kind": "jackpot" if is_jackpot else "balloon",
        "roulette": is_roulette,
        "jackpot_hit": is_jackpot,
        "donor_name": donor_name,
        "amount": amount,
        "points": norm_sign * points,
        "member_name": target_name,
        "team": target_team,
        "source": source,
        "won_pool": won_pool,
    }
    await broadcast_snapshot(event=event)
    return event


RECENT_CHAT_TTL_SEC = 120
recent_chat_by_user: Dict[str, tuple[float, str]] = {}


async def on_soop_chat(sender_nick: str, sender_id: str, message: str) -> None:
    """Remember recent chat messages containing member keywords for 1st-pass balloon matching."""
    members = db.list_members()
    if match_member(members, "", message) is not None:
        now = time.monotonic()
        if sender_id:
            recent_chat_by_user[sender_id] = (now, message)
        if sender_nick:
            recent_chat_by_user[sender_nick] = (now, message)


async def on_soop_balloon(donor_name: str, donor_id: str, count: int, source: str) -> None:
    now = time.monotonic()
    matched_note = ""
    for key in (donor_id, donor_name):
        if key and key in recent_chat_by_user:
            ts, msg = recent_chat_by_user[key]
            if now - ts <= RECENT_CHAT_TTL_SEC:
                matched_note = msg
                break
    await process_donation(
        donor_name=donor_name,
        amount=count,
        donor_id=donor_id,
        source=source,
        note=matched_note,
    )


async def on_soop_status(_status: Dict[str, Any]) -> None:
    await broadcast_snapshot()


soop_client = SoopConnector(on_balloon=on_soop_balloon, on_chat=on_soop_chat, on_status=on_soop_status)


async def battle_timer_loop() -> None:
    while True:
        await asyncio.sleep(1)
        state = db.get_all_state()
        if state.get("battle_running") == "1":
            sec = int(state.get("battle_timer_sec", "0") or "0")
            if sec > 0:
                db.set_state({"battle_timer_sec": str(sec - 1)})
                if sec - 1 == 0:
                    db.set_state({"battle_running": "0"})
                await broadcast_snapshot()
            else:
                db.set_state({"battle_running": "0"})


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    timer_task = asyncio.create_task(battle_timer_loop())
    yield
    timer_task.cancel()
    await soop_client.stop()


app = FastAPI(title="SOOP 자동 엑셀 프로그램", lifespan=lifespan)
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --- Pages ---

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if get_current_user(request):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"error": ""})


@app.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    remember: Optional[str] = Form(None),
):
    with db.get_conn() as conn:
        row = conn.execute("SELECT username, password_hash FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if not row or not db.verify_password(password, row["password_hash"]):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "아이디 또는 비밀번호가 올바르지 않습니다."},
            status_code=401,
        )
    resp = RedirectResponse(url="/", status_code=302)
    max_age = 60 * 60 * 24 * 30 if remember else None
    resp.set_cookie(COOKIE_NAME, sign_session(row["username"]), httponly=True, samesite="lax", max_age=max_age)
    return resp


@app.post("/register")
async def register_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    display_name: str = Form("스트리머"),
):
    uname = username.strip()
    if len(uname) < 3 or len(password) < 4:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "아이디는 3자 이상, 비밀번호는 4자 이상이어야 합니다."},
            status_code=400,
        )
    try:
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, display_name) VALUES (?, ?, ?)",
                (uname, db.hash_password(password), display_name.strip() or uname),
            )
            conn.commit()
    except Exception:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "이미 사용 중인 아이디입니다."},
            status_code=400,
        )
    resp = RedirectResponse(url="/", status_code=302)
    resp.set_cookie(COOKIE_NAME, sign_session(uname), httponly=True, samesite="lax")
    return resp


@app.get("/logout")
async def logout():
    resp = RedirectResponse(url="/login", status_code=302)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@app.get("/", response_class=HTMLResponse)
async def dashboard_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    return templates.TemplateResponse(request, "dashboard.html", {"username": user})


@app.get("/overlay", response_class=HTMLResponse)
async def overlay_page(request: Request, mode: str = Query("auto")):
    return templates.TemplateResponse(request, "overlay.html", {"forced_mode": mode})


# --- WebSocket ---

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws_manager.connect(ws)
    try:
        await ws.send_text(json.dumps(build_snapshot(), ensure_ascii=False))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)
    except Exception:
        ws_manager.disconnect(ws)


# --- API Endpoints ---

@app.get("/api/snapshot")
async def api_snapshot(_user: str = Depends(require_user)):
    return JSONResponse(build_snapshot())


class MemberCreate(BaseModel):
    name: str
    team: str = "A팀"
    keyword: str = ""
    goal: int = 10000
    color: str = "#38bdf8"


class MemberUpdate(BaseModel):
    name: str
    team: str = "A팀"
    keyword: str = ""
    goal: int = 10000


class MemberAdjust(BaseModel):
    delta: int


@app.post("/api/members")
async def api_add_member(payload: MemberCreate, _user: str = Depends(require_user)):
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO members (name, team, keyword, score, goal, color) VALUES (?, ?, ?, 0, ?, ?)",
            (payload.name.strip(), payload.team.strip(), payload.keyword.strip(), payload.goal, payload.color),
        )
        conn.commit()
    await broadcast_snapshot()
    return {"ok": True}


@app.patch("/api/members/{member_id}")
async def api_update_member(member_id: int, payload: MemberUpdate, _user: str = Depends(require_user)):
    new_name = payload.name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="멤버 이름을 입력해주세요.")
    new_team = payload.team.strip()
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE members SET name = ?, team = ?, keyword = ?, goal = ? WHERE id = ?",
            (new_name, new_team, payload.keyword.strip(), max(1, int(payload.goal)), member_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="멤버를 찾을 수 없습니다.")
        conn.execute(
            "UPDATE donations SET member_name = ?, team = ? WHERE member_id = ?",
            (new_name, new_team, member_id),
        )
    await broadcast_snapshot()
    return {"ok": True}


@app.post("/api/members/{member_id}/adjust")
async def api_adjust_member(member_id: int, payload: MemberAdjust, _user: str = Depends(require_user)):
    with db.get_conn() as conn:
        conn.execute("UPDATE members SET score = score + ? WHERE id = ?", (payload.delta, member_id))
        conn.commit()
    await broadcast_snapshot()
    return {"ok": True}


@app.delete("/api/members/{member_id}")
async def api_delete_member(member_id: int, _user: str = Depends(require_user)):
    with db.get_conn() as conn:
        conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
        conn.commit()
    await broadcast_snapshot()
    return {"ok": True}


def _save_archive_in_conn(conn: Any, reason: str) -> Optional[int]:
    members = [dict(r) for r in conn.execute("SELECT * FROM members ORDER BY sort_order ASC, id ASC").fetchall()]
    donations = [dict(r) for r in conn.execute("SELECT * FROM donations ORDER BY id ASC").fetchall()]
    state_rows = conn.execute("SELECT key, value FROM app_state").fetchall()
    state = {r["key"]: r["value"] for r in state_rows}

    total_score = sum(int(m.get("score") or 0) for m in members)
    label = f"{reason} · {len(donations)}건 · 총 {total_score:,}점"
    payload = json.dumps({"members": members, "donations": donations, "state": state}, ensure_ascii=False)
    conn.execute(
        "INSERT INTO overlay_archives (label, payload_json) VALUES (?, ?)",
        (label, payload),
    )
    row = conn.execute("SELECT MAX(id) AS max_id FROM overlay_archives").fetchone()
    return row["max_id"] if row else None


@app.post("/api/scores/reset")
async def api_reset_scores(_user: str = Depends(require_user)):
    with db.get_conn() as conn:
        has_data = conn.execute("SELECT COUNT(*) AS cnt FROM donations").fetchone()["cnt"] > 0
        has_score = conn.execute("SELECT COALESCE(SUM(ABS(score)), 0) AS s FROM members").fetchone()["s"] > 0
        if has_data or has_score:
            _save_archive_in_conn(conn, "초기화 자동 저장")
        conn.execute("DELETE FROM donations")
        conn.execute("UPDATE members SET score = 0")
    db.set_state({"jackpot_pool": "0"})
    await broadcast_snapshot()
    return {"ok": True}


@app.get("/api/archives")
async def api_list_archives(_user: str = Depends(require_user)):
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, label, created_at FROM overlay_archives ORDER BY id DESC LIMIT 100"
        ).fetchall()
        return {"archives": [dict(r) for r in rows]}


@app.post("/api/archives")
async def api_save_archive(_user: str = Depends(require_user)):
    with db.get_conn() as conn:
        archive_id = _save_archive_in_conn(conn, "수동 저장")
    return {"ok": True, "id": archive_id}


@app.post("/api/archives/{archive_id}/restore")
async def api_restore_archive(archive_id: int, _user: str = Depends(require_user)):
    with db.get_conn() as conn:
        row = conn.execute("SELECT * FROM overlay_archives WHERE id = ?", (archive_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="저장된 기록을 찾을 수 없습니다.")
        data = json.loads(row["payload_json"])
        saved_members = data.get("members", [])
        saved_donations = data.get("donations", [])
        saved_state = data.get("state", {})

        conn.execute("DELETE FROM donations")
        conn.execute("DELETE FROM members")

        id_map: Dict[int, int] = {}
        for m in saved_members:
            conn.execute(
                "INSERT INTO members (name, team, keyword, score, goal, color, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    m.get("name", ""),
                    m.get("team", ""),
                    m.get("keyword", ""),
                    int(m.get("score") or 0),
                    int(m.get("goal") or 10000),
                    m.get("color", "#38bdf8"),
                    int(m.get("sort_order") or 0),
                ),
            )
            new_m_id = conn.execute("SELECT MAX(id) AS max_id FROM members").fetchone()["max_id"]
            if m.get("id") is not None:
                id_map[int(m["id"])] = int(new_m_id)

        for d in saved_donations:
            old_mid = d.get("member_id")
            mapped_mid = id_map.get(int(old_mid)) if old_mid is not None else None
            conn.execute(
                """
                INSERT INTO donations (donor_name, donor_id, amount, sign, member_id, member_name, team, source, mode, note, is_jackpot, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d.get("donor_name", "익명"),
                    d.get("donor_id", ""),
                    int(d.get("amount") or 0),
                    int(d.get("sign") or 1),
                    mapped_mid,
                    d.get("member_name", "미지정"),
                    d.get("team", ""),
                    d.get("source", "SOOP"),
                    d.get("mode", "일반"),
                    d.get("note", ""),
                    int(d.get("is_jackpot") or 0),
                    d.get("created_at", ""),
                ),
            )
        db.recalculate_member_scores(conn)

    restore_keys = ("active_mode", "jackpot_pool", "jackpot_enabled", "jackpot_digits", "min_balloon_count", "multiplier")
    state_updates = {k: saved_state[k] for k in restore_keys if k in saved_state}
    if state_updates:
        db.set_state(state_updates)

    await broadcast_snapshot()
    return {"ok": True}


@app.delete("/api/archives/{archive_id}")
async def api_delete_archive(archive_id: int, _user: str = Depends(require_user)):
    with db.get_conn() as conn:
        conn.execute("DELETE FROM overlay_archives WHERE id = ?", (archive_id,))
    return {"ok": True}


@app.post("/api/state")
async def api_update_state(payload: Dict[str, Any], _user: str = Depends(require_user)):
    allowed = {
        "active_mode",
        "streamer_id",
        "hanbang_threshold",
        "min_balloon_count",
        "jackpot_enabled",
        "jackpot_mode",
        "jackpot_prob_pct",
        "jackpot_tiers",
        "jackpot_rate_pct",
        "jackpot_digits",
        "battle_title",
        "battle_timer_sec",
        "battle_running",
        "multiplier",
        "selected_member_id",
        "overlay_title",
        "jackpot_pool",
    }
    updates = {k: str(v) for k, v in payload.items() if k in allowed}
    if updates:
        db.set_state(updates)
        await broadcast_snapshot()
    return {"ok": True}


class SoopConnectReq(BaseModel):
    streamer_id: str


@app.post("/api/soop/connect")
async def api_soop_connect(payload: SoopConnectReq, _user: str = Depends(require_user)):
    sid = payload.streamer_id.strip()
    db.set_state({"streamer_id": sid})
    await soop_client.start(sid)
    await broadcast_snapshot()
    return {"ok": True, "status": soop_client.get_status()}


@app.post("/api/soop/disconnect")
async def api_soop_disconnect(_user: str = Depends(require_user)):
    await soop_client.stop()
    await broadcast_snapshot()
    return {"ok": True}


class SimulateDonationReq(BaseModel):
    donor_name: str = "큰손팬"
    donor_id: str = ""
    amount: int = 100
    sign: int = 1
    member_id: Optional[int] = None
    note: str = ""


class DonationUpdateReq(BaseModel):
    donor_name: Optional[str] = None
    donor_id: Optional[str] = None
    amount: Optional[int] = None
    sign: Optional[int] = None
    member_id: Optional[int] = None
    note: Optional[str] = None


@app.post("/api/soop/simulate")
async def api_simulate_donation(payload: SimulateDonationReq, _user: str = Depends(require_user)):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="후원 개수는 1 이상이어야 합니다.")
    event = await process_donation(
        donor_name=payload.donor_name.strip() or "익명팬",
        donor_id=payload.donor_id.strip(),
        amount=payload.amount,
        sign=payload.sign,
        member_id=payload.member_id,
        source="수동/테스트",
        note=payload.note.strip(),
    )
    if event.get("kind") == "ignored":
        return {"ok": True, "ignored": True, "message": event["reason"], "event": event}
    return {"ok": True, "event": event}


@app.patch("/api/donations/{donation_id}")
async def api_update_donation(donation_id: int, payload: DonationUpdateReq, _user: str = Depends(require_user)):
    members = db.list_members()
    with db.get_conn() as conn:
        row = conn.execute("SELECT * FROM donations WHERE id = ?", (donation_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="후원 내역을 찾을 수 없습니다.")

        donor_name = payload.donor_name.strip() if payload.donor_name is not None else row["donor_name"]
        donor_id = payload.donor_id.strip() if payload.donor_id is not None else row["donor_id"]
        amount = abs(int(payload.amount)) if payload.amount is not None else row["amount"]
        sign = (-1 if int(payload.sign) < 0 else 1) if payload.sign is not None else row["sign"]
        note = payload.note.strip() if payload.note is not None else row["note"]

        # member_id update: allow 0 or None to mean '미지정'
        if "member_id" in payload.model_fields_set:
            if payload.member_id is None or payload.member_id == 0:
                member_id = None
                member_name = "미지정"
                team = ""
            else:
                target = next((m for m in members if m["id"] == payload.member_id), None)
                if not target:
                    raise HTTPException(status_code=400, detail="선택한 멤버를 찾을 수 없습니다.")
                member_id = target["id"]
                member_name = target["name"]
                team = target["team"]
        else:
            member_id = row["member_id"]
            member_name = row["member_name"]
            team = row["team"]

        conn.execute(
            """
            UPDATE donations
            SET donor_name = ?, donor_id = ?, amount = ?, sign = ?, member_id = ?, member_name = ?, team = ?, note = ?
            WHERE id = ?
            """,
            (donor_name or "익명", donor_id, amount, sign, member_id, member_name, team, note, donation_id),
        )
        db.recalculate_member_scores(conn)

    await broadcast_snapshot()
    return {"ok": True}


@app.delete("/api/donations/{donation_id}")
async def api_delete_donation(donation_id: int, _user: str = Depends(require_user)):
    with db.get_conn() as conn:
        conn.execute("DELETE FROM donations WHERE id = ?", (donation_id,))
        db.recalculate_member_scores(conn)
    await broadcast_snapshot()
    return {"ok": True}


@app.post("/api/donations/undo")
async def api_undo_donation(_user: str = Depends(require_user)):
    with db.get_conn() as conn:
        last = conn.execute("SELECT * FROM donations ORDER BY id DESC LIMIT 1").fetchone()
        if not last:
            return {"ok": False, "message": "되돌릴 내역이 없습니다."}
        conn.execute("DELETE FROM donations WHERE id = ?", (last["id"],))
        db.recalculate_member_scores(conn)
    await broadcast_snapshot()
    return {"ok": True}


def _write_pladan_sheet(
    wb: xlsxwriter.Workbook,
    sheet_name: str,
    title_text: str,
    pledge_col_name: str,
    rows_data: List[Dict[str, Any]],
    banner_color: str,
    highlight_top3: bool,
) -> None:
    ws = wb.add_worksheet(sheet_name[:31])
    title_fmt = wb.add_format({
        "bold": True, "bg_color": banner_color, "font_color": "#FFFFFF",
        "border": 1, "align": "center", "valign": "vcenter", "font_size": 12,
    })
    sub_fmt = wb.add_format({
        "bold": True, "bg_color": banner_color, "font_color": "#FFFFFF",
        "border": 1, "align": "center", "valign": "vcenter",
    })
    cell_center = wb.add_format({"border": 1, "align": "center", "valign": "vcenter"})
    cell_bold_num = wb.add_format({"border": 1, "align": "center", "valign": "vcenter", "bold": True, "num_format": "#,##0"})
    rank_top = {
        1: wb.add_format({"border": 1, "align": "center", "valign": "vcenter", "bold": True, "bg_color": "#FF0000", "font_color": "#111111"}),
        2: wb.add_format({"border": 1, "align": "center", "valign": "vcenter", "bold": True, "bg_color": "#FFA500", "font_color": "#111111"}),
        3: wb.add_format({"border": 1, "align": "center", "valign": "vcenter", "bold": True, "bg_color": "#FFFF00", "font_color": "#111111"}),
    }

    ws.merge_range(0, 0, 0, 5, title_text, title_fmt)
    headers = ["순위", "닉네임", "아이디", "총 후원 개수", "후원 건수", pledge_col_name]
    for c, h in enumerate(headers):
        ws.write(1, c, h, sub_fmt)

    total_amount = 0
    total_count = 0
    for idx, r in enumerate(rows_data, start=1):
        row_i = idx + 1
        r_fmt = rank_top[idx] if (highlight_top3 and idx in rank_top) else cell_center
        ws.write_number(row_i, 0, idx, r_fmt)
        ws.write_string(row_i, 1, r["donor_name"], cell_center)
        ws.write_string(row_i, 2, r.get("donor_id") or "", cell_center)
        ws.write_number(row_i, 3, r["total_amount"], cell_bold_num)
        ws.write_number(row_i, 4, r["count"], cell_bold_num)
        ws.write_string(row_i, 5, "X", cell_center)
        total_amount += int(r["total_amount"] or 0)
        total_count += int(r["count"] or 0)

    foot_i = len(rows_data) + 2
    foot_fmt = wb.add_format({
        "bold": True, "bg_color": banner_color, "font_color": "#FFFFFF",
        "border": 1, "align": "center", "valign": "vcenter", "num_format": "#,##0",
    })
    ws.write_string(foot_i, 0, "합계", foot_fmt)
    ws.write_string(foot_i, 1, f"{len(rows_data)}명", foot_fmt)
    ws.write_string(foot_i, 2, "", foot_fmt)
    ws.write_number(foot_i, 3, total_amount, foot_fmt)
    ws.write_number(foot_i, 4, total_count, foot_fmt)
    ws.write_string(foot_i, 5, "", foot_fmt)

    ws.set_column(0, 0, 8)
    ws.set_column(1, 2, 20)
    ws.set_column(3, 4, 15)
    ws.set_column(5, 5, 36)


@app.get("/api/donations/export")
async def api_export_donations(_user: str = Depends(require_user)):
    rows = db.list_donations(limit=5000)
    pladan = db.get_pladan_summary(limit=500)
    members = db.list_members()

    output = io.BytesIO()
    wb = xlsxwriter.Workbook(output, {"in_memory": True})

    # 1. 전체 후원목록 시트
    _write_pladan_sheet(
        wb=wb,
        sheet_name="후원목록",
        title_text="후원목록  |  후원자별 총 후원 개수",
        pledge_col_name="공통공약",
        rows_data=pladan,
        banner_color="#1E3A5F",
        highlight_top3=False,
    )

    # 2. 멤버별 플단 시트 (온플단, 은플단 형태)
    palette = ["#3B82F6", "#4ADE80", "#EC4899", "#A855F7", "#F59E0B", "#14B8A6"]
    for idx, m in enumerate(members):
        m_rows = db.get_member_pladan_summary(m["id"])
        pladan_name = f"{m['name']}플단"
        _write_pladan_sheet(
            wb=wb,
            sheet_name=pladan_name,
            title_text=f"{pladan_name}  |  후원자별 총 후원 개수",
            pledge_col_name=f"{pladan_name} 공약",
            rows_data=m_rows,
            banner_color=palette[idx % len(palette)],
            highlight_top3=True,
        )

    # 3. 후원 상세 내역 (원본 로그)
    header_fmt = wb.add_format({"bold": True, "bg_color": "#1E293B", "font_color": "#FFFFFF", "border": 1, "align": "center"})
    num_fmt = wb.add_format({"num_format": "#,##0", "border": 1})
    text_fmt = wb.add_format({"border": 1})

    ws_logs = wb.add_worksheet("후원 상세 내역")
    l_headers = ["ID", "시간", "후원자 닉네임", "후원자 아이디", "개수", "구분(+/-)", "최종 반영 점수", "기여도(대상 멤버)", "팀", "플랫폼", "모드", "잭팟여부", "메모"]
    for col, h in enumerate(l_headers):
        ws_logs.write(0, col, h, header_fmt)
    for row_idx, r in enumerate(rows, start=1):
        sign_val = int(r.get("sign", 1))
        ws_logs.write_number(row_idx, 0, r["id"], num_fmt)
        ws_logs.write_string(row_idx, 1, r["created_at"], text_fmt)
        ws_logs.write_string(row_idx, 2, r["donor_name"], text_fmt)
        ws_logs.write_string(row_idx, 3, r.get("donor_id") or "", text_fmt)
        ws_logs.write_number(row_idx, 4, r["amount"], num_fmt)
        ws_logs.write_string(row_idx, 5, "+" if sign_val >= 0 else "-", text_fmt)
        ws_logs.write_number(row_idx, 6, sign_val * r["amount"], num_fmt)
        ws_logs.write_string(row_idx, 7, r["member_name"], text_fmt)
        ws_logs.write_string(row_idx, 8, r["team"], text_fmt)
        ws_logs.write_string(row_idx, 9, r["source"], text_fmt)
        ws_logs.write_string(row_idx, 10, r["mode"], text_fmt)
        ws_logs.write_string(row_idx, 11, "Y" if r["is_jackpot"] else "", text_fmt)
        ws_logs.write_string(row_idx, 12, r["note"], text_fmt)
    ws_logs.set_column(0, 0, 8)
    ws_logs.set_column(1, 1, 20)
    ws_logs.set_column(2, 3, 18)
    ws_logs.set_column(4, 6, 14)
    ws_logs.set_column(7, 11, 15)
    ws_logs.set_column(12, 12, 28)

    wb.close()
    xlsx_bytes = output.getvalue()

    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    filename = f"soop_auto_excel_{timestamp}.xlsx"
    EXCEL_DIR.mkdir(parents=True, exist_ok=True)
    (EXCEL_DIR / filename).write_bytes(xlsx_bytes)

    return StreamingResponse(
        io.BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
