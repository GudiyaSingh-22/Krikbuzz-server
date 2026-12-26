import asyncio
from threading import Event
from fastapi.testclient import TestClient
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
import app.simulator as simulator

from app import main as main_module
from app.config import Settings
from app.database import Base
from app.main import app
from app.models import Ball, Inning, Match, User


client = TestClient(app)


def test_settings_generate_ephemeral_jwt_key_without_admin_defaults(monkeypatch):
    for name in ("JWT_SECRET", "ADMIN_EMAIL", "ADMIN_PASSWORD"):
        monkeypatch.delenv(name, raising=False)

    first = Settings(_env_file=None)
    second = Settings(_env_file=None)

    assert first.jwt_secret != second.jwt_secret
    assert first.admin_email is None
    assert first.admin_password is None


def test_seed_demo_does_not_create_admin_without_explicit_credentials(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'seed-check.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    monkeypatch.setattr(main_module, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(main_module.settings, "admin_email", None)
    monkeypatch.setattr(main_module.settings, "admin_password", None)

    try:
        main_module.seed_demo()
        with sessionmaker(bind=engine)() as db:
            admins = db.scalars(select(User).where(User.role == "admin")).all()
        assert admins == []
    finally:
        engine.dispose()


def test_seed_demo_rejects_partial_admin_configuration(monkeypatch):
    monkeypatch.setattr(main_module.settings, "admin_email", "admin@example.test")
    monkeypatch.setattr(main_module.settings, "admin_password", None)

    with pytest.raises(RuntimeError, match="ADMIN_EMAIL and ADMIN_PASSWORD"):
        main_module.seed_demo()


def test_simulator_waits_for_database_work_on_cancellation(monkeypatch):
    started = Event()
    finish = Event()

    def slow_generate():
        started.set()
        finish.wait(timeout=5)
        return None

    monkeypatch.setattr(simulator, "generate_one_ball", slow_generate)

    async def run():
        task = asyncio.create_task(simulator.publish_one_ball())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_simulator_stops_innings_at_ten_wickets(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'wickets-check.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(simulator, "SessionLocal", test_session)
    monkeypatch.setitem(simulator.simulator_state, "running", True)
    monkeypatch.setattr(simulator.random, "randint", lambda *_: 1)
    monkeypatch.setattr(simulator.random, "choices", lambda *_, **__: [1])

    try:
        with test_session() as db:
            db.add(Match(id="demo", home_team="India", away_team="Australia"))
            db.add(Inning(
                match_id="demo",
                innings_number=1,
                batting_team="India",
                bowling_team="Australia",
                status="live",
            ))
            for seq in range(1, 10):
                db.add(Ball(
                    match_id="demo",
                    innings_number=1,
                    seq=seq,
                    over_number=(seq - 1) // 6 + 1,
                    ball_in_over=(seq - 1) % 6 + 1,
                    batter="Batter",
                    bowler="Bowler",
                    runs_batter=0,
                    total_runs=0,
                    wicket=True,
                    is_legal=True,
                ))
            db.commit()

        tenth_wicket = simulator.generate_one_ball()

        assert tenth_wicket is not None
        assert tenth_wicket["wicket"] is True
        assert simulator.simulator_state["running"] is False
        with test_session() as db:
            inning = db.scalar(select(Inning).where(Inning.match_id == "demo"))
            match = db.get(Match, "demo")
            assert inning.status == "completed"
            assert match.status == "completed"
            assert len(db.scalars(select(Ball)).all()) == 10

        simulator.simulator_state["running"] = True
        assert simulator.generate_one_ball() is None
        assert simulator.simulator_state["running"] is False
        with test_session() as db:
            match = db.get(Match, "demo")
            assert match.status == "completed"
            assert len(db.scalars(select(Ball)).all()) == 10
    finally:
        engine.dispose()


def auth_headers(email="fan@example.com", password="Password123"):
    signup = client.post("/api/auth/signup", json={"email": email, "password": password, "name": "Test Fan"})
    if signup.status_code not in (200, 201):
        login = client.post("/api/auth/login", json={"email": email, "password": password})
        assert login.status_code == 200
        token = login.json()["token"]
    else:
        token = signup.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_health_and_contract():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert client.get("/api/matches").status_code == 200
    assert client.get("/api/matches/demo/balls?since=0").status_code == 200


def test_signup_login_and_duplicate():
    email = f"contract-{uuid4().hex}@example.com"
    signup = client.post("/api/auth/signup", json={"email": email, "password": "Password123", "name": "Contract Fan"})
    assert signup.status_code in (200, 201)
    assert signup.json()["user"]["role"] == "fan"
    duplicate = client.post("/api/auth/signup", json={"email": email, "password": "Password123"})
    assert duplicate.status_code == 409
    login = client.post("/api/auth/login", json={"email": email, "password": "Password123"})
    assert login.status_code == 200
    assert "token" in login.json()


def test_prediction_duplicate_and_chat():
    headers = auth_headers(f"prediction-{uuid4().hex}@example.com")
    over = 100 + len(uuid4().hex) % 100
    first = client.post(
        "/api/matches/demo/predictions",
        headers=headers,
        json={"innings": 1, "over": over, "bucket": "6-10"},
    )
    assert first.status_code in (200, 201)
    duplicate = client.post(
        "/api/matches/demo/predictions",
        headers=headers,
        json={"innings": 1, "over": over, "bucket": "11+"},
    )
    assert duplicate.status_code == 409

    chat_headers = auth_headers(f"chat-{uuid4().hex}@example.com")
    allowed = client.post("/api/matches/demo/chat", headers=chat_headers, json={"text": "Great match"})
    assert allowed.status_code in (200, 201)
    blocked = client.post("/api/matches/demo/chat", headers=chat_headers, json={"text": "You are an idiot"})
    assert blocked.status_code == 422


def test_grounded_ask():
    response = client.post("/api/matches/demo/ask", json={"question": "What is the current score?"})
    assert response.status_code == 200
    assert "answer" in response.json()
    unsupported = client.post("/api/matches/demo/ask", json={"question": "What will happen tomorrow?"})
    assert unsupported.status_code == 200
    assert "does not contain" in unsupported.json()["answer"]
