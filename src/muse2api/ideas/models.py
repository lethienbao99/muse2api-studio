"""Data of one idea search, saved as ``data/ideas/{id}.json``."""

from __future__ import annotations

import time
import uuid
from typing import Literal

from pydantic import BaseModel, Field

Region = Literal["vn", "cn", "intl"]
Market = Literal["vn", "intl"]
"""Who the films are for: decides setting, search terms and where crowding is measured."""
SearchStatus = Literal["running", "done", "failed"]
Level = Literal["low", "medium", "high"]


class SearchRequest(BaseModel):
    topic: str = Field(default="", max_length=200)
    regions: list[Region] = Field(default_factory=lambda: ["vn", "cn", "intl"], min_length=1, max_length=3)
    market: Market = "vn"


class Signal(BaseModel):
    """One thing a source says people watch or search for now."""

    ref: str = ""
    """Short id the model quotes ("S12"), so numbers and links never come from the model."""
    source: str
    title: str
    title_vi: str = ""
    """The model's translation of a foreign title."""
    detail: str = ""
    metric: str = ""
    url: str = ""
    checked: bool = True
    """False when a chat model reported it: the number was not read from the site itself."""


class SourceReport(BaseModel):
    name: str
    count: int = 0
    error: str = ""


class VideoSample(BaseModel):
    title: str
    url: str
    views: int
    channel: str
    subscribers: int | None = None


class Niche(BaseModel):
    """How crowded one topic is on YouTube, from YouTube's own numbers."""

    query: str
    score: int
    verdict: str
    level: Literal["good", "maybe", "bad"]
    popular: int
    """Videos of the last 90 days above 100,000 views."""
    small_wins: int
    """Channels under 10,000 subscribers with a video far above that."""
    per_week: float
    """New videos a week."""
    capped: bool = False
    """``per_week`` is a lower bound: YouTube returned a full page from under a day."""
    samples: list[VideoSample] = Field(default_factory=list)


class Idea(BaseModel):
    title: str
    idea: str
    """Ready for the film maker's "Tiêu đề ý tưởng"."""
    why: str = ""
    storytelling: str = ""
    audience: str = ""
    style: str = ""
    query: str = ""
    """What a viewer would type into YouTube for this kind of video."""
    crowding: Level | None = None
    """The model's guess of how many channels already do this; not a measurement."""
    evidence: list[Signal] = Field(default_factory=list)
    niche: Niche | None = None


class IdeaSearch(BaseModel):
    id: str = Field(default_factory=lambda: f"ideas_{uuid.uuid4().hex[:16]}")
    topic: str = ""
    regions: list[Region] = Field(default_factory=list)
    market: Market = "vn"
    status: SearchStatus = "running"
    stage: str = ""
    error: str = ""
    warnings: list[str] = Field(default_factory=list)
    sources: list[SourceReport] = Field(default_factory=list)
    ideas: list[Idea] = Field(default_factory=list)
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
