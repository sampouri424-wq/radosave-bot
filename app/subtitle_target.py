"""Target language for a subtitle job: Persian (default) or English."""
from __future__ import annotations

import contextvars

current: contextvars.ContextVar = contextvars.ContextVar("subtitle_target", default="fa")

EN_FONTS = ("montserrat", "inter", "roboto", "poppins")
DEFAULT_EN_FONT = "montserrat"


def is_english() -> bool:
    return current.get() == "en"


def set_target(quality: str):
    return current.set("en" if str(quality) == "en" else "fa")
