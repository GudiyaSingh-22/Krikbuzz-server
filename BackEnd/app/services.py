import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from threading import RLock

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Ball, ChatMessage, Commentary, Match, Prediction, User


BUCKETS = ["0-5", "6-10", "11+"]


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def scorecard(db: Session, match_id: str) -> dict:
    match = db.get(Match, match_id)
    if match is None:
        return {}
    balls = db.scalars(
        select(Ball).where(Ball.match_id == match_id).order_by(Ball.seq)
    ).all()
    latest_innings = match.current_innings
    innings_balls = [ball for ball in balls if ball.innings_number == latest_innings]
    runs = sum(ball.total_runs for ball in innings_balls)
    wickets = sum(1 for ball in innings_balls if ball.wicket)
    legal = sum(1 for ball in innings_balls if ball.is_legal)
    overs = f"{legal // 6}.{legal % 6}"
    rate = round((runs * 6 / legal), 2) if legal else 0.0
    latest = innings_balls[-1] if innings_balls else None
    return {
        "match_id": match_id,
        "status": match.status,
        "home_team": match.home_team,
        "away_team": match.away_team,
        "innings": latest_innings,
        "runs": runs,
        "wickets": wickets,
        "legal_balls": legal,
        "overs": overs,
        "run_rate": rate,
        "latest": ball_payload(latest) if latest else None,
    }


def ball_payload(ball: Ball) -> dict:
    return {
        "type": "ball",
        "match_id": ball.match_id,
        "seq": ball.seq,
        "innings": ball.innings_number,
        "over": ball.over_number,
        "ball_in_over": ball.ball_in_over,
        "batter": ball.batter,
        "bowler": ball.bowler,
        "runs": ball.runs_batter,
        "extras": ball.extras,
        "extra_type": ball.extra_type,
        "total_runs": ball.total_runs,
        "wicket": ball.wicket,
        "wicket_type": ball.wicket_type,
        "is_legal": ball.is_legal,
        "created_at": ball.created_at.isoformat() if ball.created_at else utc_iso(),
    }


def leaderboard(db: Session, match_id: str) -> dict:
    predictions = db.scalars(
        select(Prediction).where(Prediction.match_id == match_id, Prediction.status == "scored")
    ).all()
    totals: dict[int, dict] = defaultdict(lambda: {"points": 0, "prediction_count": 0})
    for prediction in predictions:
        totals[prediction.user_id]["points"] += prediction.points
        totals[prediction.user_id]["prediction_count"] += 1

    rows = []
    for user_id, values in totals.items():
        user = db.get(User, user_id)
        if user:
            rows.append({"user_id": user_id, "display_name": user.name, **values})
    rows.sort(key=lambda row: (-row["points"], -row["prediction_count"], row["display_name"].lower(), row["user_id"]))
    ranked = []
    previous = None
    rank = 0
    for index, row in enumerate(rows, start=1):
        tie_key = (row["points"], row["prediction_count"])
        if tie_key != previous:
            rank = index
            previous = tie_key
        ranked.append({"rank": rank, **row})
    return {
        "match_id": match_id,
        "tie_break": "points descending, scored prediction count descending, display name ascending",
        "leaderboard": ranked,
    }


def grounded_answer(db: Session, match_id: str, question: str) -> dict:
    q = question.lower()
    balls = db.scalars(select(Ball).where(Ball.match_id == match_id).order_by(Ball.seq)).all()
    if not balls:
        return {
            "answer": "The match data does not contain an answer to that question yet.",
            "grounded": False,
            "source_note": "Based on match data",
            "source_facts": ["No deliveries are stored for this match."],
        }

    match = db.get(Match, match_id)
    latest_innings = match.current_innings if match else 1
    innings_balls = [ball for ball in balls if ball.innings_number == latest_innings]
    facts: list[str] = []
    answer: str | None = None

    if any(term in q for term in ("current score", "score", "runs", "wicket")):
        runs = sum(ball.total_runs for ball in innings_balls)
        wickets = sum(1 for ball in innings_balls if ball.wicket)
        legal = sum(1 for ball in innings_balls if ball.is_legal)
        overs = f"{legal // 6}.{legal % 6}"
        if "wickets" in q or "wickets have fallen" in q:
            answer = f"{wickets} wickets have fallen."
            facts = [f"wickets={wickets}", f"innings={latest_innings}"]
        else:
            answer = f"The current score is {runs} runs for {wickets} wickets after {overs} overs."
            facts = [f"runs={runs}", f"wickets={wickets}", f"overs={overs}", f"innings={latest_innings}"]

    if answer is None and any(term in q for term in ("top scorer", "highest score", "most runs", "leading batter")):
        totals: dict[str, int] = defaultdict(int)
        for ball in innings_balls:
            totals[ball.batter] += ball.runs_batter
        ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
        if ordered:
            batter, runs = ordered[0]
            answer = f"{batter} is the top scorer with {runs} runs."
            facts = [f"{name}={value} batter runs" for name, value in ordered[:5]]
        else:
            answer = "The match data does not contain top-scorer information yet."

    if answer is None and any(term in q for term in ("last over", "recent", "last delivery", "what happened")):
        latest = innings_balls[-1]
        outcome = f"{latest.total_runs} total run{'s' if latest.total_runs != 1 else ''}"
        if latest.wicket:
            outcome += f", wicket ({latest.wicket_type or 'wicket'})"
        if latest.extra_type:
            outcome += f", extra {latest.extra_type}"
        answer = f"The latest delivery was {latest.batter} against {latest.bowler}: {outcome}. Ball sequence {latest.seq}."
        facts = [
            f"seq={latest.seq}",
            f"batter={latest.batter}",
            f"bowler={latest.bowler}",
            f"total_runs={latest.total_runs}",
            f"wicket={str(latest.wicket).lower()}",
        ]

    if answer is None and any(term in q for term in ("leaderboard", "prediction standings", "leading")):
        board = leaderboard(db, match_id)["leaderboard"]
        if board:
            leader = board[0]
            answer = f"{leader['display_name']} is leading with {leader['points']} points."
            facts = [f"{row['display_name']}={row['points']} points" for row in board[:5]]
        else:
            answer = "The prediction leaderboard has no scored predictions yet."
            facts = ["No scored predictions stored."]

    if answer is None:
        answer = "The match data does not contain enough verified facts to answer that question."
        facts = [f"Available deliveries={len(innings_balls)}", f"innings={latest_innings}"]

    return {"answer": answer, "grounded": True, "source_note": "Based on match data", "source_facts": facts}


class RollingRateLimiter:
    def __init__(self):
        self._events: dict[tuple[str, int], list[datetime]] = defaultdict(list)
        self._lock = RLock()

    def allow(self, match_id: str, user_id: int, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        key = (match_id, user_id)
        cutoff = now - timedelta(seconds=10)
        with self._lock:
            events = [timestamp for timestamp in self._events[key] if timestamp > cutoff]
            if len(events) >= 5:
                self._events[key] = events
                return False
            events.append(now)
            self._events[key] = events
            return True


chat_limiter = RollingRateLimiter()


def moderate_text(text: str) -> tuple[bool, str]:
    blocked_terms = {"idiot", "stupid", "abuse", "kill", "hate", "spam"}
    normalized = text.lower()
    hits = [term for term in blocked_terms if term in normalized]
    if hits:
        return False, "disallowed_language"
    return True, "approved"
