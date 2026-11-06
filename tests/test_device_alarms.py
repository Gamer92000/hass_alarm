"""Tests for satellites that keep their alarms and ring them themselves (docs/device-alarms.md)."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.voice_alarms import get_manager
from custom_components.voice_alarms.const import (
    CONF_ALARM_VOLUME,
    CONF_DEVICE_ALARMS,
    CONF_RAMP_SECONDS,
    CONF_RAMP_START,
    DEVICE_STORAGE_KEY,
    DOMAIN,
    INTENT_DISMISS,
    STORAGE_KEY,
)
from custom_components.voice_alarms.device import REVISION_EPOCH, DeviceRingSession
from custom_components.voice_alarms.models import Alarm
from homeassistant.components.assist_satellite import DOMAIN as SAT_DOMAIN
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

TZ = ZoneInfo("Europe/Zurich")
START = datetime(2026, 9, 7, 10, 0, tzinfo=TZ)  # Monday 10:00 local
NODE = "voice_pe_kitchen"  # ESPHome names actions by the node name, '-' as '_'
SENSOR = "sensor.voice_pe_kitchen_voice_alarms"
RINGING = "binary_sensor.voice_alarms_voice_pe_kitchen_ringing"


def _revision(at: datetime) -> int:
    return int((at - REVISION_EPOCH).total_seconds())


class FakeDevice:
    """An ESPHome satellite with the voice_alarms component, as Home Assistant sees it."""

    def __init__(self, hass: HomeAssistant, *, apply: bool = True) -> None:
        self.hass = hass
        self.apply = apply  # applies every sync and reports it, as the component does
        self.syncs: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.rev = 0
        self.ringing: str | None = None
        self.next: str | None = None
        self.clock = True
        self.error: str | None = None

    async def _sync(self, call: ServiceCall) -> None:
        document = json.loads(call.data["alarms"])
        self.syncs.append({"revision": call.data["revision"], **document})
        self.calls.append("sync")
        if self.apply and call.data["revision"] >= self.rev:
            self.rev = call.data["revision"]
            self.report()

    async def _dismiss(self, call: ServiceCall) -> None:
        self.calls.append("dismiss")

    async def _snooze(self, call: ServiceCall) -> None:
        self.calls.append("snooze")

    def register(self) -> None:
        for name, handler in (
            ("voice_alarms_sync", self._sync),
            ("voice_alarms_dismiss", self._dismiss),
            ("voice_alarms_snooze", self._snooze),
        ):
            self.hass.services.async_register("esphome", f"{NODE}_{name}", handler)

    def report(self, **changes: Any) -> None:
        for key, value in changes.items():
            setattr(self, key, value)
        state = {
            "v": 1,
            "rev": self.rev,
            "count": len(self.syncs[-1]["alarms"]) if self.syncs else 0,
            "ringing": self.ringing,
            "next": self.next,
            "clock": self.clock,
            "error": self.error,
        }
        self.hass.states.async_set(SENSOR, json.dumps(state, separators=(",", ":")))

    @property
    def last(self) -> dict[str, Any]:
        return self.syncs[-1]

    def entries(self) -> dict[str, dict[str, Any]]:
        return {entry["id"]: entry for entry in self.last["alarms"]}


@pytest.fixture
async def local_tz(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Zurich")


def _esphome_entry(hass: HomeAssistant, satellites) -> MockConfigEntry:
    """The satellites' ESPHome entry, which keeps the node name actions are named by."""
    entry = hass.config_entries.async_entries("esphome")[0]
    hass.config_entries.async_update_entry(entry, data={"device_name": "voice-pe-kitchen"})
    return entry


@pytest.fixture
def kitchen_device(hass: HomeAssistant, satellites) -> FakeDevice:
    """The kitchen satellite with the protocol's sensor and actions (bedroom has neither)."""
    entry = _esphome_entry(hass, satellites)
    device_id = satellites["kitchen"]["device_id"]
    er.async_get(hass).async_get_or_create(
        "sensor",
        "esphome",
        "aabbccddeeff-text_sensor-voice_alarms",
        suggested_object_id="voice_pe_kitchen_voice_alarms",
        device_id=device_id,
        config_entry=entry,
    )
    device = FakeDevice(hass)
    device.register()
    device.report()
    return device


async def _setup(hass: HomeAssistant, options: dict[str, Any] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Voice Alarms",
        data={},
        options={CONF_DEVICE_ALARMS: True} if options is None else options,
        unique_id=DOMAIN,
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def announced(hass: HomeAssistant) -> list[ServiceCall]:
    calls: list[ServiceCall] = []

    async def handler(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register(SAT_DOMAIN, "announce", handler)
    return calls


@pytest.fixture
async def held(
    hass: HomeAssistant,
    local_tz,
    freezer: FrozenDateTimeFactory,
    satellites,
    kitchen_device,
    announced,
) -> AsyncGenerator[SimpleNamespace]:
    """The integration with the kitchen satellite holding its alarms."""
    freezer.move_to(START)
    entry = await _setup(hass)
    hass.services.async_register(SAT_DOMAIN, "announce", _recorder(announced))
    manager = get_manager(hass)
    yield SimpleNamespace(
        manager=manager,
        device=kitchen_device,
        entry=entry,
        announced=announced,
        device_id=satellites["kitchen"]["device_id"],
        kitchen=manager.target("assist_satellite.voice_pe_kitchen_assist_satellite").entity_id,
    )


def _device_event(hass: HomeAssistant, held, kind: str, alarm_id: str, reason: str = "") -> None:
    """The device's esphome.voice_alarms event (all values strings, as the native API sends)."""
    hass.bus.async_fire(
        "esphome.voice_alarms",
        {
            "device_id": held.device_id,
            "type": kind,
            "id": alarm_id,
            "rev": str(held.device.rev),
            "at": "",
            "reason": reason,
        },
    )


def _recorder(calls: list[ServiceCall]):
    async def handler(call: ServiceCall) -> None:
        calls.append(call)

    return handler


async def _advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, to: datetime) -> None:
    freezer.move_to(to)
    async_fire_time_changed(hass, to)
    await hass.async_block_till_done()


async def test_sync_at_startup_and_on_every_change(hass: HomeAssistant, held) -> None:
    manager, device = held.manager, held.device
    # Started with no alarms: an empty list, so that the device holds nothing stale.
    assert len(device.syncs) == 1
    assert device.last["alarms"] == []
    assert device.last["v"] == 1
    assert device.last["revision"] == _revision(START)

    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(7, 0), weekdays=[0, 1, 2, 3, 4])
    )
    await hass.async_block_till_done()
    assert list(device.entries()) == [alarm.id]
    first = device.last["revision"]
    # Within the same second: still strictly increasing.
    assert first == _revision(START) + 1

    await manager.async_update_alarm(alarm.id, time=time(6, 45))
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["time"] == "06:45"
    assert device.last["revision"] > first

    # Reminders are Home Assistant's: spoken, never in the list.
    await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(18, 0), message="Call mom")
    )
    await hass.async_block_till_done()
    assert list(device.entries()) == [alarm.id]
    count = len(device.syncs)

    # A change that does not change the list sends nothing.
    manager._notify_alarms()  # noqa: SLF001
    await hass.async_block_till_done()
    assert len(device.syncs) == count

    await manager.async_delete_alarm(alarm.id)
    await hass.async_block_till_done()
    assert device.last["alarms"] == []
    revisions = [sync["revision"] for sync in device.syncs]
    assert revisions == sorted(set(revisions))


async def test_list_content(hass: HomeAssistant, held) -> None:
    manager, device = held.manager, held.device
    hass.config_entries.async_update_entry(
        held.entry,
        options={
            CONF_DEVICE_ALARMS: True,
            CONF_RAMP_SECONDS: 45,
            CONF_RAMP_START: 20,
            CONF_ALARM_VOLUME: 70,
        },
    )
    once = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(6, 30), name="Früh" * 30, duration=5)
    )
    weekly = await manager.async_add_alarm(
        manager.build_alarm(
            target=held.kitchen, at=time(7, 0), weekdays=[5, 6], duration=7200, enabled=False
        )
    )
    await hass.async_block_till_done()
    entries = device.entries()
    assert entries[once.id] == {
        "id": once.id,
        "time": "06:30",
        "days": [],
        "date": "2026-09-08",
        "enabled": True,
        "skip_next": False,
        # At most 64 bytes of UTF-8, never cut inside a character.
        "label": ("Früh" * 30).encode()[:64].decode(errors="ignore"),
        "duration_s": 10,  # the device's least
        "ramp_s": 45,
        "ramp_start": 0.2,
        "volume": 0.7,
        "snooze_s": 540,
    }
    assert len(entries[once.id]["label"].encode()) <= 64
    assert entries[weekly.id]["days"] == [5, 6]
    assert "date" not in entries[weekly.id]
    assert entries[weekly.id]["enabled"] is False
    assert entries[weekly.id]["duration_s"] == 3600  # the device's most
    assert entries[weekly.id]["label"] == "Alarm 07:00"


async def test_revision_above_the_device_and_kept_over_restarts(
    hass: HomeAssistant, local_tz, freezer, kitchen_device, announced, hass_storage
) -> None:
    freezer.move_to(START)
    # Synced by an earlier install far ahead of the clock (or a clock that was wrong).
    kitchen_device.rev = _revision(START) + 5000
    kitchen_device.report()
    entry = await _setup(hass)
    assert kitchen_device.last["revision"] == _revision(START) + 5001
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[DEVICE_STORAGE_KEY]["data"]["devices"]
    assert [record["rev"] for record in stored.values()] == [_revision(START) + 5001]


async def test_stored_revision_survives_a_restart(
    hass: HomeAssistant, local_tz, freezer, satellites, kitchen_device, announced, hass_storage
) -> None:
    freezer.move_to(START)
    device_id = satellites["kitchen"]["device_id"]
    hass_storage[DEVICE_STORAGE_KEY] = {
        "version": 1,
        "key": DEVICE_STORAGE_KEY,
        "data": {"devices": {device_id: {"rev": _revision(START) + 100, "applied": 3}}},
    }
    await _setup(hass)
    assert kitchen_device.last["revision"] == _revision(START) + 101


async def test_lower_revision_sends_the_list_again(hass: HomeAssistant, held) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(7, 0)))
    await hass.async_block_till_done()
    sent = device.last["revision"]
    count = len(device.syncs)

    # A refusal keeps the revision: no loop of syncs.
    device.report(error="bad list")
    await hass.async_block_till_done()
    assert len(device.syncs) == count

    # Restarted and lost the list (flash not written).
    device.rev = 0
    device.report(error=None)
    await hass.async_block_till_done()
    assert len(device.syncs) == count + 1
    assert list(device.entries()) == [alarm.id]
    assert device.last["revision"] > sent


async def test_back_from_unavailable_gets_its_list(hass: HomeAssistant, held) -> None:
    device = held.device
    count = len(device.syncs)
    hass.states.async_set(SENSOR, "unavailable")
    await hass.async_block_till_done()
    assert len(device.syncs) == count
    device.report()
    await hass.async_block_till_done()
    assert len(device.syncs) == count + 1


async def test_held_alarm_is_not_announced_and_kept_until_its_ring_is_over(
    hass: HomeAssistant, held, freezer
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(10, 5), name="Tea")
    )
    await hass.async_block_till_done()
    assert manager.device.holds(alarm)

    await _advance(hass, freezer, START.replace(minute=5, second=1))
    assert held.announced == []
    assert manager.session_for_target(held.kitchen) is None
    # One-time, yet kept: removing it now would stop the device's ring.
    assert alarm.id in manager.alarms
    assert alarm.id in device.entries()

    device.report(ringing=alarm.id)
    await hass.async_block_till_done()
    session = manager.session_for_target(held.kitchen)
    assert isinstance(session, DeviceRingSession)
    assert session.label == "Tea"
    assert hass.states.get(RINGING).state == "on"
    assert hass.states.get(RINGING).attributes["origin"] == "device"

    # Ended on the device; no event (the device may not perform actions): the sensor says it.
    await _advance(hass, freezer, START.replace(minute=7))
    device.report(ringing=None)
    await hass.async_block_till_done()
    assert hass.states.get(RINGING).state == "off"
    assert alarm.id not in manager.alarms
    assert device.last["alarms"] == []
    assert manager.recently_finished(timedelta(minutes=1))[0].dismissed_by == "device"


async def test_once_alarm_kept_while_snoozed(hass: HomeAssistant, held, freezer) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(10, 5)))
    await hass.async_block_till_done()
    await _advance(hass, freezer, START.replace(minute=5, second=1))
    device.report(ringing=alarm.id)
    await hass.async_block_till_done()
    # Snoozed on the device: the next ring is its snooze.
    await _advance(hass, freezer, START.replace(minute=7))
    device.report(ringing=None, next="2026-09-07T10:16")
    await hass.async_block_till_done()
    assert alarm.id in manager.alarms
    await _advance(hass, freezer, START.replace(minute=16, second=20))
    assert alarm.id in manager.alarms  # the sensor has not caught up yet
    device.report(ringing=alarm.id, next=None)
    await _advance(hass, freezer, START.replace(minute=17))
    assert alarm.id in manager.alarms
    # Its time ran out on the device (reason timeout).
    _device_event(hass, held, "dismissed", alarm.id, "timeout")
    await hass.async_block_till_done()
    assert alarm.id not in manager.alarms
    device.report(ringing=None)
    await hass.async_block_till_done()
    assert manager.recently_finished(timedelta(minutes=1))[0].dismissed_by == "timeout"


async def test_missed_on_the_device(hass: HomeAssistant, held, freezer, caplog) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(10, 5), name="Bus")
    )
    await hass.async_block_till_done()
    # The satellite is off at alarm time: Home Assistant announces nothing either.
    hass.states.async_set(SENSOR, "unavailable")
    hass.states.async_set(held.kitchen, "unavailable")
    await _advance(hass, freezer, START.replace(minute=5, second=1))
    assert held.announced == []
    assert alarm.id in manager.alarms

    await _advance(hass, freezer, START.replace(minute=30))
    hass.states.async_set(held.kitchen, "idle")
    device.report(clock=True)
    await hass.async_block_till_done()
    _device_event(hass, held, "missed", alarm.id, "")
    await hass.async_block_till_done()
    assert "missed alarm 'Bus'" in caplog.text
    assert alarm.id not in manager.alarms


async def test_announced_when_the_device_did_not_take_the_list(
    hass: HomeAssistant, local_tz, freezer, kitchen_device, announced
) -> None:
    freezer.move_to(START)
    kitchen_device.apply = False  # e.g. refused, or an older firmware
    await _setup(hass)
    hass.services.async_register(SAT_DOMAIN, "announce", _recorder(announced))
    manager = get_manager(hass)
    kitchen = "assist_satellite.voice_pe_kitchen_assist_satellite"
    alarm = await manager.async_add_alarm(manager.build_alarm(target=kitchen, at=time(10, 5)))
    await hass.async_block_till_done()
    assert alarm.id in kitchen_device.entries()
    assert not manager.device.holds(alarm)
    await _advance(hass, freezer, START.replace(minute=5, second=1))
    assert [call.data["entity_id"] for call in announced] == [kitchen]
    await manager.async_dismiss()
    await hass.async_block_till_done()


@pytest.mark.parametrize("options", [{}, {CONF_DEVICE_ALARMS: False}])
async def test_announced_when_the_option_is_off(
    hass: HomeAssistant, local_tz, freezer, kitchen_device, announced, options
) -> None:
    """Off, which is the default."""
    freezer.move_to(START)
    await _setup(hass, options)
    hass.services.async_register(SAT_DOMAIN, "announce", _recorder(announced))
    manager = get_manager(hass)
    kitchen = "assist_satellite.voice_pe_kitchen_assist_satellite"
    await manager.async_add_alarm(manager.build_alarm(target=kitchen, at=time(10, 5)))
    await _advance(hass, freezer, START.replace(minute=5, second=1))
    assert kitchen_device.syncs == []
    assert [call.data["entity_id"] for call in announced] == [kitchen]
    await manager.async_dismiss()
    await hass.async_block_till_done()


async def test_option_off_empties_a_list_sent_before(
    hass: HomeAssistant, local_tz, freezer, satellites, kitchen_device, announced, hass_storage
) -> None:
    freezer.move_to(START)
    device_id = satellites["kitchen"]["device_id"]
    hass_storage[DEVICE_STORAGE_KEY] = {
        "version": 1,
        "key": DEVICE_STORAGE_KEY,
        "data": {
            "devices": {
                device_id: {"rev": 7, "applied": 7, "known": True, "carried": {"abc": [7, "{}"]}}
            }
        },
    }
    await _setup(hass, {CONF_DEVICE_ALARMS: False})
    await hass.async_block_till_done()
    assert len(kitchen_device.syncs) == 1
    assert kitchen_device.last["alarms"] == []
    # Once is enough.
    kitchen_device.report()
    await hass.async_block_till_done()
    assert len(kitchen_device.syncs) == 1


async def test_announced_on_a_satellite_without_the_sensor(
    hass: HomeAssistant, held, satellites, freezer
) -> None:
    manager = held.manager
    bedroom = satellites["bedroom"]["satellite"]
    await manager.async_add_alarm(manager.build_alarm(target=bedroom, at=time(10, 5)))
    await hass.async_block_till_done()
    assert all(entry == [] for entry in (s["alarms"] for s in held.device.syncs))
    await _advance(hass, freezer, START.replace(minute=5, second=1))
    assert [call.data["entity_id"] for call in held.announced] == [bedroom]
    await manager.async_dismiss()
    await hass.async_block_till_done()


async def test_skip_next_sent_and_cleared_after_the_occurrence(
    hass: HomeAssistant, held, freezer
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(10, 30), weekdays=[0, 1, 2, 3, 4])
    )
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["skip_next"] is False

    await manager.async_skip_next(alarm.id)
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["skip_next"] is True

    # Past the occurrence: still true for a minute, as the device's clock may be behind.
    await _advance(hass, freezer, START.replace(minute=30, second=40))
    assert device.entries()[alarm.id]["skip_next"] is True
    assert held.announced == []
    # Then false, so that the device cannot use it on tomorrow's.
    await _advance(hass, freezer, START.replace(minute=31, second=11))
    assert device.entries()[alarm.id]["skip_next"] is False
    assert held.announced == []


async def test_skip_again_right_after_a_skipped_occurrence(
    hass: HomeAssistant, held, freezer
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(10, 30), weekdays=[0, 1, 2, 3, 4])
    )
    await manager.async_skip_next(alarm.id)
    await hass.async_block_till_done()
    await _advance(hass, freezer, START.replace(minute=30, second=40))
    count = len(device.syncs)
    await manager.async_skip_next(alarm.id)  # tomorrow's now
    await _advance(hass, freezer, START.replace(minute=31, second=10))
    assert held.announced == []
    # The used skip is re-armed by a false first, then tomorrow's goes out.
    assert [s["alarms"][0]["skip_next"] for s in device.syncs[count:]] == [False, True]


async def test_undo_skip(hass: HomeAssistant, held) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(10, 30), weekdays=[0])
    )
    await manager.async_skip_next(alarm.id)
    await manager.async_skip_next(alarm.id, undo=True)
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["skip_next"] is False


async def _ringing_on_device(hass: HomeAssistant, held, freezer) -> str:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(10, 5), weekdays=[0], name="Work")
    )
    await hass.async_block_till_done()
    await _advance(hass, freezer, START.replace(minute=5, second=1))
    device.report(ringing=alarm.id)
    await hass.async_block_till_done()
    return alarm.id


async def test_dismiss_button_and_service_reach_the_device(
    hass: HomeAssistant, held, freezer
) -> None:
    await _ringing_on_device(hass, held, freezer)
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.voice_alarms_voice_pe_kitchen_dismiss_alarm"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert held.device.calls[-1] == "dismiss"
    held.device.report(ringing=None)
    await hass.async_block_till_done()
    assert hass.states.get(RINGING).state == "off"
    assert held.manager.recently_finished(timedelta(minutes=1))[0].dismissed_by == "user"


async def test_voice_stop_reaches_the_device(hass: HomeAssistant, held, freezer) -> None:
    await _ringing_on_device(hass, held, freezer)
    from homeassistant.helpers import intent  # noqa: PLC0415

    response = await intent.async_handle(hass, "test", "VoiceAlarmDismiss", {}, language="en")
    await hass.async_block_till_done()
    assert held.device.calls.count("dismiss") == 1
    assert "Work" in response.speech["plain"]["speech"]


async def test_snooze_with_the_alarms_own_length_is_the_devices(
    hass: HomeAssistant, held, freezer
) -> None:
    alarm_id = await _ringing_on_device(hass, held, freezer)
    count = len(held.manager.alarms)
    result = await hass.services.async_call(
        DOMAIN, "snooze", {"minutes": 9}, blocking=True, return_response=True
    )
    await hass.async_block_till_done()
    assert held.device.calls[-1] == "snooze"
    assert len(held.manager.alarms) == count  # nothing added: the device rings again
    # Told when it rings again (the device's snooze_s from now), as the alarm that snoozes.
    assert result["alarms"][0]["id"] == alarm_id
    assert result["alarms"][0]["next"] == START.replace(minute=14).isoformat()


async def test_snooze_for_other_minutes_adds_a_synced_alarm(
    hass: HomeAssistant, held, freezer
) -> None:
    await _ringing_on_device(hass, held, freezer)
    result = await hass.services.async_call(
        DOMAIN, "snooze", {"minutes": 5}, blocking=True, return_response=True
    )
    await hass.async_block_till_done()
    assert "dismiss" in held.device.calls
    snoozed = result["alarms"][0]["id"]
    assert held.device.entries()[snoozed]["time"] == "10:10"
    assert held.device.entries()[snoozed]["date"] == "2026-09-07"
    assert held.manager.device.holds(held.manager.alarms[snoozed])


@pytest.mark.parametrize("minutes", [9, 5])
async def test_snooze_after_the_devices_ring_ended_adds_an_alarm(
    hass: HomeAssistant, held, freezer, satellites, minutes: int
) -> None:
    """The wake word of the request stopped the ring: the device has nothing left to snooze."""
    await _ringing_on_device(hass, held, freezer)
    held.device.report(ringing=None)
    await hass.async_block_till_done()
    assert held.manager.recently_finished(timedelta(minutes=1))[0].dismissed_by == "device"

    response = await intent.async_handle(
        hass,
        "test",
        INTENT_DISMISS,
        {"snooze_minutes": {"value": minutes}},
        device_id=satellites["kitchen"]["device_id"],
        language="en",
    )
    await hass.async_block_till_done()
    assert response.response_type == intent.IntentResponseType.ACTION_DONE
    (snoozed,) = [a for a in held.manager.sorted_alarms() if a.name == "Work (snoozed)"]
    assert snoozed.time == time(10, 5 + minutes)
    assert not {"snooze", "dismiss"} & set(held.device.calls)


async def test_device_comes_later(
    hass: HomeAssistant, local_tz, freezer, satellites, announced
) -> None:
    """A satellite whose actions and sensor appear after the start (it connects late)."""
    freezer.move_to(START)
    await _setup(hass)
    manager = get_manager(hass)
    kitchen = satellites["kitchen"]["satellite"]
    alarm = await manager.async_add_alarm(manager.build_alarm(target=kitchen, at=time(7, 0)))
    entry = _esphome_entry(hass, satellites)
    er.async_get(hass).async_get_or_create(
        "sensor",
        "esphome",
        "aabbccddeeff/0/text_sensor/Voice Alarms",  # ESPHome's unique id version 3
        suggested_object_id="voice_pe_kitchen_voice_alarms",
        device_id=satellites["kitchen"]["device_id"],
        config_entry=entry,
    )
    device = FakeDevice(hass)
    device.report()
    await hass.async_block_till_done()
    assert device.syncs == []
    device.register()
    await hass.async_block_till_done()
    assert list(device.entries()) == [alarm.id]
    assert dt_util.utcnow() == START


async def test_held_after_a_restart_while_the_satellite_is_off(
    hass: HomeAssistant, local_tz, freezer, satellites, announced, hass_storage, caplog
) -> None:
    """ESPHome has no actions of a device that has not connected; it still holds its alarms."""
    freezer.move_to(START)
    kitchen = satellites["kitchen"]["satellite"]
    device_id = satellites["kitchen"]["device_id"]
    entry = _esphome_entry(hass, satellites)
    er.async_get(hass).async_get_or_create(
        "sensor",
        "esphome",
        "aabbccddeeff-text_sensor-voice_alarms",
        suggested_object_id="voice_pe_kitchen_voice_alarms",
        device_id=device_id,
        config_entry=entry,
    )
    hass.states.async_set(SENSOR, "unavailable")
    hass.states.async_set(kitchen, "unavailable")
    alarm = Alarm(target=kitchen, time=time(10, 5), date=START.date(), created=START)
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {"alarms": [alarm.to_dict()]},
    }
    rev = _revision(START) - 60
    hass_storage[DEVICE_STORAGE_KEY] = {
        "version": 1,
        "key": DEVICE_STORAGE_KEY,
        "data": {
            "devices": {
                device_id: {
                    "rev": rev,
                    "applied": rev,
                    "known": True,
                    "clock_seen": START.replace(hour=9, minute=30).isoformat(),
                    "carried": {
                        alarm.id: [
                            rev,
                            '["10:05",[],"2026-09-07",true]',
                            START.replace(hour=9).isoformat(),
                        ]
                    },
                }
            }
        },
    }
    await _setup(hass)
    hass.services.async_register(SAT_DOMAIN, "announce", _recorder(announced))
    manager = get_manager(hass)
    assert manager.device.holds(manager.alarms[alarm.id])
    await _advance(hass, freezer, START.replace(minute=5, second=1))
    hass.states.async_set(kitchen, "idle")  # back within the grace
    await hass.async_block_till_done()
    assert announced == []
    assert alarm.id in manager.alarms  # until the satellite says its ring is over

    # Nothing is tried while it is off, however long that lasts.
    for minute in (6, 7, 8):
        await _advance(hass, freezer, START.replace(minute=minute))
    assert "failed" not in caplog.text

    # It connects: ESPHome registers its actions, its sensor reports; it gets its list once.
    device = FakeDevice(hass)
    device.rev = rev
    device.register()
    device.report(ringing=alarm.id)
    await hass.async_block_till_done()
    assert len(device.syncs) == 1
    assert list(device.entries()) == [alarm.id]
    assert device.last["revision"] > rev
    assert hass.states.get(RINGING).state == "on"
    await _advance(hass, freezer, START.replace(minute=9))
    assert len(device.syncs) == 1

    # Off again in the middle of the ring: its ring can no longer be shown or stopped.
    hass.states.async_set(SENSOR, "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(RINGING).state == "off"


async def test_failed_sync_is_repeated_at_growing_intervals(
    hass: HomeAssistant, held, freezer
) -> None:
    manager = held.manager
    attempts: list[int] = []

    async def failing(call: ServiceCall) -> None:
        attempts.append(call.data["revision"])
        raise HomeAssistantError("device not connected")

    hass.services.async_register("esphome", f"{NODE}_voice_alarms_sync", failing)
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(7, 0)))
    await hass.async_block_till_done()
    assert len(attempts) == 1
    assert not manager.device.holds(alarm)
    # Checked every 30 seconds, tried after 30 s, 1 min, 2 min, 5 min, ...
    tried = []
    for half_minutes in range(1, 60):
        before = len(attempts)
        await _advance(hass, freezer, START + timedelta(seconds=30 * half_minutes + 1))
        if len(attempts) > before:
            tried.append(half_minutes / 2)
    assert tried == [0.5, 1.5, 3.5, 8.5, 23.5]
    attempts.clear()
    attempts.append(0)
    # A change of the list is tried again.
    await manager.async_update_alarm(alarm.id, time=time(7, 15))
    await hass.async_block_till_done()
    assert len(attempts) == 2
    assert attempts[1] > attempts[0]


def _fail(hass: HomeAssistant, name: str) -> list[ServiceCall]:
    """Make an action of the device fail; returns its calls."""
    calls: list[ServiceCall] = []

    async def failing(call: ServiceCall) -> None:
        calls.append(call)
        raise HomeAssistantError("timeout")

    hass.services.async_register("esphome", f"{NODE}_{name}", failing)
    return calls


async def _rings_here(hass: HomeAssistant, held, count: int = 1) -> None:
    """Home Assistant announced ``count`` times; stops the ring."""
    assert [call.data["entity_id"] for call in held.announced] == [held.kitchen] * count
    if count:
        await held.manager.async_dismiss()
        await hass.async_block_till_done()


async def test_changed_alarm_rings_here_when_its_sync_failed(
    hass: HomeAssistant, held, freezer
) -> None:
    manager = held.manager
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(12, 0)))
    await hass.async_block_till_done()
    assert manager.device.holds(alarm)
    _fail(hass, "voice_alarms_sync")
    await manager.async_update_alarm(alarm.id, time=time(11, 0))
    await hass.async_block_till_done()
    assert not manager.device.holds(alarm)
    await _advance(hass, freezer, START.replace(hour=11, second=1))
    await _rings_here(hass, held)


async def test_failed_sync_that_arrived_after_all_is_held(hass: HomeAssistant, held) -> None:
    manager, device = held.manager, held.device
    calls = _fail(hass, "voice_alarms_sync")
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(12, 0)))
    await hass.async_block_till_done()
    assert not manager.device.holds(alarm)
    device.report(rev=calls[-1].data["revision"])
    await hass.async_block_till_done()
    assert manager.device.holds(alarm)


async def test_new_name_that_did_not_arrive_keeps_the_alarm_held(
    hass: HomeAssistant, held, freezer
) -> None:
    manager = held.manager
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(11, 0)))
    await hass.async_block_till_done()
    _fail(hass, "voice_alarms_sync")
    await manager.async_update_alarm(alarm.id, name="Tea")
    await hass.async_block_till_done()
    # The satellite still rings it at the same time: not twice.
    assert manager.device.holds(alarm)
    await _advance(hass, freezer, START.replace(hour=11, second=1))
    await _rings_here(hass, held, 0)


@pytest.mark.parametrize("satellite_state", ["idle", "unavailable"])
async def test_alarm_changed_while_offline_rings_here_within_the_grace(
    hass: HomeAssistant, held, freezer, satellites, satellite_state
) -> None:
    manager, device = held.manager, held.device
    hass.states.async_set(satellites["kitchen"]["media_player"], "unavailable")
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(12, 0), weekdays=[0, 1])
    )
    await hass.async_block_till_done()
    hass.states.async_set(SENSOR, "unavailable")
    hass.states.async_set(held.kitchen, "unavailable")
    await hass.async_block_till_done()
    await manager.async_update_alarm(alarm.id, time=time(11, 0))
    await _advance(hass, freezer, START.replace(hour=11, second=1))
    assert held.announced == []

    # Back: whichever comes first, its list (which only rings later occurrences) or the
    # satellite itself.
    freezer.move_to(START.replace(hour=11, minute=2))
    hass.states.async_set(held.kitchen, satellite_state)
    device.report()
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["time"] == "11:00"
    hass.states.async_set(held.kitchen, "idle")
    await hass.async_block_till_done()
    await _rings_here(hass, held)
    # From tomorrow on it is the satellite's.
    assert manager.device.holds(alarm, START.replace(day=8, hour=11))


async def test_skip_undone_while_offline_rings_here(hass: HomeAssistant, held, freezer) -> None:
    manager = held.manager
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(11, 0), weekdays=[0, 1])
    )
    await manager.async_skip_next(alarm.id)
    await hass.async_block_till_done()
    _fail(hass, "voice_alarms_sync")
    hass.states.async_set(SENSOR, "unavailable")
    await hass.async_block_till_done()
    await manager.async_skip_next(alarm.id, undo=True)
    await hass.async_block_till_done()
    assert not manager.device.holds(alarm, START.replace(hour=11))
    assert manager.device.holds(alarm, START.replace(day=8, hour=11))
    await _advance(hass, freezer, START.replace(hour=11, second=1))
    await _rings_here(hass, held)


async def test_rings_here_while_the_devices_clock_is_not_set(
    hass: HomeAssistant, held, freezer
) -> None:
    manager, device = held.manager, held.device
    once = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(11, 0)))
    weekly = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(11, 0), weekdays=[0, 1])
    )
    await hass.async_block_till_done()
    device.report(clock=False)
    await _advance(hass, freezer, START.replace(hour=11, second=1))
    await _rings_here(hass, held)
    # Its clock is set within its 10 minutes: it must not ring them again.
    assert once.id not in device.entries()
    assert device.entries()[weekly.id]["skip_next"] is True
    await _advance(hass, freezer, START.replace(hour=11, minute=5))
    assert device.entries()[weekly.id]["skip_next"] is True
    # Then it has noticed today's: the skip must not be left for tomorrow's.
    device.report(clock=True)
    await hass.async_block_till_done()
    assert device.entries()[weekly.id]["skip_next"] is False
    # Its clock lost once more: it noticed today's all the same.
    device.report(clock=False)
    await hass.async_block_till_done()
    assert device.entries()[weekly.id]["skip_next"] is False
    device.report(clock=True)
    await hass.async_block_till_done()
    assert len(held.announced) == 1
    assert manager.device.holds(weekly, START.replace(day=8, hour=11))


async def test_rescheduled_after_ringing_here_is_not_skipped(
    hass: HomeAssistant, held, freezer
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(11, 0), weekdays=[0, 1])
    )
    await hass.async_block_till_done()
    device.report(clock=False)
    await _advance(hass, freezer, START.replace(hour=11, second=1))
    await _rings_here(hass, held)
    device.report(clock=True)
    await manager.async_update_alarm(alarm.id, time=time(11, 5))
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["skip_next"] is False
    assert manager.device.holds(alarm, START.replace(hour=11, minute=5))


async def test_failed_dismiss_can_be_repeated(hass: HomeAssistant, held, freezer) -> None:
    await _ringing_on_device(hass, held, freezer)
    calls = _fail(hass, "voice_alarms_dismiss")
    from homeassistant.helpers import intent  # noqa: PLC0415

    # Each way to stop it says that it still rings.
    with pytest.raises(HomeAssistantError, match="still ringing"):
        await hass.services.async_call(DOMAIN, "dismiss", {}, blocking=True, return_response=True)
    with pytest.raises(HomeAssistantError, match="still ringing"):
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.voice_alarms_voice_pe_kitchen_dismiss_alarm"},
            blocking=True,
        )
    response = await intent.async_handle(hass, "test", "VoiceAlarmDismiss", {}, language="en")
    assert "still ringing" in response.speech["plain"]["speech"]
    assert len(calls) == 3
    assert hass.states.get(RINGING).state == "on"
    held.device.register()
    await held.manager.async_dismiss()
    await hass.async_block_till_done()
    assert held.device.calls[-1] == "dismiss"
    held.device.report(ringing=None)
    await hass.async_block_till_done()
    assert held.manager.recently_finished(timedelta(minutes=1))[0].dismissed_by == "user"


@pytest.mark.parametrize(
    ("minutes", "action"), [(9, "voice_alarms_snooze"), (5, "voice_alarms_dismiss")]
)
async def test_failed_snooze_is_reported(
    hass: HomeAssistant, held, freezer, minutes, action
) -> None:
    await _ringing_on_device(hass, held, freezer)
    count = len(held.manager.alarms)
    calls = _fail(hass, action)
    for attempt in (1, 2):
        with pytest.raises(HomeAssistantError, match="still ringing"):
            await hass.services.async_call(
                DOMAIN, "snooze", {"minutes": minutes}, blocking=True, return_response=True
            )
        assert len(calls) == attempt
    assert len(held.manager.alarms) == count
    assert hass.states.get(RINGING).state == "on"


async def test_option_off_tries_again_after_a_failed_emptying(hass: HomeAssistant, held) -> None:
    manager, device = held.manager, held.device
    await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(12, 0)))
    await hass.async_block_till_done()
    calls = _fail(hass, "voice_alarms_sync")
    hass.config_entries.async_update_entry(held.entry, options={CONF_DEVICE_ALARMS: False})
    calls.clear()
    assert await hass.config_entries.async_reload(held.entry.entry_id)
    await hass.async_block_till_done()
    assert len(calls) == 1
    count = len(device.syncs)
    device.register()
    device.report()
    await hass.async_block_till_done()
    assert len(device.syncs) == count + 1
    assert device.last["alarms"] == []


def _arrive_but_fail(hass: HomeAssistant, held) -> None:
    """Syncs reach the device, but the call reports a failure (its answer timed out)."""

    async def late(call: ServiceCall) -> None:
        await held.device._sync(call)  # noqa: SLF001
        raise HomeAssistantError("timeout")

    hass.services.async_register("esphome", f"{NODE}_voice_alarms_sync", late)


@pytest.mark.parametrize("offline", [False, True])
async def test_skip_undone_after_its_sync_arrived_but_failed(
    hass: HomeAssistant, held, offline
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(11, 0), weekdays=[0, 1])
    )
    await hass.async_block_till_done()
    _arrive_but_fail(hass, held)
    await manager.async_skip_next(alarm.id)
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["skip_next"] is True
    device.register()
    if offline:
        hass.states.async_set(SENSOR, "unavailable")
        await hass.async_block_till_done()
    await manager.async_skip_next(alarm.id, undo=True)
    await hass.async_block_till_done()
    # Told, and held again; or not told, and then not held.
    assert device.entries()[alarm.id]["skip_next"] is offline
    assert manager.device.holds(alarm, START.replace(hour=11)) is not offline


@pytest.mark.parametrize("arrives", [False, True])
async def test_change_reverted_after_its_sync_failed_is_sent(
    hass: HomeAssistant, held, arrives
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(11, 0)))
    await hass.async_block_till_done()
    if arrives:
        _arrive_but_fail(hass, held)
    else:
        _fail(hass, "voice_alarms_sync")
    await manager.async_update_alarm(alarm.id, time=time(12, 0))
    await hass.async_block_till_done()
    device.register()
    count = len(device.syncs)
    await manager.async_update_alarm(alarm.id, time=time(11, 0))
    await hass.async_block_till_done()
    assert len(device.syncs) == count + 1
    assert device.entries()[alarm.id]["time"] == "11:00"
    assert manager.device.holds(alarm)


@pytest.mark.parametrize("offline", [False, True])
async def test_moved_away_and_back_after_a_failed_sync(
    hass: HomeAssistant, held, satellites, offline
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(11, 0)))
    await hass.async_block_till_done()
    _arrive_but_fail(hass, held)
    await manager.async_update_alarm(alarm.id, target=satellites["bedroom"]["satellite"])
    await hass.async_block_till_done()
    assert device.last["alarms"] == []
    device.register()
    if offline:
        hass.states.async_set(SENSOR, "unavailable")
        await hass.async_block_till_done()
    await manager.async_update_alarm(alarm.id, target=held.kitchen)
    await hass.async_block_till_done()
    assert (alarm.id in device.entries()) is not offline
    assert manager.device.holds(alarm) is not offline


async def test_deleted_after_a_failed_sync_leaves_the_device(hass: HomeAssistant, held) -> None:
    manager, device = held.manager, held.device
    _arrive_but_fail(hass, held)
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(11, 0)))
    await hass.async_block_till_done()
    assert alarm.id in device.entries()
    device.register()
    await manager.async_delete_alarm(alarm.id)
    await hass.async_block_till_done()
    assert device.last["alarms"] == []


async def test_unreachable_satellite_does_not_keep_others_ringing(
    hass: HomeAssistant, held, freezer, satellites
) -> None:
    await _ringing_on_device(hass, held, freezer)
    manager = held.manager
    bedroom = satellites["bedroom"]["satellite"]
    await manager.async_ring(manager.target(bedroom), label="Test", duration=20, origin="test")
    _fail(hass, "voice_alarms_dismiss")
    with pytest.raises(HomeAssistantError, match="still ringing"):
        await hass.services.async_call(DOMAIN, "dismiss", {}, blocking=True, return_response=True)
    await hass.async_block_till_done()
    assert manager.session_for_target(bedroom) is None
    assert manager.session_for_target(held.kitchen) is not None


async def test_failed_sync_is_made_up_for_while_connected(
    hass: HomeAssistant, held, freezer
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(11, 0), weekdays=[0, 1])
    )
    await hass.async_block_till_done()
    _fail(hass, "voice_alarms_sync")
    await manager.async_skip_next(alarm.id)
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["skip_next"] is False
    device.rev = device.last["revision"]
    hass.services.async_register("esphome", f"{NODE}_voice_alarms_sync", device._sync)  # noqa: SLF001
    count = len(device.syncs)
    await _advance(hass, freezer, START + timedelta(seconds=31))
    assert len(device.syncs) == count + 1
    assert device.entries()[alarm.id]["skip_next"] is True
    await _advance(hass, freezer, START + timedelta(minutes=5))
    assert len(device.syncs) == count + 1


async def test_failed_emptying_is_made_up_for_while_connected(
    hass: HomeAssistant, held, freezer
) -> None:
    manager, device = held.manager, held.device
    await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(12, 0)))
    await hass.async_block_till_done()
    calls = _fail(hass, "voice_alarms_sync")
    hass.config_entries.async_update_entry(held.entry, options={CONF_DEVICE_ALARMS: False})
    calls.clear()
    assert await hass.config_entries.async_reload(held.entry.entry_id)
    await hass.async_block_till_done()
    assert len(calls) == 1
    # Not by registering the action again, which is noticed by itself.
    fixed = hass.services._services["esphome"][f"{NODE}_voice_alarms_sync"]  # noqa: SLF001
    fixed.job = type(fixed.job)(device._sync)  # noqa: SLF001
    await _advance(hass, freezer, START + timedelta(seconds=31))
    assert device.last["alarms"] == []
    count = len(device.syncs)
    await _advance(hass, freezer, START + timedelta(minutes=5))
    assert len(device.syncs) == count


@pytest.mark.parametrize("rung_here", [True, False])
async def test_next_skip_waits_while_the_device_may_use_it_up(
    hass: HomeAssistant, held, freezer, rung_here
) -> None:
    """Today's occurrence is not to ring on the device either; it knows one skip only."""
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(11, 0), weekdays=[0, 1])
    )
    if not rung_here:
        await manager.async_skip_next(alarm.id)
    await hass.async_block_till_done()
    device.report(clock=False)
    await _advance(hass, freezer, START.replace(hour=11, second=1))
    await _rings_here(hass, held, int(rung_here))
    await _advance(hass, freezer, START.replace(hour=11, minute=2))
    assert device.entries()[alarm.id]["skip_next"] is True
    count = len(device.syncs)
    await manager.async_skip_next(alarm.id)  # tomorrow's
    await hass.async_block_till_done()
    assert all(s["alarms"][0]["skip_next"] for s in device.syncs[count:])
    # Today's is too old to ring now, but the device would still use the skip on it.
    await _advance(hass, freezer, START.replace(hour=11, minute=12))
    assert device.entries()[alarm.id]["skip_next"] is False
    device.report(clock=True)
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["skip_next"] is True
    assert alarm.skipped_occurrence == START.replace(day=8, hour=11)


async def test_alarm_moved_while_its_satellite_is_offline_stops_when_it_is_back(
    hass: HomeAssistant, held, freezer, satellites
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(11, 0)))
    await hass.async_block_till_done()
    hass.states.async_set(SENSOR, "unavailable")
    await hass.async_block_till_done()
    await manager.async_update_alarm(alarm.id, target=satellites["bedroom"]["satellite"])
    await _advance(hass, freezer, START.replace(hour=11, second=1))
    device.report(ringing=alarm.id)
    await hass.async_block_till_done()
    assert device.last["alarms"] == []  # which stops the ring (device-alarms.md 2.3)
    await manager.async_dismiss()
    await hass.async_block_till_done()


async def _power_cut(hass: HomeAssistant, held, freezer, satellites) -> None:
    """The satellite is off from 10:55 on, over an alarm at 11:00."""
    await _advance(hass, freezer, START.replace(minute=55))
    for entity_id in (SENSOR, held.kitchen, satellites["kitchen"]["media_player"]):
        hass.states.async_set(entity_id, "unavailable")
    await _advance(hass, freezer, START.replace(hour=11, second=1))


async def test_skip_made_during_a_power_cut_is_not_used_on_the_alarm_before(
    hass: HomeAssistant, held, freezer, satellites
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(11, 0), weekdays=[0, 1])
    )
    await _power_cut(hass, held, freezer, satellites)
    await manager.async_skip_next(alarm.id)
    assert alarm.skipped_occurrence == START.replace(day=8, hour=11)
    await _advance(hass, freezer, START.replace(hour=11, minute=3))
    count = len(device.syncs)
    device.report(clock=False)
    await hass.async_block_till_done()
    # It is still to ring today's once it knows the time.
    assert [s["alarms"][0]["skip_next"] for s in device.syncs[count:]] == [False]
    device.report(clock=True)
    await hass.async_block_till_done()
    assert device.entries()[alarm.id]["skip_next"] is True


async def test_skip_the_device_never_knew_of_is_not_sent_after_its_time(
    hass: HomeAssistant, held, freezer
) -> None:
    """The device rang it: sent now, the skip would be used on tomorrow's."""
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(
        manager.build_alarm(target=held.kitchen, at=time(11, 0), weekdays=[0, 1])
    )
    await hass.async_block_till_done()
    hass.states.async_set(SENSOR, "unavailable")
    await _advance(hass, freezer, START.replace(minute=58))
    await manager.async_skip_next(alarm.id)
    await _advance(hass, freezer, START.replace(hour=11, minute=6))
    count = len(device.syncs)
    device.report()
    await hass.async_block_till_done()
    assert [s["alarms"][0]["skip_next"] for s in device.syncs[count:]] == [False]


async def test_once_alarm_is_kept_while_the_device_is_about_to_ring_it_late(
    hass: HomeAssistant, held, freezer, satellites
) -> None:
    manager, device = held.manager, held.device
    alarm = await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(11, 0)))
    await _power_cut(hass, held, freezer, satellites)
    await _advance(hass, freezer, START.replace(hour=11, minute=3))
    device.report(clock=False)
    device.report(clock=True)  # known a moment before it rings
    await hass.async_block_till_done()
    assert alarm.id in device.entries()
    # It never rang after all.
    await _advance(hass, freezer, START.replace(hour=11, minute=4, second=1))
    assert alarm.id not in manager.alarms


async def test_alarm_the_device_got_without_a_clock_is_not_held_while_offline(
    hass: HomeAssistant, held, freezer, satellites
) -> None:
    """It counts such an alarm only from when its clock is set."""
    manager, device = held.manager, held.device
    device.report(clock=False)
    await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(11, 0)))
    await _power_cut(hass, held, freezer, satellites)
    assert held.announced == []
    await _advance(hass, freezer, START.replace(hour=11, minute=2))
    hass.states.async_set(held.kitchen, "idle")
    await hass.async_block_till_done()
    await _rings_here(hass, held)


async def test_option_off_sends_a_lost_emptying_again(hass: HomeAssistant, held) -> None:
    manager, device = held.manager, held.device
    await manager.async_add_alarm(manager.build_alarm(target=held.kitchen, at=time(12, 0)))
    await hass.async_block_till_done()
    device.apply = False  # the call succeeds, but the connection is lost
    hass.config_entries.async_update_entry(held.entry, options={CONF_DEVICE_ALARMS: False})
    assert await hass.config_entries.async_reload(held.entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(SENSOR, "unavailable")
    await hass.async_block_till_done()
    count = len(device.syncs)
    device.apply = True
    device.report()
    await hass.async_block_till_done()
    assert [s["alarms"] for s in device.syncs[count:]] == [[]]
