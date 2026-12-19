"""Compatibility facade for bot context and M1 timed-reaction helpers.

The original context dataclasses/helpers and the M1 bounded reader-material
helpers live in :mod:`ifrontier.services.commonbot_materials`; the timed
reaction state / cancel-replace / handler orchestration lives in
:mod:`ifrontier.services.commonbot_scheduled`.  Existing imports from
``commonbot_context`` keep working unchanged.
"""
from __future__ import annotations

from ifrontier.services.commonbot_materials import *  # noqa: F401,F403
from ifrontier.services.commonbot_materials import (  # noqa: F401
    _visible_material_trace,
)
from ifrontier.services.commonbot_scheduled import *  # noqa: F401,F403
