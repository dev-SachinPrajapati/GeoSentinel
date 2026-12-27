from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    # ── App ──────────────────────────────────────────────────────────────────
    APP_NAME:    str = "Disaster Monitor API"
    APP_VERSION: str = "1.0.0"
    DEBUG:       bool = False
    ENVIRONMENT: str = "production"

    # ── Database ─────────────────────────────────────────────────────────────
    DATABASE_URL:          str
    DATABASE_POOL_SIZE:    int = 10
    DATABASE_MAX_OVERFLOW: int = 20

    # ── Security ─────────────────────────────────────────────────────────────
    SECRET_KEY:             str
    ALLOWED_ORIGINS:        list[str] = ["http://localhost:3000"]
    RATE_LIMIT_PER_MINUTE:  int = 60

    # ── External API keys ────────────────────────────────────────────────────
    OPENWEATHER_API_KEY: str = ""
    NASA_FIRMS_API_KEY:  str = ""

    # ── External API URLs ────────────────────────────────────────────────────
    # 1. USGS — earthquakes (past 1 h, all magnitudes)
    USGS_API_URL: str = (
        "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_hour.geojson"
    )

    # 2. NASA FIRMS VIIRS — active wildfires (past 24 h, world)
    FIRMS_API_URL: str = (
        "https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/VIIRS_SNPP_NRT/world/1"
    )

    # 3. OpenWeatherMap — current weather per city
    OWM_API_URL: str = "https://api.openweathermap.org/data/2.5/weather"

    # 4. GDACS UN — global disaster RSS feed (all active events, no key)
    GDACS_RSS_URL: str = "https://www.gdacs.org/xml/rss.xml"

    # 5. NOAA NHC — active Atlantic/Pacific tropical storms (no key)
    NHC_API_URL: str = "https://www.nhc.noaa.gov/CurrentStorms.json"

    # 6. NOAA PTWC — tsunami warning Atom feeds (no key)
    PTWC_FEED_URLS: list[str] = [
        "https://tsunami.gov/events/xml/PHEBAtom.xml",
    ]

    # ── LLM (AI features) ─────────────────────────────────────────────────────
    # All LLM calls are async, timeout-bounded, and retried once. When disabled
    # or misconfigured, features fall back to deterministic templates.
    # Uses the OpenAI-compatible chat-completions format, which most local LLM
    # servers also support (Ollama, vLLM, LM Studio, llama.cpp, etc.).
    LLM_ENABLED:         bool = False
    LLM_API_KEY:         str = ""   # optional for local servers; never commit real keys
    LLM_BASE_URL:        str = "http://localhost:11434/v1"  # local default (e.g. Ollama)
    LLM_MODEL:           str = "llama3.1"
    LLM_TIMEOUT_SECONDS: float = 20.0
    LLM_JSON_MODE:       bool = False  # set true only if your local server supports response_format

    # ── Subscriptions / forward geocoding ──────────────────────────────────────
    # No paid API required. Point GEOCODER_BASE_URL at public Nominatim or a
    # self-hosted Nominatim/Photon endpoint; set a contact User-Agent.
    GEOCODER_BASE_URL: str = "https://nominatim.openstreetmap.org"
    GEOCODER_USER_AGENT: str = "GeoSentinel/1.0 (local-development)"
    GEOCODER_TIMEOUT_SECONDS: float = 10.0
    GEOCODER_MIN_INTERVAL_SECONDS: float = 1.0  # Nominatim usage policy
    SUBSCRIPTION_PARSE_RATE_LIMIT: str = "10/minute"
    SUBSCRIPTION_MAX_ACTIVE: int = 20
    SUBSCRIPTION_DEFAULT_RADIUS_KM: float = 50.0

    # ── Daily situation briefing ───────────────────────────────────────────────
    # In-process async scheduler; disable and call POST /api/v1/briefings/generate
    # from an external cron job if you prefer.
    BRIEFING_ENABLED: bool = True
    BRIEFING_HOUR_UTC: int = 6
    BRIEFING_LOOKBACK_HOURS: int = 24
    BRIEFING_GENERATE_RATE_LIMIT: str = "5/minute"

    # ── WebSocket ─────────────────────────────────────────────────────────────
    WS_HEARTBEAT_INTERVAL: int = 30

    # ── Ingestion ─────────────────────────────────────────────────────────────
    INGESTION_INTERVAL_SECONDS: int = 60

    # ── SMTP — OTP verification e-mails ───────────────────────────────────────
    SMTP_HOST:      str = "smtp.gmail.com"
    SMTP_PORT:      int = 587
    SMTP_USER:      str = ""   # your Gmail address
    SMTP_PASSWORD:  str = ""   # Gmail App Password (16 chars)
    SMTP_FROM_NAME: str = "GeoSentinel Disaster Monitor"

    class Config:
        env_file       = ".env"
        case_sensitive = True


@lru_cache()
def get_settings() -> Settings:
    return Settings()  # type: ignore