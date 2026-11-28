"""Pydantic schemas and validation models for Cron Scheduler & Notifier."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator

from app.cron_utils import CronSchedule, get_tz

JobType = Literal["http", "api", "command", "reminder"]
NotifyOn = Literal["match", "always", "change", "error"]
ChannelType = Literal[
    "ha_notify",
    "ha_persistent",
    "ha_service",
    "ha_event",
    "webhook",
    "ntfy",
    "discord",
    "slack",
    "telegram",
]


class JobPayload(BaseModel):
    """Create or update payload for a scheduled cron job."""

    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    enabled: bool = True
    job_type: JobType = "http"
    cron_expr: str = Field(..., min_length=1, max_length=100)
    timezone: str = Field(default="UTC", min_length=1, max_length=80)
    config: Dict[str, Any] = Field(default_factory=dict)
    notify_on: NotifyOn = "match"
    notify_on_error: bool = False
    cooldown_minutes: int = Field(default=60, ge=0, le=43200)
    channel_ids: List[str] = Field(default_factory=list)
    message_title: str = Field(default="Cron Alert: {{job_name}}", max_length=200)
    message_template: str = Field(
        default="{{summary}}\nTarget: {{target}}\nChecked at: {{timestamp}}",
        max_length=2000,
    )
    publish_ha_entity: bool = True
    fire_ha_event: bool = True
    ha_event_name: str = Field(default="cron_scheduler_triggered", min_length=1, max_length=80)

    @field_validator("cron_expr")
    @classmethod
    def validate_cron(cls, value: str) -> str:
        CronSchedule.parse(value)
        return value.strip()

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        get_tz(value)
        return value.strip()


class JobOut(JobPayload):
    """Stored job returned by API."""

    id: str
    slug: str
    ha_binary_sensor: str
    ha_sensor: str
    created_at: str
    updated_at: str
    last_run_at: Optional[str] = None
    next_run_at: Optional[str] = None
    last_status: Optional[str] = None
    last_summary: Optional[str] = None
    last_notified_at: Optional[str] = None
    last_matched: Optional[bool] = None
    is_running: bool = False


class ChannelPayload(BaseModel):
    """Create or update payload for a notification channel."""

    name: str = Field(..., min_length=1, max_length=100)
    channel_type: ChannelType
    enabled: bool = True
    is_default: bool = True
    config: Dict[str, Any] = Field(default_factory=dict)


class ChannelOut(ChannelPayload):
    """Stored notification channel returned by API."""

    id: str
    created_at: str
    updated_at: str


class JobRunOut(BaseModel):
    """Execution history entry for a job."""

    id: str
    job_id: str
    job_name: Optional[str] = None
    started_at: str
    finished_at: str
    duration_ms: int
    status: str
    matched: bool
    notified: bool
    summary: str
    output_excerpt: str = ""
    error: str = ""
    details: Dict[str, Any] = Field(default_factory=dict)
    has_details: bool = False


class CronPreviewRequest(BaseModel):
    cron_expr: str
    timezone: str = "UTC"
    count: int = Field(default=5, ge=1, le=20)
