import secrets

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "sqlite:///./krikbuzz.db"
    jwt_secret: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    jwt_expire_minutes: int = 60
    cors_origins: str = "http://localhost:8000,http://127.0.0.1:8000"
    admin_email: str | None = None
    admin_password: str | None = None

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
