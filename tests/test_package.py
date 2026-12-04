from __future__ import annotations

import sb_notify


def test_version_is_exposed() -> None:
    assert sb_notify.__version__ == "0.4.0"
