"""Data model of a batch: one brief (or a .txt/.md file) in, many images or videos out.

The dashboard pages "Ảnh hàng loạt" (``kind="image"``) and "Tạo video"
(``kind="video"``) share it."""

from __future__ import annotations

import time
import uuid
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

Aspect = Literal["auto", "1:1", "16:9", "9:16", "4:3", "3:4"]
"""``auto``: nothing is added, the prompt itself says what size it wants."""
Kind = Literal["image", "video"]
RefMode = Literal["reference", "first_frame", "edit", "extend"]
"""How a video uses its references: ``first_frame`` animates the first image (the
video starts on exactly that picture); ``reference`` keeps characters, products or
style consistent with them; ``edit`` changes the reference video; ``extend`` shoots
what happens after the reference video ends."""
VideoMode = Literal["edit", "extend"]
MAX_REFS = 4


class BatchStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    """Finished, but some items failed or were skipped."""
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class ItemStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class ItemDraft(BaseModel):
    """One image to make, as the analysis proposes it and the user edits it."""

    title: str = Field(default="", max_length=200)
    prompt: str = Field(min_length=1, max_length=4000)
    aspect: Aspect | None = None
    filename: str = Field(default="", max_length=150)
    """The file name the brief asks for (``banner_home.png``), used as is on download."""
    refs: list[int] = Field(default_factory=list[int], max_length=MAX_REFS)
    """Indexes into ``BatchOptions.refs``: this item's reference images."""


class AnalyzeRequest(BaseModel):
    kind: Kind = "image"
    split: Literal["auto", "whole"] = "auto"
    """``whole``: the text is one prompt, used as written (only a file name is taken out)."""
    text: str = Field(min_length=1, max_length=60000)
    aspect: Aspect = "1:1"
    style: str = Field(default="", max_length=400)
    max_items: int = Field(default=30, ge=1, le=100)
    use_ai: bool = True


class Analysis(BaseModel):
    title: str = ""
    style: str = ""
    items: list[ItemDraft] = Field(default_factory=list[ItemDraft])
    method: Literal["ai", "rules"] = "rules"
    warnings: list[str] = Field(default_factory=list[str])


class BatchOptions(BaseModel):
    kind: Kind = "image"
    title: str = Field(default="", max_length=200)
    style: str = Field(default="", max_length=400)
    """Appended to every prompt, so the whole batch shares one look."""
    aspect: Aspect = "1:1"
    per_item: int = Field(default=1, ge=1, le=4)
    items: list[ItemDraft] = Field(min_length=1, max_length=100)
    source: str = Field(default="", max_length=60000)
    duration: int = Field(default=5, ge=2, le=30)
    """Seconds per video (``kind="video"``); a hint muse.ai may round."""
    ref_mode: RefMode = "reference"
    refs: list[str] = Field(default_factory=list[str], max_length=40)
    """Reference files as data URLs (images; for videos also video and audio clips);
    items point at them by index."""


class Item(BaseModel):
    n: int
    title: str = ""
    prompt: str
    aspect: Aspect = "1:1"
    filename: str = ""
    refs: list[str] = Field(default_factory=list[str])
    """Stored reference files (images, video or audio clips)."""
    video_mode: VideoMode | None = None
    """Overrides the batch's ``ref_mode`` for this item (set by "continue this video")."""
    sound_from: str = ""
    """Reference clip whose sound the finished video gets (it keeps the clip's timing)."""
    images: list[str] = Field(default_factory=list[str])
    """Generated files: images, or videos in a ``kind="video"`` batch."""
    extra_pending: bool = False
    status: ItemStatus = ItemStatus.PENDING
    error: str | None = None


class Batch(BaseModel):
    id: str = Field(default_factory=lambda: "batch_" + uuid.uuid4().hex[:16])
    kind: Kind = "image"
    duration: int = 5
    ref_mode: RefMode = "reference"
    title: str = ""
    style: str = ""
    per_item: int = 1
    source: str = ""
    items: list[Item] = Field(default_factory=list[Item])
    status: BatchStatus = BatchStatus.QUEUED
    message: str = ""
    error: str | None = None
    warnings: list[str] = Field(default_factory=list[str])
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    def item(self, n: int) -> Item | None:
        return next((i for i in self.items if i.n == n), None)

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)
