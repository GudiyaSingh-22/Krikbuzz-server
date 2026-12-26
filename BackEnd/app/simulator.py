import asyncio
import random
from threading import RLock
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Ball, Commentary, Match, Inning, OutboxEvent, Prediction
from app.realtime import manager
from app.routes import simulator_state
from app.services import ball_payload

sequence_lock = RLock()
batters = ["Virat Kohli", "Rohit Sharma", "KL Rahul", "Shreyas Iyer", "Rishabh Pant"]
bowlers = ["Mitchell Starc", "Pat Cummins", "Josh Hazlewood", "Adam Zampa"]


def _bucket(runs: int) -> str:
    if runs <= 5:
        return "0-5"
    if runs <= 10:
        return "6-10"
    return "11+"


def score_over(db: Session, match_id: str, innings: int, over: int) -> None:
    balls = db.scalars(
        select(Ball).where(
            Ball.match_id == match_id,
            Ball.innings_number == innings,
            Ball.over_number == over,
            Ball.is_legal.is_(True),
        )
    ).all()
    if len(balls) != 6:
        return
    actual_runs = sum(ball.total_runs for ball in balls)
    actual_bucket = _bucket(actual_runs)
    bucket_index = {"0-5": 0, "6-10": 1, "11+": 2}[actual_bucket]
    predictions = db.scalars(
        select(Prediction).where(
            Prediction.match_id == match_id,
            Prediction.innings == innings,
            Prediction.over == over,
            Prediction.status == "open",
        )
    ).all()
    for prediction in predictions:
        predicted_index = {"0-5": 0, "6-10": 1, "11+": 2}[prediction.bucket]
        distance = abs(actual_index - predicted_index) if (actual_index := bucket_index) is not None else 99
        prediction.points = 10 if distance == 0 else 3 if distance == 1 else 0
        prediction.status = "scored"
        prediction.scored_at = datetime.now(timezone.utc)
    db.commit()


def generate_one_ball() -> dict | None:
    if not simulator_state["running"]:
        return None
    with sequence_lock:
        db = SessionLocal()
        try:
            match = db.get(Match, "demo")
            if match is None:
                return None
            if match.status == "completed":
                simulator_state["running"] = False
                return None
            inning = db.scalar(
                select(Inning).where(Inning.match_id == "demo", Inning.innings_number == match.current_innings)
            )
            if inning is None:
                inning = Inning(
                    match_id="demo",
                    innings_number=1,
                    batting_team=match.home_team,
                    bowling_team=match.away_team,
                    status="live",
                )
                db.add(inning)
                db.flush()
            wickets = db.scalar(
                select(func.count(Ball.id)).where(
                    Ball.match_id == "demo",
                    Ball.innings_number == match.current_innings,
                    Ball.wicket.is_(True),
                )
            ) or 0
            if wickets >= 10:
                inning.status = "completed"
                match.status = "completed"
                simulator_state["running"] = False
                db.commit()
                return None
            previous = db.scalar(
                select(Ball).where(Ball.match_id == "demo").order_by(Ball.seq.desc()).limit(1)
            )
            seq = (previous.seq + 1) if previous else 1
            legal_balls = sum(
                1 for ball in db.scalars(
                    select(Ball).where(
                        Ball.match_id == "demo",
                        Ball.innings_number == match.current_innings,
                        Ball.is_legal.is_(True),
                    )
                ).all()
            )
            over_number = (legal_balls // 6) + 1
            ball_in_over = (legal_balls % 6) + 1
            roll = random.randint(1, 100)
            if roll <= 68:
                runs_batter, extras, extra_type, is_legal = random.choices([0, 1, 2, 3, 4, 6], weights=[12, 25, 12, 5, 18, 28])[0], 0, None, True
            elif roll <= 78:
                runs_batter, extras, extra_type, is_legal = random.randint(0, 2), 1, "wide", False
            elif roll <= 86:
                runs_batter, extras, extra_type, is_legal = random.randint(0, 3), 1, "no-ball", False
            else:
                runs_batter, extras, extra_type, is_legal = random.randint(0, 2), 0, None, True

            wicket = is_legal and random.randint(1, 100) <= 4
            wicket_type = "caught" if wicket else None
            ball = Ball(
                match_id="demo",
                innings_number=match.current_innings,
                seq=seq,
                over_number=over_number,
                ball_in_over=ball_in_over,
                batter=batters[(seq - 1) % len(batters)],
                bowler=bowlers[(seq - 1) % len(bowlers)],
                runs_batter=runs_batter,
                extras=extras,
                total_runs=runs_batter + extras,
                wicket=wicket,
                wicket_type=wicket_type,
                is_legal=is_legal,
                extra_type=extra_type,
            )
            db.add(ball)
            db.flush()
            db.add(Commentary(match_id="demo", ball_seq=seq, text="Commentary pending", status="pending"))
            db.add(OutboxEvent(
                aggregate_id="demo",
                event_type="ball",
                payload="{}",
            ))
            if wicket and wickets + 1 >= 10:
                inning.status = "completed"
                match.status = "completed"
                simulator_state["running"] = False
            db.commit()
            db.refresh(ball)
            if is_legal and ball_in_over == 6:
                score_over(db, "demo", match.current_innings, over_number)
            payload = ball_payload(ball)
            payload["created_at"] = ball.created_at.isoformat()
            simulator_state["latest_seq"] = seq
            simulator_state["last_publication"] = payload["created_at"]
            return payload
        finally:
            db.close()


async def publish_one_ball() -> dict | None:
    generation = asyncio.create_task(asyncio.to_thread(generate_one_ball))
    try:
        payload = await asyncio.shield(generation)
    except asyncio.CancelledError:
        await generation
        raise
    if payload is None:
        return None
    await manager.publish("demo", payload)
    asyncio.create_task(generate_commentary(payload))
    return payload


async def generate_commentary(payload: dict) -> None:
    await asyncio.sleep(0.25)
    db = SessionLocal()
    try:
        commentary = db.scalar(
            select(Commentary).where(Commentary.match_id == "demo", Commentary.ball_seq == payload["seq"])
        )
        if commentary and commentary.status != "generated":
            outcome = f"{payload['batter']} faces {payload['bowler']}."
            outcome += f" {payload['total_runs']} run{'s' if payload['total_runs'] != 1 else ''} scored."
            if payload["wicket"]:
                outcome += f" Wicket: {payload['wicket_type']}."
            elif payload["extra_type"]:
                outcome += f" {payload['extra_type'].replace('-', ' ').title()}."
            commentary.text = outcome
            commentary.status = "generated"
            db.commit()
    except Exception:
        simulator_state["recent_failures"] += 1
    finally:
        db.close()
