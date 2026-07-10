from .client import OuraRing4Client
from .crypto import encrypt_auth_nonce, normalize_auth_key
from .enums import (
    AuthenticationResult,
    EventTag,
    ExtendedCommand,
    FeatureEnableResult,
    FeatureId,
    FeatureMode,
    FeatureState,
    FeatureStatusValue,
    FeatureSubscriptionMode,
    NotificationFlag,
    PacketTag,
    ProductInfoRequest,
    RingManufacturingMode,
    RingMode,
    StateChangeCode,
    UserInfoType,
)
from .models import (
    BatteryInfo,
    EventPacket,
    EventSyncPage,
    EventSyncResult,
    FeatureStatus,
    FirmwareInfo,
    HeartRateReading,
    MotionReading,
    ProductInfo,
    RingInfo,
    SemVer,
    SensorData,
    SpO2Reading,
    StateChange,
    StoredAuthKey,
    TemperatureReading,
    TimeAnchor,
    WearState,
)
from .protocol import NOTIFY_HANDLE, NOTIFY_UUID, WRITE_HANDLE, WRITE_UUID
from .ring import OuraRing
from .storage import extract_auth_keys_from_ios_backup, extract_auth_keys_from_sqlite
from .storage import extract_auth_keys_from_manifest_backup

__all__ = [
    # High-level API
    "OuraRing",
    # Low-level client
    "OuraRing4Client",
    # Enums
    "AuthenticationResult",
    "EventTag",
    "ExtendedCommand",
    "FeatureEnableResult",
    "FeatureId",
    "FeatureMode",
    "FeatureState",
    "FeatureStatus",
    "FeatureStatusValue",
    "FeatureSubscriptionMode",
    "NotificationFlag",
    "PacketTag",
    "ProductInfoRequest",
    "RingManufacturingMode",
    "RingMode",
    "StateChangeCode",
    "UserInfoType",
    # Data models
    "BatteryInfo",
    "EventPacket",
    "EventSyncPage",
    "EventSyncResult",
    "FirmwareInfo",
    "HeartRateReading",
    "MotionReading",
    "ProductInfo",
    "RingInfo",
    "SemVer",
    "SensorData",
    "SpO2Reading",
    "StateChange",
    "StoredAuthKey",
    "TemperatureReading",
    "TimeAnchor",
    "WearState",
    # Protocol constants
    "NOTIFY_HANDLE",
    "NOTIFY_UUID",
    "WRITE_HANDLE",
    "WRITE_UUID",
    # Crypto
    "normalize_auth_key",
    "encrypt_auth_nonce",
    # iOS backup extraction
    "extract_auth_keys_from_ios_backup",
    "extract_auth_keys_from_manifest_backup",
    "extract_auth_keys_from_sqlite",
]
