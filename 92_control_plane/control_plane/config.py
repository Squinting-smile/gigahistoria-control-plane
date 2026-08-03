"""Environment-backed control-plane configuration."""

from __future__ import annotations

from dataclasses import dataclass
import os


def _bool_env(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    environment: str
    database_url: str
    public_origin: str
    session_hours: int
    secure_cookies: bool
    bootstrap_admin_email: str
    bootstrap_admin_password: str
    agent_id: str
    agent_secret: str

    @classmethod
    def from_env(cls) -> "Settings":
        environment = os.environ.get("CONTROL_PLANE_ENV", "development").strip().lower()
        settings = cls(
            environment=environment,
            database_url=os.environ.get(
                "CONTROL_PLANE_DATABASE_URL", "sqlite:///./control_plane.db"
            ),
            public_origin=os.environ.get("CONTROL_PLANE_PUBLIC_ORIGIN", "http://127.0.0.1:8780").rstrip("/"),
            session_hours=int(os.environ.get("CONTROL_PLANE_SESSION_HOURS", "8")),
            secure_cookies=_bool_env("CONTROL_PLANE_SECURE_COOKIES", environment == "production"),
            bootstrap_admin_email=os.environ.get("CONTROL_PLANE_BOOTSTRAP_ADMIN_EMAIL", "").strip().lower(),
            bootstrap_admin_password=os.environ.get("CONTROL_PLANE_BOOTSTRAP_ADMIN_PASSWORD", ""),
            agent_id=os.environ.get("GIGAHISTORIA_AGENT_ID", "").strip(),
            agent_secret=os.environ.get("GIGAHISTORIA_AGENT_SECRET", ""),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if not 1 <= self.session_hours <= 24:
            raise ValueError("CONTROL_PLANE_SESSION_HOURS must be between 1 and 24")
        if self.environment == "production":
            if self.database_url.startswith("sqlite"):
                raise ValueError("Production control plane requires PostgreSQL")
            if not self.public_origin.startswith("https://"):
                raise ValueError("Production CONTROL_PLANE_PUBLIC_ORIGIN must use HTTPS")
            if not self.secure_cookies:
                raise ValueError("Production requires secure cookies")
            if len(self.agent_secret) < 32:
                raise ValueError("Production GIGAHISTORIA_AGENT_SECRET must be at least 32 characters")
