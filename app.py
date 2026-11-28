from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import re
import secrets
import sqlite3
import time

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "wordle.db"
DATABASE_URL = os.getenv("DATABASE_URL")

with open(BASE_DIR / "answers.txt", "r", encoding="utf-8") as f:
    ANSWERS = [line.strip().lower() for line in f if line.strip()]

with open(BASE_DIR / "words.txt", "r", encoding="utf-8") as f:
    EXTRA_WORDS = [line.strip().lower() for line in f if line.strip()]

VALID_WORDS = set(ANSWERS) | set(EXTRA_WORDS)

app = FastAPI()


class DB:
    def __init__(self, conn, is_pg: bool):
        self.conn = conn
        self.is_pg = is_pg

    def execute(self, sql: str, params: tuple = ()):
        if self.is_pg:
            sql = sql.replace("?", "%s")
        return self.conn.execute(sql, params)


@contextmanager
def get_db():
    if DATABASE_URL:
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)
        try:
            yield DB(conn, is_pg=True)
            conn.commit()
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            yield DB(conn, is_pg=False)
            conn.commit()
        finally:
            conn.close()


def init_db():
    tables = [
        """
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            pin_hash TEXT NOT NULL,
            points INTEGER DEFAULT 0,
            played INTEGER DEFAULT 0,
            won INTEGER DEFAULT 0,
            streak INTEGER DEFAULT 0,
            max_streak INTEGER DEFAULT 0
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tokens (
            token TEXT PRIMARY KEY,
            username TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS scored_games (
            username TEXT NOT NULL,
            game_key TEXT NOT NULL,
            PRIMARY KEY (username, game_key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS lobbies (
            code TEXT PRIMARY KEY,
            answer TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS lobby_players (
            code TEXT NOT NULL,
            username TEXT NOT NULL,
            guesses_json TEXT NOT NULL,
            colors_json TEXT NOT NULL,
            status TEXT NOT NULL,
            points INTEGER DEFAULT 0,
            finished_at REAL,
            PRIMARY KEY (code, username)
        )
        """,
    ]
    for attempt in range(2):
        try:
            with get_db() as db:
                for ddl in tables:
                    db.execute(ddl)
            return
        except Exception:
            if attempt == 1:
                raise
            time.sleep(1)


init_db()


class AuthRequest(BaseModel):
    username: str
    pin: str


class GuessRequest(BaseModel):
    guess: str
    mode: str = "daily"
    date: str | None = None
    seed: str | None = None
    turn: int


class LobbyGuessRequest(BaseModel):
    guess: str


def hash_pin(username: str, pin: str) -> str:
    return hashlib.sha256(f"wordle-salt:{username}:{pin}".encode("utf-8")).hexdigest()


def get_optional_user(authorization: str | None) -> str | None:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.removeprefix("Bearer ").strip()
    with get_db() as db:
        row = db.execute("SELECT username FROM tokens WHERE token = ?", (token,)).fetchone()
        return row["username"] if row else None


def require_user(authorization: str | None) -> str:
    username = get_optional_user(authorization)
    if not username:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    return username


def get_user_stats(db: DB, username: str) -> dict:
    row = db.execute(
        "SELECT username, points, played, won, streak, max_streak FROM users WHERE username = ?",
        (username,),
    ).fetchone()
    return dict(row)


def calculate_points(won: bool, turns: int, is_daily: bool = False) -> int:
    if not won:
        return 0
    base = max(25, 100 - (turns - 1) * 15)
    return base + (15 if is_daily else 0)


def record_user_result(
    db: DB,
    username: str,
    game_key: str,
    won: bool,
    turns: int,
    is_daily: bool = False,
) -> int:
    already = db.execute(
        "SELECT 1 FROM scored_games WHERE username = ? AND game_key = ?",
        (username, game_key),
    ).fetchone()
    if already:
        return 0

    db.execute(
        "INSERT INTO scored_games (username, game_key) VALUES (?, ?)",
        (username, game_key),
    )
    earned = calculate_points(won, turns, is_daily=is_daily)
    user = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()

    new_played = user["played"] + 1
    new_won = user["won"] + (1 if won else 0)
    new_streak = (user["streak"] + 1) if won else 0
    new_max_streak = max(user["max_streak"], new_streak)
    new_points = user["points"] + earned

    db.execute(
        """
        UPDATE users
        SET points = ?, played = ?, won = ?, streak = ?, max_streak = ?
        WHERE username = ?
        """,
        (new_points, new_played, new_won, new_streak, new_max_streak, username),
    )
    return earned


def evaluate_guess(answer: str, guess: str) -> list[str]:
    colors = ["gray"] * 5
    answercopy = answer

    for i in range(5):
        if guess[i] == answer[i]:
            colors[i] = "green"
            answercopy = answercopy.replace(guess[i], "", 1)

    for i in range(5):
        if colors[i] == "gray" and guess[i] in answercopy:
            colors[i] = "yellow"
            answercopy = answercopy.replace(guess[i], "", 1)

    return colors


def validate_word(raw_guess: str) -> str:
    guess = raw_guess.strip().lower()
    if len(guess) != 5 or not guess.isalpha():
        raise HTTPException(
            status_code=400,
            detail="Guess a 5-letter word containing only letters (A-Z).",
        )
    if guess not in VALID_WORDS:
        raise HTTPException(
            status_code=400,
            detail=f"{guess.upper()} is not in the word list.",
        )
    return guess


def get_target_answer(payload: GuessRequest) -> str:
    if payload.mode == "daily":
        if not payload.date or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", payload.date):
            raise HTTPException(status_code=400, detail="Invalid date format.")
        client_date = datetime.strptime(payload.date, "%Y-%m-%d").date()
        utc_today = datetime.now(timezone.utc).date()
        if abs((client_date - utc_today).days) > 1:
            raise HTTPException(status_code=400, detail="Date out of range.")
        return random.Random(f"daily-wordle-{payload.date}").choice(ANSWERS)

    if payload.mode == "free":
        if not payload.seed or len(payload.seed) > 64:
            raise HTTPException(status_code=400, detail="Invalid free-play seed.")
        return random.Random(f"free-wordle-{payload.seed}").choice(ANSWERS)

    raise HTTPException(status_code=400, detail="Invalid game mode.")


def serialize_lobby(db: DB, code: str, viewer: str) -> dict:
    lobby = db.execute("SELECT * FROM lobbies WHERE code = ?", (code,)).fetchone()
    if not lobby:
        raise HTTPException(status_code=404, detail="Lobby not found.")

    rows = db.execute("SELECT * FROM lobby_players WHERE code = ?", (code,)).fetchall()

    players = []
    viewer_row = None

    for r in rows:
        guesses = json.loads(r["guesses_json"])
        colors = json.loads(r["colors_json"])
        is_viewer = r["username"] == viewer
        if is_viewer:
            viewer_row = r

        players.append(
            {
                "username": r["username"],
                "guesses_count": len(guesses),
                "guesses": guesses if is_viewer else None,
                "colors": colors,
                "status": r["status"],
                "points": r["points"],
                "finished_at": r["finished_at"],
            }
        )

    def rank_key(p: dict):
        if p["status"] == "won":
            return (0, p["guesses_count"], p["finished_at"] or 0)
        if p["status"] == "playing":
            return (1, -p["guesses_count"], 0)
        return (2, 7, p["finished_at"] or 0)

    players.sort(key=rank_key)

    viewer_done = viewer_row is not None and viewer_row["status"] in ("won", "lost")
    return {
        "code": lobby["code"],
        "created_by": lobby["created_by"],
        "players": players,
        "answer": lobby["answer"] if viewer_done else None,
    }


@app.get("/")
def serve_ui():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/api/ping")
def ping():
    with get_db() as db:
        db.execute("SELECT 1")
    return {"ok": True}


@app.post("/api/auth")
def login_or_register(payload: AuthRequest):
    username = payload.username.strip().lower()
    pin = payload.pin.strip()

    if not re.fullmatch(r"[a-z0-9_]{2,16}", username):
        raise HTTPException(
            status_code=400,
            detail="Username must be 2–16 characters (letters, numbers, _).",
        )
    if not re.fullmatch(r"\d{4}", pin):
        raise HTTPException(status_code=400, detail="PIN must be 4 digits.")

    pin_hashed = hash_pin(username, pin)

    with get_db() as db:
        user = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if user:
            if user["pin_hash"] != pin_hashed:
                raise HTTPException(status_code=401, detail="Wrong PIN for this username.")
        else:
            db.execute(
                "INSERT INTO users (username, pin_hash) VALUES (?, ?)",
                (username, pin_hashed),
            )

        token = secrets.token_hex(24)
        db.execute("INSERT INTO tokens (token, username) VALUES (?, ?)", (token, username))
        stats = get_user_stats(db, username)

    return {"token": token, "user": stats}


@app.get("/api/me")
def get_me(authorization: str | None = Header(default=None)):
    username = require_user(authorization)
    with get_db() as db:
        return {"user": get_user_stats(db, username)}


@app.get("/api/leaderboard")
def get_leaderboard():
    with get_db() as db:
        rows = db.execute(
            """
            SELECT username, points, played, won, streak, max_streak
            FROM users
            ORDER BY points DESC, won DESC, max_streak DESC
            LIMIT 20
            """
        ).fetchall()
        return {"leaderboard": [dict(r) for r in rows]}


@app.post("/api/guess")
def check_guess(payload: GuessRequest, authorization: str | None = Header(default=None)):
    guess = validate_word(payload.guess)
    answer = get_target_answer(payload)
    colors = evaluate_guess(answer, guess)
    won = guess == answer
    game_over = won or payload.turn >= 6

    username = get_optional_user(authorization)
    earned = 0
    user_stats = None

    if username:
        with get_db() as db:
            if game_over:
                game_key = (
                    f"daily:{payload.date}"
                    if payload.mode == "daily"
                    else f"free:{payload.seed}"
                )
                earned = record_user_result(
                    db,
                    username=username,
                    game_key=game_key,
                    won=won,
                    turns=payload.turn,
                    is_daily=(payload.mode == "daily"),
                )
            user_stats = get_user_stats(db, username)

    return {
        "colors": colors,
        "won": won,
        "answer": answer if game_over else None,
        "points_earned": earned,
        "user": user_stats,
    }


@app.post("/api/lobby")
def create_lobby(authorization: str | None = Header(default=None)):
    username = require_user(authorization)
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

    with get_db() as db:
        while True:
            code = "".join(secrets.choice(alphabet) for _ in range(6))
            exists = db.execute("SELECT 1 FROM lobbies WHERE code = ?", (code,)).fetchone()
            if not exists:
                break

        answer = secrets.choice(ANSWERS)
        db.execute(
            "INSERT INTO lobbies (code, answer, created_by, created_at) VALUES (?, ?, ?, ?)",
            (code, answer, username, time.time()),
        )
        db.execute(
            """
            INSERT INTO lobby_players (code, username, guesses_json, colors_json, status)
            VALUES (?, ?, '[]', '[]', 'playing')
            """,
            (code, username),
        )
        return serialize_lobby(db, code, username)


@app.get("/api/lobby/{code}")
def get_or_join_lobby(code: str, authorization: str | None = Header(default=None)):
    username = require_user(authorization)
    clean_code = code.strip().upper()

    with get_db() as db:
        lobby = db.execute("SELECT * FROM lobbies WHERE code = ?", (clean_code,)).fetchone()
        if not lobby:
            raise HTTPException(status_code=404, detail="Lobby not found.")

        player = db.execute(
            "SELECT 1 FROM lobby_players WHERE code = ? AND username = ?",
            (clean_code, username),
        ).fetchone()
        if not player:
            db.execute(
                """
                INSERT INTO lobby_players (code, username, guesses_json, colors_json, status)
                VALUES (?, ?, '[]', '[]', 'playing')
                """,
                (clean_code, username),
            )

        return serialize_lobby(db, clean_code, username)


@app.post("/api/lobby/{code}/guess")
def submit_lobby_guess(
    code: str,
    payload: LobbyGuessRequest,
    authorization: str | None = Header(default=None),
):
    username = require_user(authorization)
    clean_code = code.strip().upper()
    guess = validate_word(payload.guess)

    with get_db() as db:
        lobby = db.execute("SELECT * FROM lobbies WHERE code = ?", (clean_code,)).fetchone()
        if not lobby:
            raise HTTPException(status_code=404, detail="Lobby not found.")

        player = db.execute(
            "SELECT * FROM lobby_players WHERE code = ? AND username = ?",
            (clean_code, username),
        ).fetchone()
        if not player:
            raise HTTPException(status_code=400, detail="Join the lobby first.")
        if player["status"] != "playing":
            raise HTTPException(status_code=400, detail="You already finished this round.")

        guesses = json.loads(player["guesses_json"])
        colors_list = json.loads(player["colors_json"])

        colors = evaluate_guess(lobby["answer"], guess)
        guesses.append(guess)
        colors_list.append(colors)

        won = guess == lobby["answer"]
        lost = (not won) and len(guesses) >= 6
        new_status = "won" if won else ("lost" if lost else "playing")
        finished_at = time.time() if new_status != "playing" else None

        earned = 0
        if new_status != "playing":
            earned = record_user_result(
                db,
                username=username,
                game_key=f"lobby:{clean_code}:{username}",
                won=won,
                turns=len(guesses),
                is_daily=False,
            )

        db.execute(
            """
            UPDATE lobby_players
            SET guesses_json = ?, colors_json = ?, status = ?, points = ?, finished_at = ?
            WHERE code = ? AND username = ?
            """,
            (
                json.dumps(guesses),
                json.dumps(colors_list),
                new_status,
                earned,
                finished_at,
                clean_code,
                username,
            ),
        )

        lobby_data = serialize_lobby(db, clean_code, username)
        lobby_data["points_earned"] = earned
        lobby_data["user"] = get_user_stats(db, username)
        return lobby_data
