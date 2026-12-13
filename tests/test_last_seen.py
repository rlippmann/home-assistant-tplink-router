"""Per-client Last seen sensor, set up through the real integration and registries."""
from datetime import timedelta
from ipaddress import IPv4Address
from unittest.mock import patch

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN, EntityCategory
from homeassistant.core import State
from homeassistant.helpers import device_registry as dr, entity_registry as er
import homeassistant.util.dt as dt_util
from macaddress import EUI48
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from tplinkrouterc6u import Connection, Device, Firmware, Status

from custom_components.tplink_router.const import (
    CONF_CLIENT_CLASS,
    CONF_OFFLINE_TIMEOUT,
    CONF_SCAN_BACKOFF,
    CONF_SCAN_RETRIES,
    CONF_SUPPORT_TRACKER,
    DOMAIN,
)

ENTRY_ID = "entry-1"
ROUTER_MAC = "AA-BB-CC-00-00-01"
PHONE = "AA-BB-CC-00-00-10"
LAPTOP = "AA-BB-CC-00-00-20"
SCAN = 300


def _uid(mac: str) -> str:
    return f"{ENTRY_ID}_{DOMAIN}_{dr.format_mac(mac)}_last_seen"


def _client(mac: str, hostname: str = "", active: bool = True, kind=Connection.HOST_5G) -> Device:
    device = Device(kind, EUI48(mac), IPv4Address("192.168.1.50"), hostname)
    device.active = active
    return device


class FakeRouter:
    """Stands in for a tplinkrouterc6u client: only what setup and polling call."""

    host = "http://192.168.1.1"

    def __init__(self, devices: list[Device]) -> None:
        self.devices = devices
        self.fail = False

    def authorize(self) -> None:
        if self.fail:
            raise ConnectionError("router unreachable")

    def logout(self) -> None:
        pass

    def get_firmware(self) -> Firmware:
        return Firmware("1.0", "Archer BE600", "1.3.8")

    def get_status(self) -> Status:
        status = Status()
        status._lan_macaddr = EUI48(ROUTER_MAC)
        status.devices = list(self.devices)
        return status


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    return


def _entry(**data) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id=ENTRY_ID,
        title="Archer BE600",
        data={
            "host": "http://192.168.1.1",
            "password": "test",
            "scan_interval": SCAN,
            "verify_ssl": False,
            CONF_CLIENT_CLASS: "FakeRouter",
            CONF_SCAN_RETRIES: 1,
            CONF_SCAN_BACKOFF: 0,
            CONF_OFFLINE_TIMEOUT: 0,
            **data,
        },
    )


def _serving(router: FakeRouter):
    """Make setup build this router instead of a real client."""
    return patch(
        "custom_components.tplink_router.TPLinkRouterCoordinator.get_client_by_class",
        return_value=lambda **_: router,
    )


async def _setup(hass, router: FakeRouter, entry: MockConfigEntry | None = None) -> MockConfigEntry:
    entry = entry or _entry()
    if entry.entry_id not in {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}:
        entry.add_to_hass(hass)
    with _serving(router):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def _poll(hass, freezer, seconds: int = SCAN) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _entity_id(hass, mac: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, _uid(mac))


def _value(hass, mac: str):
    return dt_util.parse_datetime(hass.states.get(_entity_id(hass, mac)).state)


async def test_sensor_is_enabled_diagnostic_and_on_the_clients_tracker_device(hass, freezer):
    freezer.move_to("2026-12-13 12:00:00+00:00")
    await _setup(hass, FakeRouter([_client(PHONE, "phone")]))

    ent_reg = er.async_get(hass)
    entity_id = _entity_id(hass, PHONE)
    assert entity_id == "sensor.phone_last_seen"
    entry = ent_reg.async_get(entity_id)
    assert entry.disabled_by is None
    assert entry.entity_category is EntityCategory.DIAGNOSTIC
    assert entry.translation_key == "client_last_seen"

    tracker = ent_reg.async_get(ent_reg.async_get_entity_id("device_tracker", DOMAIN, f"{ENTRY_ID}_{DOMAIN}_{PHONE}"))
    assert entry.device_id == tracker.device_id
    device = dr.async_get(hass).async_get(entry.device_id)
    assert (dr.CONNECTION_NETWORK_MAC, dr.format_mac(PHONE)) in device.connections
    assert device.name == "phone"

    state = hass.states.get(entity_id)
    assert state.attributes["device_class"] == SensorDeviceClass.TIMESTAMP
    assert state.attributes["friendly_name"] == "phone Last seen"
    assert _value(hass, PHONE) == dt_util.parse_datetime("2026-12-13 12:00:00+00:00")


async def test_time_advances_while_present_and_holds_after_the_client_leaves(hass, freezer):
    freezer.move_to("2026-12-13 12:00:00+00:00")
    router = FakeRouter([_client(PHONE, "phone"), _client(LAPTOP, "laptop")])
    await _setup(hass, router)

    await _poll(hass, freezer)
    assert _value(hass, PHONE) == dt_util.parse_datetime("2026-12-13 12:05:00+00:00")

    router.devices = [_client(PHONE, "phone")]
    await _poll(hass, freezer)
    await _poll(hass, freezer)
    assert _value(hass, PHONE) == dt_util.parse_datetime("2026-12-13 12:15:00+00:00")
    # The laptop was last listed on the 12:05 poll and keeps that time.
    assert _value(hass, LAPTOP) == dt_util.parse_datetime("2026-12-13 12:05:00+00:00")


async def test_inactive_client_does_not_count_as_seen(hass, freezer):
    freezer.move_to("2026-12-13 12:00:00+00:00")
    router = FakeRouter([_client(PHONE, "phone"), _client(LAPTOP, "laptop", active=False)])
    await _setup(hass, router)

    # Listed but marked inactive from the start: no sensor yet.
    assert _entity_id(hass, LAPTOP) is None

    await _poll(hass, freezer)
    router.devices = [_client(PHONE, "phone", active=False)]
    await _poll(hass, freezer)
    # Still listed, but inactive: the time stays at the last active poll.
    assert _value(hass, PHONE) == dt_util.parse_datetime("2026-12-13 12:05:00+00:00")


async def test_new_client_gets_a_sensor_on_the_poll_that_first_lists_it(hass, freezer, caplog):
    freezer.move_to("2026-12-13 12:00:00+00:00")
    router = FakeRouter([_client(PHONE, "phone")])
    await _setup(hass, router)
    assert _entity_id(hass, LAPTOP) is None

    router.devices = [_client(PHONE, "phone"), _client(LAPTOP, "laptop", kind=Connection.WIRED)]
    await _poll(hass, freezer)
    assert _value(hass, LAPTOP) == dt_util.parse_datetime("2026-12-13 12:05:00+00:00")
    # One sensor per client, however many polls list it.
    await _poll(hass, freezer)
    sensors = [
        e for e in er.async_entries_for_config_entry(er.async_get(hass), ENTRY_ID)
        if e.unique_id.endswith("_last_seen")
    ]
    assert sorted(e.unique_id for e in sensors) == sorted([_uid(PHONE), _uid(LAPTOP)])
    # A second entity with the same unique id would be rejected with this error.
    assert "already exists" not in caplog.text


async def test_router_unreachable_keeps_the_sensor_available_with_its_time(hass, freezer):
    freezer.move_to("2026-12-13 12:00:00+00:00")
    router = FakeRouter([_client(PHONE, "phone")])
    await _setup(hass, router)

    router.fail = True
    await _poll(hass, freezer)
    state = hass.states.get(_entity_id(hass, PHONE))
    assert state.state == "2026-12-13T12:00:00+00:00"


async def test_reload_restores_the_time_of_a_client_that_is_gone(hass, freezer):
    freezer.move_to("2026-12-13 12:00:00+00:00")
    router = FakeRouter([_client(PHONE, "phone"), _client(LAPTOP, "laptop")])
    entry = await _setup(hass, router)

    router.devices = [_client(PHONE, "phone")]
    await _poll(hass, freezer)
    freezer.tick(timedelta(days=3))
    with _serving(router):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert _value(hass, LAPTOP) == dt_util.parse_datetime("2026-12-13 12:00:00+00:00")
    # Present at reload: now, not the restored time.
    assert _value(hass, PHONE) == dt_util.parse_datetime("2026-12-16 12:05:00+00:00")


async def test_startup_restores_from_the_restore_cache(hass, freezer):
    freezer.move_to("2026-12-20 08:00:00+00:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    for mac, name in ((PHONE, "phone"), (LAPTOP, "laptop")):
        ent_reg.async_get_or_create(
            "sensor", DOMAIN, _uid(mac), config_entry=entry, suggested_object_id=f"{name}_last_seen"
        )
    mock_restore_cache_with_extra_data(hass, [
        (
            State("sensor.laptop_last_seen", "2026-12-13T12:00:00+00:00"),
            {
                "native_value": {"__type": "<class 'datetime.datetime'>", "isoformat": "2026-12-13T12:00:00+00:00"},
                "native_unit_of_measurement": None,
            },
        ),
        (
            State("sensor.phone_last_seen", "2026-12-01T00:00:00+00:00"),
            {
                "native_value": {"__type": "<class 'datetime.datetime'>", "isoformat": "2026-12-01T00:00:00+00:00"},
                "native_unit_of_measurement": None,
            },
        ),
    ])

    await _setup(hass, FakeRouter([_client(PHONE, "phone")]), entry)

    assert hass.states.get("sensor.laptop_last_seen").state == "2026-12-13T12:00:00+00:00"
    assert hass.states.get("sensor.phone_last_seen").state == "2026-12-20T08:00:00+00:00"


async def test_restored_sensor_without_saved_data_is_unknown(hass, freezer):
    freezer.move_to("2026-12-20 08:00:00+00:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "sensor", DOMAIN, _uid(LAPTOP), config_entry=entry, suggested_object_id="laptop_last_seen"
    )
    # A saved value that is not a time is ignored, not shown.
    mock_restore_cache_with_extra_data(hass, [
        (State("sensor.laptop_last_seen", "garbage"), {"native_value": "garbage", "native_unit_of_measurement": None}),
    ])

    await _setup(hass, FakeRouter([]), entry)

    assert hass.states.get("sensor.laptop_last_seen").state == STATE_UNKNOWN


async def test_only_last_seen_entries_are_restored(hass, freezer):
    freezer.move_to("2026-12-20 08:00:00+00:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    prefix = f"{ENTRY_ID}_{DOMAIN}_"
    # Another per-client sensor, a bare suffix, a foreign unique id, another platform and
    # another entry's sensor are not clients' Last seen sensors.
    ent_reg.async_get_or_create("sensor", DOMAIN, f"{prefix}{dr.format_mac(LAPTOP)}_signal", config_entry=entry)
    ent_reg.async_get_or_create("sensor", DOMAIN, f"{prefix}_last_seen", config_entry=entry)
    ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"unrelated_{DOMAIN}_{dr.format_mac(LAPTOP)}_last_seen", config_entry=entry
    )
    ent_reg.async_get_or_create("switch", DOMAIN, _uid(LAPTOP), config_entry=entry)
    other = MockConfigEntry(domain=DOMAIN, entry_id="entry-2")
    other.add_to_hass(hass)
    ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"entry-2_{DOMAIN}_{dr.format_mac(PHONE)}_last_seen", config_entry=other
    )

    with patch("custom_components.tplink_router.sensor.TPLinkClientLastSeenSensor") as sensor_cls:
        await _setup(hass, FakeRouter([]), entry)
    sensor_cls.assert_not_called()


async def test_no_sensor_when_device_tracking_is_off(hass, freezer):
    freezer.move_to("2026-12-13 12:00:00+00:00")
    entry = _entry(**{CONF_SUPPORT_TRACKER: False})
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("sensor", DOMAIN, _uid(LAPTOP), config_entry=entry)

    await _setup(hass, FakeRouter([_client(PHONE, "phone")]), entry)
    await _poll(hass, freezer)

    assert _entity_id(hass, PHONE) is None
    assert hass.states.get(_entity_id(hass, LAPTOP)) is None


async def test_restored_sensor_keeps_the_existing_device_name(hass, freezer):
    freezer.move_to("2026-12-20 08:00:00+00:00")
    entry = _entry()
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, dr.format_mac(LAPTOP))},
        name="laptop",
    )
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, _uid(LAPTOP), config_entry=entry, device_id=device.id
    )

    # The router does not list the laptop, so the sensor has no hostname to offer.
    await _setup(hass, FakeRouter([]), entry)

    assert dr.async_get(hass).async_get(device.id).name == "laptop"


async def test_new_client_without_hostname_is_named_by_mac_not_the_router(hass, freezer):
    freezer.move_to("2026-12-13 12:00:00+00:00")
    await _setup(hass, FakeRouter([_client(PHONE)]))

    entry = er.async_get(hass).async_get(_entity_id(hass, PHONE))
    assert dr.async_get(hass).async_get(entry.device_id).name == dr.format_mac(PHONE)
