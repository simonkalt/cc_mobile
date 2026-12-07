#!/usr/bin/env python3
"""
One-time migration: split mixed personalityProfiles descriptions into
personality (tone) + layoutFormats (formatting) using an LLM.

Usage:
    python scripts/migrate_split_layout_formats.py              # dry-run (default)
    python scripts/migrate_split_layout_formats.py --apply       # write changes
    python scripts/migrate_split_layout_formats.py --limit 5     # process at most N users
    python scripts/migrate_split_layout_formats.py --model gpt-4.1-mini
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app.core.env_loader import load_project_env

load_project_env(PROJECT_ROOT)

from app.db.mongodb import connect_to_mongodb, get_database
from app.utils.layout_format_migration import (
    default_llm_split_call,
    migrate_user_document,
    parse_split_llm_response,
    user_already_migrated,
)
from app.utils.user_helpers import normalize_layout_formats, normalize_personality_profiles

USERS_COLLECTION = "users"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Split personalityProfiles into personality + layoutFormats via LLM"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write changes (default is dry-run)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max users to process (0 = all)",
    )
    parser.add_argument(
        "--model",
        type=str,
        default="gpt-4.1-mini",
        help="LLM model for splitting descriptions",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.25,
        help="Seconds to sleep between LLM calls",
    )
    args = parser.parse_args()

    if not connect_to_mongodb():
        print("ERROR: Could not connect to MongoDB. Check MONGODB_URI.", file=sys.stderr)
        sys.exit(1)

    db = get_database()
    collection = db[USERS_COLLECTION]

    query = {
        "preferences.appSettings.personalityProfiles.0": {"$exists": True},
    }
    cursor = collection.find(
        query,
        {
            "_id": 1,
            "email": 1,
            "preferences.appSettings.personalityProfiles": 1,
            "preferences.appSettings.layoutFormats": 1,
        },
    )

    scanned = 0
    skipped = 0
    would_update = 0
    updated = 0
    errors = 0

    def split_fn(description: str) -> dict:
        raw = default_llm_split_call(description, model=args.model)
        if args.sleep > 0:
            time.sleep(args.sleep)
        return parse_split_llm_response(raw)

    for user_doc in cursor:
        scanned += 1
        if args.limit and (would_update + updated + errors) >= args.limit:
            break

        email = user_doc.get("email", "")
        user_id = str(user_doc.get("_id"))
        app_settings = (
            (user_doc.get("preferences") or {}).get("appSettings")
            if isinstance(user_doc.get("preferences"), dict)
            else {}
        )
        if user_already_migrated(app_settings if isinstance(app_settings, dict) else {}):
            skipped += 1
            print(f"SKIP (already has layoutFormats): {email or user_id}")
            continue

        try:
            update = migrate_user_document(user_doc, split_fn=split_fn)
        except Exception as exc:
            errors += 1
            print(f"ERROR splitting for {email or user_id}: {exc}", file=sys.stderr)
            continue

        if not update:
            skipped += 1
            print(f"SKIP (nothing to migrate): {email or user_id}")
            continue

        # Normalize before write
        if "preferences.appSettings.personalityProfiles" in update:
            update["preferences.appSettings.personalityProfiles"] = (
                normalize_personality_profiles(
                    update["preferences.appSettings.personalityProfiles"]
                )
            )
        if "preferences.appSettings.layoutFormats" in update:
            update["preferences.appSettings.layoutFormats"] = normalize_layout_formats(
                update["preferences.appSettings.layoutFormats"]
            )

        profiles = update.get("preferences.appSettings.personalityProfiles") or []
        formats = update.get("preferences.appSettings.layoutFormats") or []
        print(
            f"{'APPLY' if args.apply else 'DRY-RUN'} {email or user_id}: "
            f"{len(profiles)} profile(s), {len(formats)} layout format(s)"
        )
        for fmt in formats:
            print(f"  + layout: {fmt.get('name')} — {(fmt.get('description') or '')[:80]}")

        would_update += 1
        if args.apply:
            update["dateUpdated"] = datetime.now(UTC)
            collection.update_one({"_id": user_doc["_id"]}, {"$set": update})
            updated += 1

    print(
        f"\nDone. scanned={scanned} skipped={skipped} "
        f"candidates={would_update} updated={updated} errors={errors} "
        f"mode={'apply' if args.apply else 'dry-run'}"
    )


if __name__ == "__main__":
    main()
