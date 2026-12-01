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
    STORAGE_KEY,
)
from custom_components.voice_alarms.device import REVISION_EPOCH, DeviceRingSession
from custom_components.voice_alarms.models import Alarm
from homeassistant.components.assist_satellite import DOMAIN as SAT_DOMAIN
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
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
        domain=DOMAIN, title="Voice Alarms", data={}, options=options or {}, unique_id=DOMAIN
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
        options={CONF_RAMP_SECONDS: 45, CONF_RAMP_START: 20, CONF_ALARM_VOLUME: 70},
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


async def test_announced_when_the_option_is_off(
    hass: HomeAssistant, local_tz, freezer, kitchen_device, announced
) -> None:
    freezer.move_to(START)
    await _setup(hass, {CONF_DEVICE_ALARMS: False})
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

    # Past the occurrence: still true while the device may notice it late (10 minutes).
    await _advance(hass, freezer, START.replace(minute=35))
    assert device.entries()[alarm.id]["skip_next"] is True
    assert held.announced == []
    await _advance(hass, freezer, START.replace(minute=40, second=30))
    assert device.entries()[alarm.id]["skip_next"] is True
    # Then false, so that the next skip arms again on the device.
    await _advance(hass, freezer, START.replace(minute=42))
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
    await _advance(hass, freezer, START.replace(minute=32))
    count = len(device.syncs)
    await manager.async_skip_next(alarm.id)  # tomorrow's now
    await hass.async_block_till_done()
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
    assert held.device.calls[-1] == "dismiss"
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
                    "carried": {alarm.id: [rev, "{}"]},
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


async def test_failed_sync_is_not_repeated_at_every_check(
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
    for minute in (1, 2, 3):
        await _advance(hass, freezer, START.replace(minute=minute))
    assert len(attempts) == 1
    # A change of the list is tried again.
    await manager.async_update_alarm(alarm.id, time=time(7, 15))
    await hass.async_block_till_done()
    assert len(attempts) == 2
    assert attempts[1] > attempts[0]
