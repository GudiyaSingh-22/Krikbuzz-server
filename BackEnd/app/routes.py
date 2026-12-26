import asyncio
from datetime import datetime, timezone
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db, SessionLocal
from app.models import Ball, ChatMessage, Commentary, Inning, Match, Prediction, OutboxEvent, User
from app.realtime import manager
from app.schemas import AskRequest, AskResponse, AuthRequest, ChatRequest, LoginRequest, LoginResponse, PredictionRequest, SimulatorRequest
from app.security import create_token, get_current_user, hash_password, require_admin, verify_password
from app.services import ball_payload, chat_limiter, grounded_answer, leaderboard, moderate_text, scorecard

router = APIRouter()
simulator_state = {"running": True, "latest_seq": 0, "last_publication": None, "commentary_backlog": 0, "recent_failures": 0}


@router.get("/api/health")
def health():
    return {"status": "ok"}


@router.post("/api/auth/signup", status_code=201)
def signup(payload: AuthRequest, db: Session = Depends(get_db)):
    normalized = str(payload.email).lower().strip()
    existing = db.scalar(select(User).where(func.lower(User.email) == normalized))
    if existing:
        raise HTTPException(status_code=409, detail="Email already registered")
    user = User(
        email=normalized,
        password_hash=hash_password(payload.password),
        name=(payload.name or normalized.split("@")[0])[:100],
        role="fan",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {
        "token": create_token(user),
        "user": {"id": user.id, "email": user.email, "name": user.name, "role": user.role},
    }


@router.post("/api/auth/login", response_model=LoginResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    normalized = str(payload.email).lower().strip()
    user = db.scalar(select(User).where(func.lower(User.email) == normalized))
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {
        "token": create_token(user),
        "user": {"id": user.id, "email": user.email, "name": user.name, "role": user.role},
    }


@router.get("/api/matches")
def matches(since: int = Query(default=0, ge=0), db: Session = Depends(get_db)):
    match = db.get(Match, "demo")
    if match is None:
        raise HTTPException(status_code=404, detail="Match not found")
    balls = db.scalars(select(Ball).where(Ball.match_id == "demo", Ball.seq > since).order_by(Ball.seq)).all()
    return {"balls": [ball_payload(ball) for ball in balls], "score": scorecard(db, "demo")}


@router.get("/api/matches/{match_id}/balls")
def get_balls(match_id: str, since: int = Query(default=0, ge=0), db: Session = Depends(get_db)):
    if db.get(Match, match_id) is None:
        raise HTTPException(status_code=404, detail="Match not found")
    balls = db.scalars(select(Ball).where(Ball.match_id == match_id, Ball.seq > since).order_by(Ball.seq)).all()
    items = []
    for ball in balls:
        item = ball_payload(ball)
        commentary = db.scalar(select(Commentary).where(Commentary.match_id == match_id, Commentary.ball_seq == ball.seq))
        item["commentary"] = {
            "text": commentary.text if commentary else "Commentary unavailable",
            "status": commentary.status if commentary else "pending",
            "ai_generated": bool(commentary and commentary.status == "generated"),
        }
        items.append(item)
    return {"balls": items, "score": scorecard(db, match_id)}


@router.get("/api/matches/{match_id}/score")
def get_score(match_id: str, db: Session = Depends(get_db)):
    if db.get(Match, match_id) is None:
        raise HTTPException(status_code=404, detail="Match not found")
    return scorecard(db, match_id)


@router.post("/api/matches/{match_id}/predictions")
def submit_prediction(
    match_id: str,
    payload: PredictionRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if db.get(Match, match_id) is None:
        raise HTTPException(status_code=404, detail="Match not found")
    current = scorecard(db, match_id)
    if payload.innings != current["innings"]:
        raise HTTPException(status_code=422, detail="Prediction innings is not active")
    if payload.over < 1:
        raise HTTPException(status_code=422, detail="Invalid over")
    started = db.scalar(
        select(Ball).where(Ball.match_id == match_id, Ball.innings_number == payload.innings, Ball.over_number == payload.over).limit(1)
    )
    if started is not None:
        raise HTTPException(status_code=409, detail="Prediction window is locked after the over starts")
    existing = db.scalar(
        select(Prediction).where(
            Prediction.user_id == user.id,
            Prediction.match_id == match_id,
            Prediction.innings == payload.innings,
            Prediction.over == payload.over,
        )
    )
    if existing:
        raise HTTPException(status_code=409, detail="A prediction already exists for this innings and over")
    prediction = Prediction(
        user_id=user.id,
        match_id=match_id,
        innings=payload.innings,
        over=payload.over,
        bucket=payload.bucket,
    )
    db.add(prediction)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A prediction already exists for this innings and over")
    db.refresh(prediction)
    return {
        "id": prediction.id,
        "match_id": match_id,
        "innings": prediction.innings,
        "over": prediction.over,
        "bucket": prediction.bucket,
        "status": prediction.status,
        "points": prediction.points,
    }


@router.get("/api/matches/{match_id}/leaderboard")
def get_leaderboard(match_id: str, db: Session = Depends(get_db)):
    if db.get(Match, match_id) is None:
        raise HTTPException(status_code=404, detail="Match not found")
    return leaderboard(db, match_id)


@router.post("/api/matches/{match_id}/chat")
async def post_chat(
    match_id: str,
    payload: ChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if db.get(Match, match_id) is None:
        raise HTTPException(status_code=404, detail="Match not found")
    if not chat_limiter.allow(match_id, user.id):
        raise HTTPException(status_code=429, detail="Rate limit exceeded: maximum 5 messages per 10 seconds")
    allowed, reason = moderate_text(payload.text)
    message = ChatMessage(
        match_id=match_id,
        user_id=user.id,
        text=payload.text,
        moderation_status="approved" if allowed else "blocked",
    )
    if not allowed:
        db.add(message)
        db.commit()
        raise HTTPException(status_code=422, detail={"message": "Message blocked by moderation", "category": reason})
    db.add(message)
    db.commit()
    db.refresh(message)
    event = {
        "type": "chat",
        "match_id": match_id,
        "id": message.id,
        "display_name": user.name,
        "text": message.text,
        "timestamp": message.created_at.isoformat(),
    }
    await manager.publish(match_id, event)
    return event


@router.post("/api/matches/{match_id}/ask", response_model=AskResponse)
def ask_match(match_id: str, payload: AskRequest, db: Session = Depends(get_db)):
    if db.get(Match, match_id) is None:
        raise HTTPException(status_code=404, detail="Match not found")
    return grounded_answer(db, match_id, payload.question)


@router.post("/api/matches/{match_id}/simulate")
async def control_simulator(
    match_id: str,
    payload: SimulatorRequest,
    admin: User = Depends(require_admin),
):
    if match_id != "demo":
        raise HTTPException(status_code=404, detail="Simulator is available only for the demo match")
    if payload.action in ("start", "resume"):
        simulator_state["running"] = True
    elif payload.action == "pause":
        simulator_state["running"] = False
    elif payload.action == "trigger":
        simulator_state["running"] = True
        from app.simulator import publish_one_ball
        await publish_one_ball()
    elif payload.action == "reset":
        db = SessionLocal()
        try:
            db.execute(delete(Commentary).where(Commentary.match_id == match_id))
            db.execute(delete(OutboxEvent).where(OutboxEvent.aggregate_id == match_id))
            db.execute(delete(Prediction).where(Prediction.match_id == match_id))
            db.execute(delete(ChatMessage).where(ChatMessage.match_id == match_id))
            db.execute(delete(Ball).where(Ball.match_id == match_id))
            match = db.get(Match, match_id)
            if match is not None:
                match.current_innings = 1
                match.status = "live"
                inning = db.scalar(
                    select(Inning).where(
                        Inning.match_id == match_id,
                        Inning.innings_number == 1,
                    )
                )
                if inning is not None:
                    inning.status = "live"
            db.commit()
        finally:
            db.close()
        simulator_state["running"] = True
        simulator_state["latest_seq"] = 0
        simulator_state["last_publication"] = None
        simulator_state["commentary_backlog"] = 0
        simulator_state["recent_failures"] = 0
    return {"match_id": match_id, "status": "running" if simulator_state["running"] else "paused", **simulator_state}


@router.get("/api/admin/status")
def admin_status(admin: User = Depends(require_admin)):
    return {
        "simulator": {
            "running": simulator_state["running"],
            "latest_seq": simulator_state["latest_seq"],
            "last_event_publication": simulator_state["last_publication"],
        },
        "commentary": {
            "backlog": simulator_state["commentary_backlog"],
            "recent_failures": simulator_state["recent_failures"],
        },
        "websocket_connections": manager.connection_count,
    }


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, matchId: str = "demo", since: int = 0):
    await websocket.accept()
    db = SessionLocal()
    try:
        if db.get(Match, matchId) is None:
            await websocket.close(code=4404, reason="Match not found")
            return
        async with manager._lock:
            balls = db.scalars(
                select(Ball).where(Ball.match_id == matchId, Ball.seq > since).order_by(Ball.seq)
            ).all()
            replay = [ball_payload(ball) for ball in balls]
            connection = __import__("app.realtime", fromlist=["MatchConnection"]).MatchConnection(websocket, matchId, since)
            manager.connections.setdefault(matchId, set()).add(connection)
            manager.connection_count += 1
            for event in replay:
                connection.queue.append(event)
        asyncio.create_task(manager._drain(connection))
        while True:
            await asyncio.sleep(15)
            await websocket.send_json({"type": "heartbeat", "timestamp": datetime.now(timezone.utc).isoformat()})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        db.close()
        await manager.disconnect(matchId, connection if "connection" in locals() else None)
