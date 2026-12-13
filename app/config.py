import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

SSY_MINI = "bytedance/doubao-seed-2-0-mini"


@dataclass(frozen=True)
class ProfileConfig:
    id: str
    directory: Path
    slots: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", self.id):
            raise ValueError("Profile id must contain 1–40 letters, digits, underscores or hyphens")
        if type(self.slots) is not int or self.slots < 1:
            raise ValueError("Profile slots must be a positive integer")
        object.__setattr__(self, "directory", self.directory.resolve())


def load_profiles(path: Path) -> tuple[ProfileConfig, ...]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list) or not rows:
            raise ValueError()
        configs = []
        for row in rows:
            if not isinstance(row, dict) or row.keys() != {"id", "directory", "slots"}:
                raise ValueError()
            if not isinstance(row["directory"], str) or not row["directory"].strip():
                raise ValueError()
            configs.append(ProfileConfig(row["id"], path.resolve().parent / row["directory"], row["slots"]))
        validate_profiles(configs)
        return tuple(configs)
    except (OSError, ValueError, TypeError):
        raise ValueError(f"Invalid profile configuration in {path}") from None


def validate_profiles(profiles) -> None:
    if len({profile.id.lower() for profile in profiles}) != len(profiles):
        raise ValueError("Profile IDs must be unique")
    paths = [os.path.normcase(str(profile.directory)) for profile in profiles]
    if len(set(paths)) != len(paths):
        raise ValueError("Profile directories must be unique")


@dataclass(frozen=True)
class Settings:
    api_keys: tuple[str, ...] = field(repr=False)
    admin_token: str = field(repr=False)
    l2_url: str = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
    l2_key: str = field(default="", repr=False)
    l2_model: str = ""
    l2_fallback_enabled: bool = False
    l1_enabled: bool = False
    total_timeout: float = 210
    l1_timeout: float = 150
    l2_timeout: float = 55
    cooldown: float = 300
    l1_web_authorized: bool = False
    l1_profile: Path = Path("data/browser_profile")
    l1_slots: int = 1
    l1_profiles: tuple[ProfileConfig, ...] = ()
    l1_selectors_file: Path = Path("data/doubao-selectors.json")
    l1_headless: bool = True
    l1_browser_channel: str | None = None
    trae_enabled: bool = False
    trae_url: str = ""
    trae_key: str = field(default="", repr=False)
    trae_model: str = ""
    trae_supports_vision: bool = False
    trae_native_json: bool = False
    trae_concurrency: int = 2
    trae_timeout: float = 120
    trae_failure_threshold: int = 3
    trae_cooldown: float = 120
    workbuddy_enabled: bool = False
    workbuddy_url: str = "http://127.0.0.1:7863"
    workbuddy_key: str = field(default="", repr=False)
    workbuddy_model: str = ""
    workbuddy_vision_model: str = ""
    workbuddy_supports_vision: bool = False
    workbuddy_native_json: bool = False
    workbuddy_concurrency: int = 2
    workbuddy_timeout: float = 120
    workbuddy_first_content_timeout: float = 25
    workbuddy_failure_threshold: int = 3
    workbuddy_cooldown: float = 120
    routing_policy: str = "split_by_modality"
    monitor_db: str = ""
    listingo_api_keys: tuple[str, ...] = field(default=(), repr=False)
    listingo_workbuddy_key: str = field(default="", repr=False)
    listingo_concurrency: int = 2
    ark_enabled: bool = False
    ark_clients: tuple[str, ...] = ()
    ark_concurrency: int = 2
    ark_daily_cny: str = "0"
    ark_price_model: str = ""
    ark_input_per_million: str = ""
    ark_output_per_million: str = ""
    ark_input_bound: int = 0
    ark_output_bound: int = 0
    ark_cooldown: int = 60
    ssy_enabled: bool = False
    ssy_url: str = "https://router.shengsuanyun.com/api/v1/chat/completions"
    ssy_key: str = field(default="", repr=False)
    ssy_model: str = SSY_MINI
    ssy_concurrency: int = 12
    ssy_timeout: float = 55
    ssy_daily_cny: str = "10"
    ssy_price_model: str = ""
    ssy_input_per_million: str = ""
    ssy_output_per_million: str = ""
    ssy_input_bound: int = 0
    ssy_output_bound: int = 0

    def __post_init__(self) -> None:
        if not self.api_keys or not all(self.api_keys) or not self.admin_token:
            raise ValueError("Configure GATEWAY_API_KEYS and GATEWAY_ADMIN_TOKEN")
        if self.admin_token in self.api_keys:
            raise ValueError("Use a separate admin token")
        dedicated = self.listingo_api_keys
        if self.listingo_workbuddy_key:
            dedicated += (self.listingo_workbuddy_key,)
        if (not all(k.strip() and k == k.strip() for k in dedicated)
                or len(set(dedicated)) != len(dedicated)
                or set(dedicated).intersection((*self.api_keys, self.admin_token, self.workbuddy_key,
                                                self.trae_key, self.l2_key))):
            raise ValueError("Listingo requires distinct client and Sidecar credentials")
        if self.listingo_concurrency < 1:
            raise ValueError("Listingo concurrency must be positive")
        if not 1 <= self.ssy_concurrency <= 12:
            raise ValueError("Invalid Shengsuanyun concurrency")
        if self.ssy_key and (self.ssy_key.strip() != self.ssy_key or self.ssy_key in (
                *dedicated, *self.api_keys, self.admin_token, self.workbuddy_key, self.trae_key, self.l2_key)):
            raise ValueError("Use a distinct Shengsuanyun API key")
        endpoint = urlsplit(self.ssy_url)
        if (endpoint.scheme != "https" or endpoint.hostname != "router.shengsuanyun.com"
                or endpoint.username is not None or endpoint.port not in (None, 443)
                or endpoint.query or endpoint.fragment
                or not re.fullmatch(r"/api/(?:projects/[a-zA-Z0-9_-]+/)?v1/chat/completions", endpoint.path)):
            raise ValueError("Invalid Shengsuanyun completion URL")
        if (self.ark_concurrency < 1 or self.ark_cooldown < 1
                or any(not re.fullmatch("[0-9a-f]{64}", item) for item in self.ark_clients)):
            raise ValueError("Invalid Listingo failover settings")
        validate_profiles(self.profiles)
        if bool(self.l2_key) != bool(self.l2_model):
            raise ValueError("Configure L2_API_KEY and L2_MODEL together")
        endpoint = urlsplit(self.l2_url)
        if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password:
            raise ValueError("L2_BASE_URL must be a full HTTPS completion URL")
        if self.trae_enabled:
            trae = urlsplit(self.trae_url)
            if (trae.scheme not in {"http", "https"} or not trae.hostname or trae.username is not None
                    or trae.query or trae.fragment or not self.trae_key.strip() or not self.trae_model.strip()):
                raise ValueError("Configure TRAE_BASE_URL, TRAE_API_KEY and TRAE_MODEL")
        if self.trae_concurrency < 1 or self.trae_failure_threshold < 1:
            raise ValueError("Trae concurrency and failure threshold must be positive")
        if self.workbuddy_enabled:
            workbuddy = urlsplit(self.workbuddy_url)
            if (workbuddy.scheme not in {"http", "https"} or not workbuddy.hostname
                    or workbuddy.username is not None or workbuddy.query or workbuddy.fragment
                    or not self.workbuddy_key.strip() or not self.workbuddy_model.strip()):
                raise ValueError("Configure WORKBUDDY_BASE_URL, WORKBUDDY_API_KEY and WORKBUDDY_MODEL")
            for model in (self.workbuddy_model, self.workbuddy_vision_model):
                name = model.removeprefix("cn:")
                if model and (not name or ":" in name or name != name.strip()):
                    raise ValueError("WorkBuddy requires a domestic model ID")
        if self.workbuddy_concurrency < 1 or self.workbuddy_failure_threshold < 1:
            raise ValueError("WorkBuddy concurrency and failure threshold must be positive")
        if self.routing_policy not in {"split_by_modality", "workbuddy_first", "trae_first", "web_first"}:
            raise ValueError("Invalid ROUTING_POLICY")
        for seconds in (self.total_timeout, self.l1_timeout, self.l2_timeout, self.ssy_timeout, self.cooldown,
                        self.trae_timeout, self.trae_cooldown, self.workbuddy_timeout,
                        self.workbuddy_first_content_timeout, self.workbuddy_cooldown):
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("Timeouts and cooldown must be finite and positive")

    @property
    def resilient_enabled(self) -> bool:
        return self.ark_enabled or self.ssy_enabled

    @property
    def l2_configured(self) -> bool:
        return bool(self.l2_key and self.l2_model)

    @property
    def l2_active(self) -> bool:
        return self.l2_fallback_enabled and self.l2_configured

    @property
    def profiles(self) -> tuple[ProfileConfig, ...]:
        return self.l1_profiles or (ProfileConfig("default", self.l1_profile, self.l1_slots),)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        env = os.environ

        def ssy(name, default=""):
            return env.get("LISTINGO_SHENGSUANYUN_" + name, default).strip()

        panel_key = env.get("WORKBUDDY_PANEL_TOKEN", "").strip()
        if panel_key and panel_key == ssy("API_KEY"):
            raise ValueError("Never use the panel token for Shengsuanyun")
        if panel_key and panel_key == env.get("LISTINGO_WORKBUDDY_API_KEY", "").strip():
            raise ValueError("Use a dedicated WorkBuddy client key, never the panel token")
        profile_file = env.get("L1_PROFILES_FILE", "").strip()
        return cls(
            api_keys=tuple(key.strip() for key in env.get("GATEWAY_API_KEYS", "").split(",") if key.strip()),
            admin_token=env.get("GATEWAY_ADMIN_TOKEN", "").strip(),
            listingo_api_keys=tuple(k.strip() for k in env.get("LISTINGO_API_KEYS", "").split(",") if k.strip()),
            listingo_workbuddy_key=env.get("LISTINGO_WORKBUDDY_API_KEY", "").strip(),
            listingo_concurrency=int(env.get("LISTINGO_MAX_CONCURRENCY", "2")),
            ark_enabled=env.get("LISTINGO_ARK_FAILOVER_ENABLED", "").lower() in {"1", "true"},
            ark_clients=tuple(v.strip() for v in env.get("LISTINGO_ARK_CLIENT_SHA256", "").split(",") if v.strip()),
            ark_concurrency=int(env.get("LISTINGO_ARK_MAX_CONCURRENCY", "2")),
            ark_daily_cny=env.get("LISTINGO_ARK_DAILY_CNY", "0"),
            ark_price_model=env.get("LISTINGO_ARK_PRICE_MODEL", "").strip(),
            ark_input_per_million=env.get("LISTINGO_ARK_INPUT_CNY_PER_MILLION", ""),
            ark_output_per_million=env.get("LISTINGO_ARK_OUTPUT_CNY_PER_MILLION", ""),
            ark_input_bound=int(env.get("LISTINGO_ARK_MAX_INPUT_TOKENS", "0")),
            ark_output_bound=int(env.get("LISTINGO_ARK_MAX_OUTPUT_TOKENS", "0")),
            ark_cooldown=int(env.get("LISTINGO_ARK_CB_COOLDOWN_SECONDS", "60")),
            ssy_enabled=ssy("FAILOVER_ENABLED").lower() in {"1", "true"},
            ssy_key=ssy("API_KEY"),
            ssy_url=ssy("BASE_URL", cls.ssy_url),
            ssy_model=ssy("MODEL", SSY_MINI),
            ssy_timeout=float(ssy("TIMEOUT_SECONDS", "55")),
            ssy_concurrency=int(ssy("MAX_CONCURRENCY", "12")),
            ssy_daily_cny=ssy("DAILY_CNY", "10"),
            ssy_price_model=ssy("PRICE_MODEL"),
            ssy_input_per_million=ssy("INPUT_CNY_PER_MILLION"),
            ssy_output_per_million=ssy("OUTPUT_CNY_PER_MILLION"),
            ssy_input_bound=int(ssy("MAX_INPUT_TOKENS", "0")),
            ssy_output_bound=int(ssy("MAX_OUTPUT_TOKENS", "0")),
            l2_url=env.get("L2_BASE_URL", cls.l2_url).strip(),
            l2_key=env.get("L2_API_KEY", "").strip(),
            l2_model=env.get("L2_MODEL", "").strip(),
            l2_fallback_enabled=env.get("L2_FALLBACK_ENABLED", "false").lower() in {"1", "true"},
            l1_enabled=env.get("L1_ENABLED", "false").lower() in {"1", "true"},
            total_timeout=float(env.get("GATEWAY_TOTAL_TIMEOUT", "210")),
            l1_timeout=float(env.get("L1_TIMEOUT_SECONDS", "150")),
            l2_timeout=float(env.get("L2_TIMEOUT_SECONDS", "55")),
            cooldown=float(env.get("L1_CB_COOLDOWN_SECONDS", "300")),
            l1_web_authorized=env.get("L1_WEB_AUTHORIZED", "false").lower() in {"1", "true"},
            l1_profile=Path(env.get("L1_PROFILE_DIR", str(cls.l1_profile))),
            l1_slots=int(env.get("L1_SLOTS", "1")),
            l1_profiles=load_profiles(Path(profile_file)) if profile_file else (),
            l1_selectors_file=Path(env.get("L1_SELECTORS_FILE", str(cls.l1_selectors_file))),
            l1_headless=env.get("L1_HEADLESS", "true").lower() in {"1", "true"},
            l1_browser_channel=env.get("L1_BROWSER_CHANNEL") or None,
            trae_enabled=env.get("TRAE_ENABLED", "false").lower() in {"1", "true"},
            trae_url=env.get("TRAE_BASE_URL", "").strip(),
            trae_key=env.get("TRAE_API_KEY", "").strip(),
            trae_model=env.get("TRAE_MODEL", "").strip(),
            trae_supports_vision=env.get("TRAE_SUPPORTS_VISION", "false").lower() in {"1", "true"},
            trae_native_json=env.get("TRAE_NATIVE_JSON", "false").lower() in {"1", "true"},
            trae_concurrency=int(env.get("TRAE_MAX_CONCURRENCY", "2")),
            trae_timeout=float(env.get("TRAE_TIMEOUT_SECONDS", "120")),
            trae_failure_threshold=int(env.get("TRAE_CB_FAILURE_THRESHOLD", "3")),
            trae_cooldown=float(env.get("TRAE_CB_COOLDOWN_SECONDS", "120")),
            workbuddy_enabled=env.get("WORKBUDDY_ENABLED", "false").lower() in {"1", "true"},
            workbuddy_url=env.get("WORKBUDDY_BASE_URL", cls.workbuddy_url).strip(),
            workbuddy_key=env.get("WORKBUDDY_API_KEY", "").strip(),
            workbuddy_model=env.get("WORKBUDDY_MODEL", "").strip(),
            workbuddy_vision_model=env.get("WORKBUDDY_VISION_MODEL", "").strip(),
            workbuddy_supports_vision=env.get("WORKBUDDY_SUPPORTS_VISION", "false").lower() in {"1", "true"},
            workbuddy_native_json=env.get("WORKBUDDY_NATIVE_JSON", "false").lower() in {"1", "true"},
            workbuddy_concurrency=int(env.get("WORKBUDDY_MAX_CONCURRENCY", "2")),
            workbuddy_timeout=float(env.get("WORKBUDDY_TIMEOUT_SECONDS", "120")),
            workbuddy_first_content_timeout=float(env.get("WORKBUDDY_FIRST_CONTENT_TIMEOUT_SECONDS", "25")),
            workbuddy_failure_threshold=int(env.get("WORKBUDDY_CB_FAILURE_THRESHOLD", "3")),
            workbuddy_cooldown=float(env.get("WORKBUDDY_CB_COOLDOWN_SECONDS", "120")),
            routing_policy=env.get("ROUTING_POLICY", "split_by_modality"),
            monitor_db=env.get("MONITOR_DB", "data/monitor/state.db")
            if env.get("WORKBUDDY_MONITOR_ENABLED", "").lower() in {"1", "true"} else "",
        )
