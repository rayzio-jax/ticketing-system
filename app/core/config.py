"""Global configs."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    app_name: str = "Ticketing API"
    booking_expire_minutes: int = 15
    max_booking_per_user: int = 10
    database_url: str
    test_database_url: str
    jwt_algorithm: str
    jwt_secret: str
    access_token_expiration_minutes: int
    refresh_token_expiration_days: int
    xendit_secret_key: str | None = None
    xendit_webhook_token: str | None = None
    xendit_success_return_url: str | None = None
    xendit_cancel_return_url: str | None = None


settings = Settings()  # pyright: ignore[reportCallIssue]
