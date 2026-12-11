"""Runtime settings, read from environment variables (see .env.example)."""
import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", "sqlite:///./shipsentinel.db"))
    admin_token: str = field(default_factory=lambda: os.getenv("ADMIN_TOKEN", "change-me-admin"))

    # AI
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", ""))
    anthropic_model: str = field(default_factory=lambda: os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"))
    llm_timeout_s: float = field(default_factory=lambda: float(os.getenv("LLM_TIMEOUT_S", "30")))

    # Risk rules
    buffer_days: int = field(default_factory=lambda: int(os.getenv("RISK_BUFFER_DAYS", "2")))
    silence_days: int = field(default_factory=lambda: int(os.getenv("SILENCE_DAYS", "3")))
    dispatch_lead_days: int = field(default_factory=lambda: int(os.getenv("DISPATCH_LEAD_DAYS", "4")))
    min_alert_confidence: float = field(default_factory=lambda: float(os.getenv("MIN_ALERT_CONFIDENCE", "0.6")))

    # Alerts
    smtp_host: str = field(default_factory=lambda: os.getenv("SMTP_HOST", ""))
    smtp_port: int = field(default_factory=lambda: int(os.getenv("SMTP_PORT", "587")))
    smtp_user: str = field(default_factory=lambda: os.getenv("SMTP_USER", ""))
    smtp_password: str = field(default_factory=lambda: os.getenv("SMTP_PASSWORD", ""))
    smtp_from: str = field(default_factory=lambda: os.getenv("SMTP_FROM", "alerts@slipwatch.local"))
    # WhatsApp Cloud API (Meta). Business-initiated messages must use an approved template
    # with one body variable, e.g. "Slip Watch alert: {{1}}".
    wa_token: str = field(default_factory=lambda: os.getenv("WA_TOKEN", ""))
    wa_phone_number_id: str = field(default_factory=lambda: os.getenv("WA_PHONE_NUMBER_ID", ""))
    wa_template: str = field(default_factory=lambda: os.getenv("WA_TEMPLATE", "slipwatch_alert"))
    wa_lang: str = field(default_factory=lambda: os.getenv("WA_LANG", "en"))
    wa_api_version: str = field(default_factory=lambda: os.getenv("WA_API_VERSION", "v21.0"))
    inbound_domain: str = field(default_factory=lambda: os.getenv("INBOUND_DOMAIN", "in.slipwatch.app"))

    # Public demo: rebuilds a demo company on start and shows a "View live demo" button on the login page.
    demo_mode: bool = field(default_factory=lambda: _bool("DEMO_MODE", False))
    demo_key: str = field(default_factory=lambda: os.getenv("DEMO_KEY", "demo-slipwatch"))
    demo_owner: str = field(default_factory=lambda: os.getenv("DEMO_OWNER", ""))

    # Jobs / data
    enable_scheduler: bool = field(default_factory=lambda: _bool("ENABLE_SCHEDULER", False))
    scheduler_interval_hours: float = field(default_factory=lambda: float(os.getenv("SCHEDULER_INTERVAL_HOURS", "24")))
    retention_days: int = field(default_factory=lambda: int(os.getenv("RETENTION_DAYS", "90")))

    @property
    def whatsapp_enabled(self) -> bool:
        return bool(self.wa_token and self.wa_phone_number_id)

    @property
    def llm_enabled(self) -> bool:
        return bool(self.anthropic_api_key)


settings = Settings()
