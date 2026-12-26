from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field


class AuthRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    name: str | None = Field(default=None, max_length=100)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class UserResponse(BaseModel):
    id: int
    email: str
    name: str
    role: str


class LoginResponse(BaseModel):
    token: str
    user: UserResponse


class PredictionRequest(BaseModel):
    innings: int = Field(ge=1)
    over: int = Field(ge=1)
    bucket: Literal["0-5", "6-10", "11+"]


class ChatRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)


class AskResponse(BaseModel):
    answer: str
    grounded: bool = True
    source_note: str = "Based on match data"
    source_facts: list[str] = []


class SimulatorRequest(BaseModel):
    action: Literal["start", "pause", "resume", "trigger", "reset"] = "start"
