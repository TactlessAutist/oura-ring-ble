from __future__ import annotations

import argparse
import os
from collections import defaultdict
from pathlib import Path
from typing import Iterable

from oura_ring_ble import extract_auth_keys_from_ios_backup, extract_auth_keys_from_sqlite
from oura_ring_ble.models import StoredAuthKey


DEFAULT_BACKUP_ROOT = Path.home() / "Library" / "Application Support" / "MobileSync" / "Backup"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract Oura Ring auth keys from an iPhone backup or assa.sqlite file."
    )
    parser.add_argument(
        "path",
        nargs="?",
        help="Backup root directory, specific device-backup directory, or assa.sqlite file. "
        f"Defaults to {DEFAULT_BACKUP_ROOT}",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Print every matching row instead of collapsing duplicate auth keys.",
    )
    return parser.parse_args()


def resolve_target(path_arg: str | None) -> Path:
    if path_arg:
        return Path(path_arg).expanduser()
    return DEFAULT_BACKUP_ROOT


def extract(path: Path) -> list[StoredAuthKey]:
    if path.is_file():
        return extract_auth_keys_from_sqlite(path)
    return extract_auth_keys_from_ios_backup(path)


def print_results(path: Path, keys: Iterable[StoredAuthKey], *, show_all: bool = False) -> int:
    items = list(keys)
    if not items:
        print(f"No Oura auth keys found under: {path}")
        return 1

    if show_all:
        for item in items:
            print(f"source={item.source}")
            print(f"ring_id={item.ring_id}")
            print(f"auth_key={item.auth_key.hex()}")
            print("")
        return 0

    grouped: dict[bytes, dict[str, set[str]]] = defaultdict(lambda: {"sources": set(), "ring_ids": set()})
    for item in items:
        grouped[item.auth_key]["sources"].add(str(item.source))
        grouped[item.auth_key]["ring_ids"].add(item.ring_id)

    print(f"Found {len(items)} rows and {len(grouped)} unique auth keys under: {path}")
    print("")
    for auth_key, metadata in grouped.items():
        print(f"auth_key={auth_key.hex()}")
        print(f"ring_ids={','.join(sorted(metadata['ring_ids']))}")
        print(f"sources={len(metadata['sources'])}")
        print("")
    return 0


def main() -> int:
    args = parse_args()
    path = resolve_target(args.path)
    if not path.exists():
        print(f"Path does not exist: {path}")
        return 1
    if not os.access(path, os.R_OK | os.X_OK):
        print(f"Permission denied: {path}")
        print("Grant Full Disk Access to your terminal app or copy the backup folder to a readable location.")
        return 1
    return print_results(path, extract(path), show_all=args.all)


if __name__ == "__main__":
    raise SystemExit(main())
