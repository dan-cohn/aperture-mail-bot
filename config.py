from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # GCP
    gcp_project_id: str = "aperture-prod-20260221"
    firestore_database: str = "aperture-db"
    pubsub_topic: str = "aperture-gmail-push"
    pubsub_subscription: str = "aperture-gmail-push-sub"

    # Telegram
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_webhook_secret: str = ""  # set via TELEGRAM_WEBHOOK_SECRET in .env

    # LLM
    gemini_api_key: str
    llm_provider: str = "gemini"          # "gemini" | "claude" | "openai"
    gemini_model: str = "gemini-3.5-flash-lite"  # override via GEMINI_MODEL in .env

    # Archive gate (triage/decisions_gate.py). A cheap second opinion from
    # Gemini's Decisions API before mail is archived unseen. OFF by default: it
    # is an accuracy improvement on the archive path, not a dependency of it, so
    # it ships dark and is switched on with DECISIONS_GATE_ENABLED=true.
    # Threshold 0.85 is deliberately high — a false promotion costs a glance at
    # the inbox, but a chatty gate undoes the point of archiving at all.
    decisions_gate_enabled: bool = False
    decisions_model: str = "gemini-decision-1"
    decisions_gate_threshold: float = 0.85
    decisions_timeout_seconds: float = 10.0

    # Radar (radar/router.py) — tagged items from Dan's own signal producers.
    # Contract: https://claude.ai/artifact/KRHqjTs2EbN1xYNLdrvfRP (settled 2026-12-11).
    # The plus-address suffix that routes a message down the radar path.
    radar_address_tag: str = "radar"
    # NOW cap: at most this many Telegram alerts per rolling window; the rest are
    # demoted to READ. This cap is what keeps Aperture the only interrupt authority
    # — without it, whoever writes [RADAR:NOW] decides when Dan is pinged.
    radar_now_cap: int = 5
    radar_now_window_days: int = 7
    # A URL seen within this many days is a repeat: no second alert, no second save.
    radar_dedupe_days: int = 30

    # Advisor (ADAM, notifications/advisor.py) — a SEPARATE Telegram bot, so its
    # chat can be muted without muting Aperture's alerts.
    advisor_bot_token: str = ""  # ADVISOR_BOT_TOKEN
    # Guards ONLY /internal/advisor-* — deliberately not INTERNAL_SECRET, which also
    # guards every digest and maintenance trigger. A leaked producer credential can
    # post a question and read replies, and nothing else.
    advisor_api_token: str = ""  # ADVISOR_API_TOKEN

    # Cloud Run (set after first deployment)
    cloud_run_url: str = ""  # e.g. https://aperture-xxxx-uc.a.run.app
    cloud_run_region: str = "us-central1"

    # Dashboard VM control server
    dashboard_vm_control_url: str = ""  # e.g. http://1.2.3.4:9090

    # Matter reading app
    matter_api_key: str = ""  # set via MATTER_API_KEY in .env

    # Internal endpoint security
    internal_secret: str = ""  # set via INTERNAL_SECRET in .env

    # App
    timezone: str = "America/New_York"  # for digest schedule display
    log_level: str = "INFO"
    environment: str = "development"

    @property
    def pubsub_topic_path(self) -> str:
        return f"projects/{self.gcp_project_id}/topics/{self.pubsub_topic}"

    @property
    def pubsub_subscription_path(self) -> str:
        return f"projects/{self.gcp_project_id}/subscriptions/{self.pubsub_subscription}"


settings = Settings()
