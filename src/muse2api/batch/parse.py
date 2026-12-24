"""Turn a long brief into a list of image or video prompts.

Two ways, and the second backs up the first:

* ``analysis_prompt`` / ``apply_analysis``: the chat model reads the brief, whatever
  its shape (a list of prompts, a product sheet, "make 20 images of ..."), and
  answers with one JSON object listing the images.
* ``rule_items``: no model. Reads the brief's own structure: numbered or bulleted
  list items, then markdown sections, then paragraphs, then lines.
"""

from __future__ import annotations

import re
from typing import Any, cast

from ..film.script import extract_json
from .models import Analysis, Aspect, ItemDraft

ASPECTS: tuple[Aspect, ...] = ("1:1", "16:9", "9:16", "4:3", "3:4")
MIN_PROMPT = 12
"""Shorter list items or lines are labels, not prompts."""

_LIST_ITEM = re.compile(r"^\s{0,6}(?:\d{1,3}[.)]|[-*+•])\s+(.+)$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_LABEL = re.compile(r"^\s*(?:\*\*)?(?:prompt|mô tả|mo ta|description)(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*",
                    re.IGNORECASE)
_TITLE_SPLIT = re.compile(
    r"^\*\*(.{2,80}?)\*\*\s*[:：\-–—]?\s*(.+)$|^([^:：]{2,60})[:：]\s+(.{" + str(MIN_PROMPT) + r",})$")
_FENCE = re.compile(r"^\s*```")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
VIDEO_EXTS = (".mp4", ".mov", ".webm")
# "đặt tên là banner_home.png", "tên file: sp-01", "(filename: hero)", "save as `x.jpg`"
_NAME_LABEL = re.compile(
    r"[(\[]?\s*(?:tên\s*file|tên\s*ảnh|ten\s*file|ten\s*anh|đặt\s*tên(?:\s*file|\s*ảnh)?(?:\s*là)?"
    r"|dat\s*ten(?:\s*la)?|lưu\s*(?:thành|với\s*tên|tên|là)|file\s*name|filename|save\s*as|output)"
    r"\s*[:=：]?\s*(?:[`\"'“‘]([^`\"'”’\n]{1,150})[`\"'”’]|([^\s`\"'”’,;()\[\]]+))\s*[)\]]?",
    re.IGNORECASE)
# any bare token that is an image or video file name: "banner_home.png", "intro.mp4"
_NAME_EXT = re.compile(r"[`\"'“‘]([^`\"'”’\n]{1,150}\.(?:png|jpe?g|webp|mp4|mov|webm))[`\"'”’]"
                       r"|([^\s`\"'”’,;()\[\]<>|*?]+\.(?:png|jpe?g|webp|mp4|mov|webm))\b",
                       re.IGNORECASE)
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_MD_NOISE = re.compile(r"\*\*|__|`")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", _MD_NOISE.sub("", text)).strip()


def clean_filename(name: str) -> str:
    """The name as the user wrote it, minus what no file system accepts."""
    name = _BAD_NAME_CHARS.sub("_", name.strip().strip("`\"'“”‘’"))
    return name.rstrip(". ")[:150]


def _take_filename(text: str) -> tuple[str, str]:
    """(file name the text asks for, the text without that request)."""
    for pattern in (_NAME_LABEL, _NAME_EXT):
        if m := pattern.search(text):
            name = clean_filename(m.group(1) or m.group(2))
            if name:
                rest = (text[:m.start()] + " " + text[m.end():]).strip()
                return name, re.sub(r"\s+([,.;])", r"\1", rest).strip(" ,;-–—")
    return "", text


def _split_title(text: str) -> tuple[str, str]:
    """``**Title**: prompt`` or ``Title: prompt`` -> (title, prompt)."""
    m = _TITLE_SPLIT.match(text.strip())
    if not m:
        return "", text
    title, body = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
    return _clean(title), body


def _draft(title: str, body: str, filename: str = "") -> ItemDraft | None:
    if not filename:
        filename, body = _take_filename(body)
    if not filename:
        filename, rest = _take_filename(title)
        # "## banner.png" names the file; keep the name as the title too.
        title = rest or filename
    prompt = _clean(_LABEL.sub("", body))
    if len(prompt) < MIN_PROMPT:
        return None
    return ItemDraft(title=_clean(title)[:200], prompt=prompt[:4000], filename=filename)


def _entry(text: str) -> ItemDraft | None:
    """One list item, paragraph or line: its file name first, so a ``tên file: x``
    inside it is not read as a ``Title: prompt`` split."""
    filename, text = _take_filename(text)
    title, body = _split_title(text)
    return _draft(title, body, filename)


def _strip_fences(lines: list[str]) -> list[str]:
    """Keep the text inside code fences but drop the fence lines themselves."""
    return [ln for ln in lines if not _FENCE.match(ln)]


def _from_list(lines: list[str]) -> list[ItemDraft]:
    items: list[ItemDraft] = []
    current: list[str] | None = None

    def flush() -> None:
        if current is not None and (d := _entry(" ".join(current))):
            items.append(d)

    for ln in lines:
        if _HEADING.match(ln):
            flush()
            current = None
            continue
        if m := _LIST_ITEM.match(ln):
            flush()
            current = [m.group(1)]
            continue
        if current is not None and ln.strip() and ln.startswith((" ", "\t")):
            current.append(ln.strip())  # continuation of a list item
            continue
        if not ln.strip():
            continue
        flush()
        current = None
    flush()
    return items


def _from_sections(lines: list[str]) -> list[ItemDraft]:
    items: list[ItemDraft] = []
    title, body = "", list[str]()

    def flush() -> None:
        if body and (d := _draft(title, " ".join(body))):
            items.append(d)

    for ln in lines:
        if h := _HEADING.match(ln):
            flush()
            title, body = h.group(1), []
        elif ln.strip():
            body.append(ln.strip())
    flush()
    return items


def _from_paragraphs(text: str) -> list[ItemDraft]:
    items: list[ItemDraft] = []
    for para in re.split(r"\n\s*\n", text):
        if d := _entry(" ".join(ln.strip() for ln in para.splitlines())):
            items.append(d)
    return items


def whole_item(text: str) -> ItemDraft | None:
    """The whole text as one prompt, word for word; only a file name request is taken out."""
    filename, rest = _take_filename(text.strip())
    prompt = rest.strip()[:4000]
    if not prompt:
        return None
    return ItemDraft(prompt=prompt, filename=filename)


def rule_items(text: str, max_items: int) -> list[ItemDraft]:
    """Prompts read from the brief's own structure, no model involved."""
    lines = _strip_fences(text.replace("\r\n", "\n").splitlines())
    tried = (
        _from_list(lines),
        _from_sections(lines) if any(_HEADING.match(ln) for ln in lines) else [],
        _from_paragraphs("\n".join(lines)),
    )
    # Prefer the reading that finds the most images, a list over sections on ties.
    best = max(tried, key=len)
    if len(best) <= 1:
        singles = [d for ln in lines if (d := _entry(ln))]
        if len(singles) > len(best):
            best = singles
    if not best and (d := _entry(text)):
        best = [d]
    return best[:max_items]


def analysis_prompt(text: str, *, aspect: str, style: str, max_items: int,
                    kind: str = "image") -> str:
    allowed = ", ".join(ASPECTS)
    if aspect == "auto":
        aspect_rule = (
            f"SIZE: when the brief gives a size, ratio or orientation for a {kind} (\"1080x1350\", "
            "\"khổ dọc\", \"banner 3:1\"), keep it in that prompt exactly as given, and also set "
            f"\"aspect\" if it equals one of {allowed}. A size given once for the whole brief "
            "applies to every prompt. Otherwise leave \"aspect\" empty and do not invent a size.\n")
    else:
        aspect_rule = (f"Default aspect ratio: {aspect}. Set \"aspect\" on a {kind} only when the "
                       f"brief asks for a different one; allowed: {allowed}.\n")
    style_line = f"The user wants this common style: {style}\n" if style else ""
    if kind == "video":
        what, ideas, count_hint = "video", "video ideas or shots", "\"5 video\", \"10 clips\""
        how = ("Write each prompt in English, as one rich paragraph for a text-to-video model: "
               "subject and what it does, how it moves, camera movement (static, slow push-in, "
               "pan, orbit, handheld), setting, lighting, colours, mood. One continuous shot per "
               "video, no scene cuts. ")
        ext = "intro.mp4"
    else:
        what, ideas, count_hint = "image", "image ideas", "\"20 ảnh\", \"10 variations\""
        how = ("Write each prompt in English, as one rich paragraph for an image model: subject, "
               "action, setting, composition and camera, lighting, colours, mood. ")
        ext = "banner_home.png"
    return (
        f"You plan a batch of AI {what} generations from the user's brief below.\n"
        f"Read the brief and decide which {what}s it asks for:\n"
        f"- If it already lists prompts or {ideas}, make exactly one {what} per entry, "
        "in the same order, and keep every detail the entry gives.\n"
        f"- If it asks for a number of {what}s ({count_hint}), make that many, "
        "each one clearly different (subject, angle, setting, composition).\n"
        f"- If it describes a product, a campaign or a story, plan the set of {what}s it needs.\n"
        f"- Never more than {max_items} {what}s.\n"
        + how +
        "Keep brand names, quoted text and numbers exactly as the brief gives them. If the "
        f"brief asks for text inside a {what}, keep that text in its original language inside "
        "quotes.\n"
        f"Put the look shared by all {what}s in \"style\", not in every prompt.\n"
        f"FILE NAMES: if the brief says what to name a {what}'s file (\"đặt tên là "
        f"{ext}\", \"tên file: sp-01\", a heading like \"## {ext}\"), copy that "
        "name into \"filename\" exactly, character for character, extension included, and "
        "do not mention it in the prompt. If the brief gives a naming pattern (\"đặt tên "
        f"sanpham_01, sanpham_02, ...\"), apply it to every {what} in order. Otherwise leave "
        "\"filename\" empty.\n"
        f"{aspect_rule}{style_line}"
        "Answer with ONLY one JSON object in a ```json block, no other text:\n"
        '{"title": "short title of the batch, in the brief\'s language", '
        '"style": "shared visual style", '
        '"items": [{"title": "short label, in the brief\'s language", "prompt": "...", '
        f'"aspect": "{"" if aspect == "auto" else "1:1"}", "filename": ""}}]}}\n\n'
        "BRIEF:\n<<<\n" + text.strip() + "\n>>>"
    )


def apply_analysis(data: dict[str, Any], *, max_items: int) -> Analysis:
    raw = data.get("items")
    if not isinstance(raw, list) or not raw:
        message = "no items in the answer"
        raise ValueError(message)
    items: list[ItemDraft] = []
    for entry in cast(list[Any], raw):
        if isinstance(entry, str):
            entry = {"prompt": entry}
        if not isinstance(entry, dict):
            continue
        e = cast(dict[str, Any], entry)
        prompt = str(e.get("prompt") or "").strip()
        if len(prompt) < MIN_PROMPT or prompt in ("...", "…"):
            continue
        aspect = str(e.get("aspect") or "").strip()
        filename = clean_filename(str(e.get("filename") or ""))
        if not filename:  # the model left the request in the prompt
            filename, prompt = _take_filename(prompt)
        items.append(ItemDraft(title=str(e.get("title") or "").strip()[:200], prompt=prompt[:4000],
                               aspect=cast(Aspect, aspect) if aspect in ASPECTS else None,
                               filename=filename))
        if len(items) >= max_items:
            break
    if not items:
        message = "no usable prompt in the answer"
        raise ValueError(message)
    return Analysis(title=str(data.get("title") or "").strip()[:200],
                    style=str(data.get("style") or "").strip()[:400], items=items, method="ai")


def parse_analysis(text: str, *, max_items: int) -> Analysis:
    return apply_analysis(extract_json(text), max_items=max_items)
