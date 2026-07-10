from __future__ import annotations

import sqlite3

from oura_ring_ble.crypto import encrypt_auth_nonce, normalize_auth_key
from oura_ring_ble.models import BasePacket, EventPacket
from oura_ring_ble.protocol import (
    NotificationDecoder,
    build_get_events_payload,
    build_sync_time_payload,
    decode_frame,
    encode_packet,
    parse_battery_info,
    parse_feature_status,
    parse_firmware_info,
    parse_get_events_footer,
)
from oura_ring_ble.storage import extract_auth_keys_from_ios_backup


def test_encode_packet_round_trip() -> None:
    raw = encode_packet(0x08, b"\x00\x00\x00")
    assert raw == bytes.fromhex("0803000000")
    decoded = decode_frame(raw)
    assert decoded == BasePacket(tag=0x08, payload=b"\x00\x00\x00")


def test_decode_event_frame_round_trip() -> None:
    raw = bytes.fromhex("6110b0e8a9001a18002500000000000000f7")
    decoded = decode_frame(raw)
    assert decoded == EventPacket(
        tag=0x61,
        timestamp=0x00A9E8B0,
        payload=bytes.fromhex("1a18002500000000000000f7"),
    )


def test_notification_decoder_handles_fragmented_input() -> None:
    decoder = NotificationDecoder()
    part_1 = bytes.fromhex("0c00")
    part_2 = bytes.fromhex("6110b0e8a9001a18002500000000000000f7")
    assert decoder.feed(part_1[:1]) == []
    assert decoder.feed(part_1[1:] + part_2[:4]) == [BasePacket(tag=0x0C, payload=b"")]
    assert decoder.feed(part_2[4:]) == [
        EventPacket(
            tag=0x61,
            timestamp=0x00A9E8B0,
            payload=bytes.fromhex("1a18002500000000000000f7"),
        )
    ]


def test_encrypt_auth_nonce_matches_expected_vector() -> None:
    key = normalize_auth_key("00112233445566778899aabbccddeeff")
    nonce = bytes.fromhex("0102030405060708090a0b0c0d0e0f")
    assert encrypt_auth_nonce(key, nonce).hex() == "a1a88aefd17c9c76e0a8d1272a37a2f1"


def test_parse_firmware_info() -> None:
    payload = bytes.fromhex("011201020002010003050004111122223333")
    info = parse_firmware_info(payload)
    assert str(info.api_version) == "1.18.1"
    assert str(info.firmware_version) == "2.0.2"
    assert str(info.bootloader_version) == "1.0.3"
    assert str(info.bluetooth_stack_version) == "5.0.4"
    assert info.mac_address == bytes.fromhex("111122223333")


def test_parse_battery_info() -> None:
    info = parse_battery_info(bytes.fromhex("640000ffffff"))
    assert info.battery_level == 100
    assert info.charging_progress == 0
    assert info.charging_recommended == 0
    assert info.unknown == bytes.fromhex("ffffff")


def test_build_sync_time_payload() -> None:
    payload = build_sync_time_payload(0x001061BC, 0x04)
    assert payload == bytes.fromhex("bc6110000000000004")


def test_build_get_events_payload() -> None:
    payload = build_get_events_payload(0x00A9E8B0, 0xFF, -1)
    assert payload == bytes.fromhex("b0e8a900ffffffffff")


def test_parse_get_events_footer() -> None:
    page = parse_get_events_footer(bytes.fromhex("0000000000000300"))
    assert page.events_received == 0
    assert page.sleep_analysis_progress == 0
    assert page.bytes_left == 0
    assert page.unknown == 3


def test_parse_feature_status() -> None:
    status = parse_feature_status(bytes.fromhex("0c00000000"))
    assert status.feature_id == 0x0C
    assert status.mode == 0x00
    assert status.status_value == 0x00
    assert status.state == 0x00
    assert status.subscription_mode == 0x00


def test_extract_auth_key_from_manifest_backup(tmp_path) -> None:
    backup_root = tmp_path / "backup"
    backup_root.mkdir()

    manifest = backup_root / "Manifest.db"
    connection = sqlite3.connect(manifest)
    try:
        connection.execute(
            "CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT)"
        )
        connection.execute(
            """
            INSERT INTO Files (fileID, domain, relativePath)
            VALUES (?, ?, ?)
            """,
            (
                "ab0123456789abcdef0123456789abcdef012345",
                "AppDomain-com.ouraring.oura",
                "USER_ID/assa.sqlite",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    shard = backup_root / "ab"
    shard.mkdir()
    db_path = shard / "ab0123456789abcdef0123456789abcdef012345"
    ring_db = sqlite3.connect(db_path)
    try:
        ring_db.execute("CREATE TABLE ringconfiguration (id TEXT, auth_key BLOB)")
        ring_db.execute(
            "INSERT INTO ringconfiguration (id, auth_key) VALUES (?, ?)",
            ("ring-1", bytes.fromhex("00112233445566778899aabbccddeeff")),
        )
        ring_db.commit()
    finally:
        ring_db.close()

    items = extract_auth_keys_from_ios_backup(backup_root)
    assert len(items) == 1
    assert items[0].ring_id == "ring-1"
    assert items[0].auth_key.hex() == "00112233445566778899aabbccddeeff"


def test_extract_auth_key_skips_null_rows(tmp_path) -> None:
    db_path = tmp_path / "assa.sqlite"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("CREATE TABLE ringconfiguration (id TEXT, auth_key BLOB)")
        connection.execute(
            "INSERT INTO ringconfiguration (id, auth_key) VALUES (?, ?)",
            ("ring-null", None),
        )
        connection.execute(
            "INSERT INTO ringconfiguration (id, auth_key) VALUES (?, ?)",
            ("ring-good", bytes.fromhex("00112233445566778899aabbccddeeff")),
        )
        connection.commit()
    finally:
        connection.close()

    items = extract_auth_keys_from_ios_backup(tmp_path)
    assert len(items) == 1
    assert items[0].ring_id == "ring-good"


def test_extract_auth_key_skips_invalid_manifest_and_continues(tmp_path) -> None:
    (tmp_path / "Manifest.db").write_text("not a sqlite database")

    backup_root = tmp_path / "device-backup"
    backup_root.mkdir()

    manifest = backup_root / "Manifest.db"
    connection = sqlite3.connect(manifest)
    try:
        connection.execute(
            "CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT)"
        )
        connection.execute(
            """
            INSERT INTO Files (fileID, domain, relativePath)
            VALUES (?, ?, ?)
            """,
            (
                "cd0123456789abcdef0123456789abcdef012345",
                "AppDomain-com.ouraring.oura",
                "USER_ID/assa.sqlite",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    shard = backup_root / "cd"
    shard.mkdir()
    db_path = shard / "cd0123456789abcdef0123456789abcdef012345"
    ring_db = sqlite3.connect(db_path)
    try:
        ring_db.execute("CREATE TABLE ringconfiguration (id TEXT, auth_key BLOB)")
        ring_db.execute(
            "INSERT INTO ringconfiguration (id, auth_key) VALUES (?, ?)",
            ("ring-2", bytes.fromhex("00112233445566778899aabbccddeeff")),
        )
        ring_db.commit()
    finally:
        ring_db.close()

    items = extract_auth_keys_from_ios_backup(tmp_path)
    assert len(items) == 1
    assert items[0].ring_id == "ring-2"
