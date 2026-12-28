"""Settings from the environment (or .env next to the app)."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    telegram_bot_token: str
    # Telegram user IDs allowed to use the bot, comma-separated. Anyone else is told their ID.
    allowed_user_ids: str = ""

    gemini_api_key: str = ""
    # Empty: pick the newest stable "flash" model the key can use.
    gemini_model: str = ""

    openrouter_api_key: str = ""
    # Empty: pick free (":free") models automatically. Only ":free" models are ever used.
    openrouter_model: str = ""

    # hh search subscriptions: how often to check the feeds and the lowest score worth sending.
    poll_interval_minutes: int = 30
    feed_min_score: int = 6
    hh_poll_interval_minutes: int = 10

    # Mini App: port of its web server (0 = off), a fixed public https URL if there is one,
    # otherwise the cloudflared quick-tunnel metrics address to learn the current URL from.
    web_port: int = 8080
    webapp_url: str = ""
    tunnel_metrics_url: str = ""

    db_path: str = "data/oclick.db"
    heartbeat_path: str = "data/heartbeat"
    log_level: str = "INFO"

    @property
    def allowed_ids(self) -> set[int]:
        ids = set()
        for part in self.allowed_user_ids.replace(";", ",").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                ids.add(int(part))
        return ids
