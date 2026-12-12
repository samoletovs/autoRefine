"""Key Vault control-plane API versions before 2026-02-01 stop working on 2027-02-27."""

from __future__ import annotations

import re
from pathlib import Path

INFRASTRUCTURE = Path(__file__).resolve().parent.parent / "infrastructure"
KEY_VAULT_PIN = re.compile(r"'Microsoft\.KeyVault/[\w/]+@([^']+)'")


def test_key_vault_control_plane_api_survives_the_2027_retirement() -> None:
    pins = [
        (bicep.name, version)
        for bicep in sorted(INFRASTRUCTURE.rglob("*.bicep"))
        for version in KEY_VAULT_PIN.findall(bicep.read_text(encoding="utf-8"))
    ]
    assert pins, "main.bicep must still reference the GitHub Key Vault."
    retiring = [(name, v) for name, v in pins if v < "2026-02-01" or "preview" in v.lower()]
    assert not retiring, f"Retiring or preview Key Vault API versions: {retiring}"
