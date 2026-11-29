import os
from dataclasses import dataclass


@dataclass
class Settings:
    origin_url: str = "http://origin:8001"
    soft_ttl: float = 5.0
    hard_ttl: float = 30.0
    upstream_timeout: float = 10.0
    port: int = 8000

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            origin_url=os.environ.get("ORIGIN_URL", "http://origin:8001"),
            soft_ttl=float(os.environ.get("SOFT_TTL_SECONDS", "5")),
            hard_ttl=float(os.environ.get("HARD_TTL_SECONDS", "30")),
            upstream_timeout=float(os.environ.get("UPSTREAM_TIMEOUT_SECONDS", "10")),
            port=int(os.environ.get("PORT", "8000")),
        )

    def validate(self) -> None:
        if self.soft_ttl < 0:
            raise ValueError("SOFT_TTL_SECONDS must be >= 0")
        if self.hard_ttl <= self.soft_ttl:
            raise ValueError("HARD_TTL_SECONDS must be greater than SOFT_TTL_SECONDS")
        if self.upstream_timeout <= 0:
            raise ValueError("UPSTREAM_TIMEOUT_SECONDS must be > 0")
