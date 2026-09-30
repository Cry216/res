"""One-off diagnostic: dump the top extensions.settings entries by serialized size.

Writes a JSON report with the total serialized size of the
``extensions.settings`` subtree and the top-N extension entries
(id, serialized bytes, from_webstore, first_install_time).

Usage (repo checkout):
  python scripts/maintenance/dump_preferences_bloat_report.py \
      --user-data-dir <path> --profile-directory Default \
      --output data/diagnostics/preferences_bloat_report_2026-09-29.json --top 20

Flat one-off staging (e.g. /tmp on the VPS) is supported: place this script
next to preferences_bloat_guard.py and run it there.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:  # repo checkout layout
    from app.browser.preferences_bloat_guard import (
        DEFAULT_REPORT_TOP_EXTENSIONS,
        measure_extensions_settings_bloat,
    )
except ImportError:  # flat one-off staging layout
    from preferences_bloat_guard import (  # type: ignore[no-redef]
        DEFAULT_REPORT_TOP_EXTENSIONS,
        measure_extensions_settings_bloat,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument(
        "--preferences",
        type=Path,
        help="direct path to a Preferences file",
    )
    targets.add_argument(
        "--user-data-dir",
        type=Path,
        help="Chrome user data dir (combined with --profile-directory)",
    )
    parser.add_argument("--profile-directory", default="Default")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--top", type=int, default=DEFAULT_REPORT_TOP_EXTENSIONS)
    args = parser.parse_args()

    preferences_path = (
        args.preferences
        if args.preferences is not None
        else args.user_data_dir / args.profile_directory / "Preferences"
    )
    bloat = measure_extensions_settings_bloat(preferences_path, top=args.top)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "preferences_path": str(preferences_path),
        "preferences_bytes": bloat.preferences_bytes,
        "scan_status": bloat.status,
        "settings_total_bytes": bloat.settings_total_bytes,
        "extensions_count": bloat.extensions_count,
        "top_extensions": [
            {
                "extension_id": entry.extension_id,
                "serialized_bytes": entry.serialized_bytes,
                "from_webstore": entry.from_webstore,
                "first_install_time": entry.first_install_time,
            }
            for entry in bloat.top_extensions
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "output": str(args.output),
                "scan_status": bloat.status,
                "preferences_bytes": bloat.preferences_bytes,
                "settings_total_bytes": bloat.settings_total_bytes,
                "extensions_count": bloat.extensions_count,
                "top_extension": (
                    bloat.top_extensions[0].extension_id
                    if bloat.top_extensions
                    else None
                ),
            },
            ensure_ascii=False,
        )
    )
    return 0 if bloat.status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
