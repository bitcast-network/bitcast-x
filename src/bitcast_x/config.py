"""Typed runtime configuration for Bitcast X v3."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from bittensor.sp_core import ss58_decode
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from bitcast_x.campaign_urls import CAMPAIGN_FEED_URL
from bitcast_x.qualification import (
    PUBLIC_QUALIFICATION_OWNER_HOTKEY,
    QualificationConfig,
    QualificationSchedule,
    resolve_qualification_policy,
)

# Public SDK name that miner integrations import from here.
QUALIFICATION_OWNER_HOTKEY = PUBLIC_QUALIFICATION_OWNER_HOTKEY


class Settings(BaseSettings):
    """Environment-driven settings shared by miner and validator processes."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="BITCAST_X_",
        extra="ignore",
        frozen=True,
    )

    network: str = "finney"
    netuid: int = 93
    mechanism_id: int = 1
    wallet_name: str = "default"
    wallet_hotkey: str = "default"
    wallet_path: Path = Path.home() / ".bittensor" / "wallets"
    state_dir: Path = Path.home() / ".bitcast-x"
    host: str = "0.0.0.0"  # noqa: S104 - miner service must be externally reachable
    port: int = Field(default=8095, ge=1, le=65535)
    public_ip: str | None = None
    auth_max_age_seconds: float = Field(default=10.0, gt=0)
    auth_allowed_skew_seconds: float = Field(default=2.0, ge=0)
    validator_requests_per_minute: int = Field(default=120, ge=1, le=10_000)
    request_timeout_seconds: float = Field(default=15.0, gt=0)
    max_request_bytes: int = Field(default=16_384, ge=1)
    max_response_bytes: int = Field(default=2_000_000, ge=1)
    campaign_feed_max_response_bytes: int = Field(default=16_000_000, ge=1)
    max_batches_per_page: int = Field(default=50, ge=1, le=50)
    campaign_feed_url: str | None = CAMPAIGN_FEED_URL
    miner_api_token: SecretStr | None = Field(default=None, repr=False)
    # When set, run-miner-api serves /api/v1 on this port instead of on `port`,
    # so the bearer token never shares the public validator listener.
    miner_api_port: int | None = Field(default=None, ge=1, le=65535)
    miner_api_host: str = "127.0.0.1"
    miner_api_commit_timeout_seconds: float = Field(default=90.0, gt=0, le=300)
    miner_results_api_url: str = "https://bitcast-api.bitcast.network"
    miner_results_poll_seconds: float = Field(default=30.0, ge=5.0, le=300.0)
    miner_enabled_ecosystem_ids: tuple[str, ...] = ()
    # Hotkey that receives this miner's surplus weight. Unset clears an earlier choice.
    miner_surplus_beneficiary: str | None = None
    qualification_owner_hotkey: str | None = PUBLIC_QUALIFICATION_OWNER_HOTKEY
    qualification_minimum_alpha: str = "15000"
    qualification_minimum_self_stake_alpha: str | None = None
    qualification_effective_block: int = Field(default=0, ge=0)
    qualification_schedule_json: str | None = Field(default=None, repr=False)
    batch_max_age_seconds: float = Field(default=5.0, gt=0)
    batch_max_events: int = Field(default=100, ge=1, le=65_535)
    batch_max_bytes: int = Field(default=512_000, ge=1)
    pending_max_events: int = Field(default=10_000, ge=1)
    pending_max_bytes: int = Field(default=50_000_000, ge=1)
    validator_poll_seconds: float = Field(default=12.0, gt=0)
    validator_max_concurrency: int = Field(default=16, ge=1, le=256)
    validator_preview_max_concurrency: int = Field(default=2, ge=1, le=16)
    desearch_api_key: str | None = Field(default=None, repr=False)
    # Desearch asks an account to spread its X searches evenly, about 10 a minute in all.
    desearch_searches_per_minute: float = Field(default=3.0, gt=0)
    openrouter_api_key: str | None = Field(default=None, repr=False)
    llm_tweet_max_length: int = Field(default=10_000, ge=1, le=100_000)
    enable_data_publish: bool = True
    enable_weight_submission: bool = True
    weight_epoch_blocks: int = Field(default=100, ge=1)
    weight_version_key: int = Field(default=0, ge=0)
    data_client_url: str = "https://ingestion.bitcast.network:443"
    ops_host: str = "0.0.0.0"  # noqa: S104 - container health endpoint
    ops_port: int = Field(default=8096, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"
    # Logs go to the shared write-only Grafana Loki stack once BITCAST_X_LOKI_TOKEN is set.
    # Override the URL and username for another stack, or set the URL empty to disable.
    loki_url: str | None = "https://logs-prod-042.grafana.net"
    loki_username: str | None = "1693344"
    loki_token: SecretStr | None = Field(default=None, repr=False)
    auto_update: bool = False
    auto_update_ref: str = "origin/main"
    auto_update_interval_seconds: float = Field(default=900.0, ge=60.0)
    auto_update_startup_grace_seconds: float = Field(default=30.0, ge=5.0)
    auto_update_shutdown_timeout_seconds: float = Field(default=3600.0, ge=30.0)
    auto_update_dir: Path = Path.home() / ".cache" / "bitcast-x" / "updates"

    @field_validator("miner_enabled_ecosystem_ids")
    @classmethod
    def unique_ecosystems(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Keep operator filtering deterministic and reject ambiguous blanks."""

        if any(not ecosystem_id.strip() for ecosystem_id in value):
            raise ValueError("enabled ecosystem ids must not be blank")
        return tuple(dict.fromkeys(ecosystem_id.strip() for ecosystem_id in value))

    @field_validator("miner_surplus_beneficiary")
    @classmethod
    def valid_surplus_beneficiary(cls, value: str | None) -> str | None:
        """Treat a blank value as unset and reject a malformed ss58 hotkey."""

        if value is None or not value.strip():
            return None
        value = value.strip()
        try:
            ss58_decode(value)
        except ValueError as exc:
            raise ValueError(f"surplus beneficiary is not a valid ss58 hotkey: {exc}") from exc
        return value

    def missing_validator_settings(self) -> list[str]:
        """Return the settings validator reconciliation, rewards and publishing still need."""

        missing: list[str] = []
        if not self.campaign_feed_url:
            missing.append("BITCAST_X_CAMPAIGN_FEED_URL")
        if not self.desearch_api_key:
            missing.append("BITCAST_X_DESEARCH_API_KEY")
        if not self.openrouter_api_key:
            missing.append("BITCAST_X_OPENROUTER_API_KEY")
        if self.qualification_policy is None:
            missing.append("BITCAST_X_QUALIFICATION_OWNER_HOTKEY")
        return missing

    @property
    def qualification_policy(self) -> QualificationConfig | QualificationSchedule | None:
        """Return the release-pinned Finney policy or a non-Finney override."""

        return resolve_qualification_policy(
            network=self.network,
            netuid=self.netuid,
            schedule_json=self.qualification_schedule_json,
            owner_hotkey=self.qualification_owner_hotkey,
            minimum_conviction_alpha=self.qualification_minimum_alpha,
            minimum_self_stake_alpha=self.qualification_minimum_self_stake_alpha,
            effective_block=self.qualification_effective_block,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide immutable settings object."""

    return Settings()
