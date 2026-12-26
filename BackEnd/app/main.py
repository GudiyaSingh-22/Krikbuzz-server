import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from app.config import settings
from app.database import Base, engine, SessionLocal
from app.models import Match, Inning, User
from app.routes import router
from app.security import hash_password
from app.simulator import publish_one_ball


async def simulator_loop():
    while True:
        await asyncio.sleep(2)
        await publish_one_ball()


Base.metadata.create_all(bind=engine)


def seed_demo():
    if bool(settings.admin_email) != bool(settings.admin_password):
        raise RuntimeError("ADMIN_EMAIL and ADMIN_PASSWORD must be configured together")

    db = SessionLocal()
    try:
        match = db.get(Match, "demo")
        if match is None:
            match = Match(
                id="demo",
                status="live",
                home_team="India",
                away_team="Australia",
                current_innings=1,
            )
            db.add(match)
        inning = db.scalar(
            select(Inning).where(Inning.match_id == "demo", Inning.innings_number == 1)
        )
        if inning is None:
            db.add(Inning(
                match_id="demo",
                innings_number=1,
                batting_team="India",
                bowling_team="Australia",
                status="live",
            ))
        if settings.admin_email and settings.admin_password:
            admin_email = settings.admin_email.lower().strip()
            admin = db.scalar(select(User).where(User.email == admin_email))
            if admin is None:
                db.add(User(
                    email=admin_email,
                    password_hash=hash_password(settings.admin_password),
                    name="Administrator",
                    role="admin",
                ))
        db.commit()
    finally:
        db.close()


seed_demo()


@asynccontextmanager
async def lifespan(application: FastAPI):
    application.state.simulator_task = asyncio.create_task(simulator_loop())
    yield
    task = getattr(application.state, "simulator_task", None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="Krikbuzz Live API",
    version="1.0.0",
    description="Authoritative live cricket match centre API",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in settings.cors_origins.split(",")],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router)


frontend_directory = Path(__file__).resolve().parents[2] / "FrontEnd" / "static"
app.mount("/", StaticFiles(directory=frontend_directory, html=True), name="static")
import os

if os.path.isdir(frontend_directory):
    app.mount("/", StaticFiles(directory=frontend_directory, html=True), name="static")