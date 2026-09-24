from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://verkada:verkada@postgres:5432/vfusion"
    redis_url: str = "redis://redis:6379/0"
    # Empty means "generate and persist one on first boot" — see
    # app/security/keys.py, which also treats the old "dev-secret-change-me"
    # / "change-me-in-prod" defaults as unset. The literal default is gone
    # because it was a published signing key sitting in a public repo: inert
    # since keys.py landed, but every scanner that reads this file flags it,
    # and arguing with them is more expensive than deleting it.
    secret_key: str = ""
    fernet_key: str = ""
    cors_origins: str = "http://localhost:5173"
    # Set by named-tunnel deploys (Cloudflare Tunnel with a custom domain).
    # The Webhook Explorer banner displays this URL so users know what to paste
    # into Verkada Command. Quick-mode deploys auto-discover instead.
    public_webhook_base: str = ""
    # Explorer → Audit log: "ip-api" (default; ip-api.com, keyless) or
    # "off". Only the IP addresses on audit rows are ever sent, and only
    # when someone opens the page. See app/audit/geoip.py.
    geoip_provider: str = "ip-api"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
