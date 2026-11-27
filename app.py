from datetime import datetime, timezone
from pathlib import Path
import random
import re

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent

with open(BASE_DIR / "answers.txt", "r", encoding="utf-8") as f:
    ANSWERS = [line.strip().lower() for line in f if line.strip()]

with open(BASE_DIR / "words.txt", "r", encoding="utf-8") as f:
    EXTRA_WORDS = [line.strip().lower() for line in f if line.strip()]

VALID_WORDS = set(ANSWERS) | set(EXTRA_WORDS)

app = FastAPI()


class GuessRequest(BaseModel):
    guess: str
    date: str
    turn: int


def get_daily_answer(date_str: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise HTTPException(status_code=400, detail="Invalid date format.")

    client_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    utc_today = datetime.now(timezone.utc).date()

    # Allow +/- 1 day to respect local timezones while blocking future-date spoilers
    if abs((client_date - utc_today).days) > 1:
        raise HTTPException(status_code=400, detail="Date out of range.")

    rng = random.Random(f"daily-wordle-{date_str}")
    return rng.choice(ANSWERS)


def evaluate_guess(answer: str, guess: str) -> list[str]:
    colors = ["gray"] * 5
    answercopy = answer

    # Pass 1: exact matches (greens)
    for i in range(5):
        if guess[i] == answer[i]:
            colors[i] = "green"
            answercopy = answercopy.replace(guess[i], "", 1)

    # Pass 2: wrong-position matches (yellows)
    for i in range(5):
        if colors[i] == "gray" and guess[i] in answercopy:
            colors[i] = "yellow"
            answercopy = answercopy.replace(guess[i], "", 1)

    return colors


@app.get("/")
def serve_ui():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.post("/api/guess")
def check_guess(payload: GuessRequest):
    guess = payload.guess.strip().lower()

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

    answer = get_daily_answer(payload.date)
    colors = evaluate_guess(answer, guess)
    won = guess == answer
    game_over = won or payload.turn >= 6

    return {
        "colors": colors,
        "won": won,
        "answer": answer if game_over else None,
    }
