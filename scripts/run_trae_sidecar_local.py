"""Start the pinned local Sidecar with project-owned state and OAuth only."""

import argparse
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "data" / "trae-sidecar"
SOURCE = ROOT / "trae2api-hub-1.9.0"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8791)
    args = parser.parse_args()
    if not (SOURCE / "trae_proxy.py").is_file():
        parser.error(f"Trae2API-Hub v1.9.0 source missing from {SOURCE}")

    sys.path.insert(0, str(SOURCE))
    import trae_accounts
    import trae_proxy
    import trae_settings

    accounts = ROOT / "accounts"
    panel_file = ROOT / "panel-password.txt"
    try:
        with panel_file.open("x", encoding="utf-8") as file:
            file.write(secrets.token_urlsafe(32) + "\n")
    except FileExistsError:
        pass
    panel_password = panel_file.read_text(encoding="utf-8").strip()
    if len(panel_password) < 24:
        parser.error("The project-local panel password must be at least 24 characters")
    if not trae_settings.verify_panel_password(accounts, panel_password):
        trae_settings.set_panel_password(accounts, panel_password)
    api_key, configured = trae_settings.api_key_override(accounts)
    if not configured or not api_key:
        trae_settings.set_api_key(accounts, secrets.token_urlsafe(32))
    trae_settings.set_auth_disabled(accounts, False)
    trae_settings.set_auto_degrade(accounts, {"enabled": False})
    # The Sidecar must only use accounts authorized in this workspace.
    trae_accounts.scan_desktop_credentials = lambda *args, **kwargs: []
    sys.argv = [
        str(SOURCE / "trae_proxy.py"), "--host", "127.0.0.1", "--port", str(args.port),
        "--accounts-dir", str(accounts), "--usage-dir", str(ROOT / "usage"), "--system-prompt", "",
    ]
    trae_proxy.main()


if __name__ == "__main__":
    main()
