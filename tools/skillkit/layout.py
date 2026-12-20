"""Checkout layout names that the maintenance tools share.

A leaf that imports only the standard library, so a tool can locate the
skill's bootstrap before its library path is set up. `tools/render_manifest.py`
still keeps its own `SKILL_RELATIVE`; moving it here is a follow-up.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

# The installed skill's directory, relative to the root of a checkout.
SKILL_DIRECTORY: Final = "ci-skills"
# The skill's one library locator, relative to the skill directory.
BOOTSTRAP: Final = Path("bin") / "_bootstrap.py"


def bootstrap_path(tools: Path) -> Path:
    """Locate the skill's bootstrap from a checkout's `tools/` directory.

    :param tools: The checkout's `tools/` directory.
    :returns: Path of `ci-skills/bin/_bootstrap.py` in the same checkout.
    """
    return tools.parent / SKILL_DIRECTORY / BOOTSTRAP
