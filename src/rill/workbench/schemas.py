"""Pydantic request schemas for the Rill Workbench HTTP/SSE API."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class DeliveryCheckPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["file_nonempty", "json_valid", "json_schema", "junit_passed", "human_review"]
    path: str | None = None
    required_keys: list[str] = Field(default_factory=list)
    nonempty_list_keys: list[str] = Field(default_factory=list)
    min_items: int = Field(default=0, ge=0)
    min_bytes: int = Field(default=1, ge=1)


class CreateTaskPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: str = Field(..., min_length=1, description="Authoritative initial user goal / task prompt")
    workdir: str = Field(..., min_length=1, description="Target workspace directory path")
    kind: Literal["run", "campaign"] = "run"
    interaction_mode: Literal["chat", "autonomous"] | None = None
    source_chat_id: str | None = None
    deliverable: str | None = None
    delivery_checks: list[DeliveryCheckPayload] | None = Field(default=None, min_length=1)
    acceptance: Literal["file_nonempty", "json_valid", "human_review"] = "human_review"
    title: str = ""
    session_dir: str | None = None
    out_dir: str | None = None
    profile: Literal["neutral", "objective", "security"] | None = None
    mode: Literal["ctf", "audit"] | None = None
    provider: str | None = None
    model: str | None = None
    effort: Literal["low", "medium", "high"] | None = None
    sandbox: Literal["local", "docker"] | None = None
    docker_image: str | None = None
    airgap: bool | None = None
    egress_allow: list[str] = Field(default_factory=list)
    extra_mounts: list[str] = Field(default_factory=list)
    shell: str | None = None
    max_turns: int | None = None
    max_wall_s: int | Literal["unlimited"] | None = None
    max_total_cost: float | Literal["unlimited"] | None = None
    max_subagents: int = 8
    enable_subagent: bool = False
    enable_goal_tool: bool | None = None
    enable_team_tool: bool | None = None
    settlement_enabled: bool | None = None
    settlement_max_turns: int = 4
    memory_path: str | None = None
    feature_overrides: dict[str, bool] = Field(default_factory=dict)
    # Campaign-specific
    wave_max_wall_s: int = 3600
    wave_max_turns: int | None = None
    max_waves: int | Literal["unlimited"] = 24
    stall_timeout_s: int = 600
    stuck_hard_stop: int = 4
    resume: bool = False
    enable_extensions: bool = True


class GoalDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: str = Field(min_length=1)
    approve: bool = Field(strict=True)
    note: str = ""


class GoalRevisePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str | None = None
    scope: list[str] | None = None
    note: str = ""


class TeamSteerPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    member: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)


class StopTaskPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = "user_requested"


class SendMessagePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1)


class AddModelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alias: str = Field(..., min_length=1)
    model: str = Field(..., min_length=1)
    api_base: str = Field(..., min_length=1)
    protocol: str = "openai-chat"
    api_key_env: str = ""
    api_key: str | None = None
    input_price_per_1m: float | None = None
    output_price_per_1m: float | None = None
    cached_price_per_1m: float | None = None
    free: bool = False
    max_concurrency: int = Field(default=3, ge=1)
    default_effort: Literal["low", "medium", "high"] = "medium"
    description: str = ""
    set_as_default: bool = False


class UpdateModelPayload(AddModelPayload):
    clear_key: bool = False


class ProviderCheckPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_base: str = Field(..., min_length=1)
    protocol: Literal["openai-chat", "openai-responses", "anthropic"]
    saved_alias: str | None = None
    api_key: str | None = None


class ModelTestPayload(ProviderCheckPayload):
    model: str = Field(..., min_length=1)


class UpdateConfigPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Any


class TrustWorkspacePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: str = Field(..., min_length=1)
    scopes: list[str] | None = None
    note: str = ""


class WorkerConfigPayload(BaseModel):
    """Partial nested patch for `<RILL_HOME>/worker.json`."""

    model_config = ConfigDict(extra="forbid")

    worker: dict[str, Any] | None = None
    recovery: dict[str, Any] | None = None
    budget: dict[str, Any] | None = None


class WorkerStopPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: bool = False
    timeout_s: float | None = Field(default=None, gt=0)


class AutostartActionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dry_run: bool = False


class BudgetUpdatePayload(BaseModel):
    """Explicit user update of global budget limits; omitted fields stay unchanged."""

    model_config = ConfigDict(extra="forbid")

    daily_limit_usd: float | None = Field(default=None, ge=0)
    monthly_limit_usd: float | None = Field(default=None, ge=0)
    timezone: str | None = None
    unknown_pricing_policy: Literal["block", "allow"] | None = None


class SchedulePayload(BaseModel):
    """Schedule create/update payload; field validation lives in `rill.service.scheduler`."""

    model_config = ConfigDict(extra="allow")


class ToggleExtensionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(strict=True)


class InstallExtensionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_path: str = Field(..., min_length=1)
    overwrite: bool = False
