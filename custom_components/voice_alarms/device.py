"""Alarms kept on the satellite: the Home Assistant side of docs/device-alarms.md.

A satellite that implements the device alarm protocol (the ESPHome component
esphome-voice-alarms, hassmic on Amazon Echos) gets its alarms as one list, stores them
and rings them on its own clock, so they ring when Home Assistant or the network is down.
This module finds such satellites, sends them their lists, tells the manager which alarms
a satellite holds (Home Assistant then does not announce them), and turns what the
satellite reports into ringing state, dismiss and snooze.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import (
    EVENT_SERVICE_REGISTERED,
    EVENT_SERVICE_REMOVED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DEVICE_ALARMS,
    DEFAULT_DEVICE_ALARMS,
    DEFAULT_SNOOZE_MINUTES,
    DEVICE_STORAGE_KEY,
    DEVICE_STORAGE_VERSION,
    KIND_ALARM,
)
from .i18n import LocalizedError, default_language, tr
from .models import Alarm
from .targets import Target, get_target_for_device

if TYPE_CHECKING:
    from .manager import AlarmManager

_LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
ESPHOME_DOMAIN = "esphome"
# Where the device fires it (needs "Allow the device to perform Home Assistant actions").
DEVICE_EVENT = "esphome.voice_alarms"
SERVICE_SYNC = "voice_alarms_sync"
SERVICE_DISMISS = "voice_alarms_dismiss"
SERVICE_SNOOZE = "voice_alarms_snooze"
# The text sensor "Voice Alarms" as ESPHome's unique ids name it: version 1
# ("<mac>-text_sensor-voice_alarms", by object id) and versions 2 and 3 (by name,
# "<mac>-text_sensor-Voice Alarms", "<mac>/<device id>/text_sensor/Voice Alarms").
_SENSOR_UNIQUE_ID = re.compile(r"[-/]text_sensor[-/](?:voice_alarms|Voice Alarms)$")

# Limits of the list (device-alarms.md 2.2). What does not fit stays Home Assistant's
# to ring.
MAX_ALARMS = 32
MAX_LIST_BYTES = 8192
MAX_LABEL_BYTES = 64
MIN_DURATION = 10
MAX_DURATION = 3600
MAX_RAMP = 300
DEVICE_SNOOZE_SECONDS = DEFAULT_SNOOZE_MINUTES * 60
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
# Revisions are seconds since this moment: a signed 32-bit integer on the device, and
# a time, so that they keep increasing over a reinstall of the integration.
REVISION_EPOCH = datetime(2026, 1, 1, tzinfo=dt_util.UTC)
# The device rings an occurrence it notices up to 10 minutes late (its clock set late after
# a power cut). One that is not to ring there is skipped for that long, and a minute.
SKIP_SETTLE = timedelta(minutes=11)
# How far the device's clock may be off Home Assistant's.
CLOCK_SKEW = timedelta(minutes=1)
# How long Home Assistant may take to notice that a device is gone.
GONE_UNNOTICED = timedelta(minutes=2)
# A once alarm the device holds stays in the list until its ring is over; the device
# needs a moment after its time to report it ringing.
RING_START_SLACK = timedelta(seconds=60)
# A once alarm whose end never got reported (the satellite never came back) goes after this.
AWAIT_END_MAX = timedelta(days=1)
CHECK_INTERVAL = timedelta(seconds=30)
# After a sync that failed on a connected device: the pauses before the next tries of the
# same list (the last one repeats).
RETRY_DELAYS = tuple(timedelta(seconds=s) for s in (30, 60, 120, 300, 900, 3600))
MAX_GONE = 32


@dataclass(slots=True)
class DeviceReport:
    """The satellite's text sensor (device-alarms.md 1)."""

    rev: int
    count: int
    ringing: str | None
    next: datetime | None
    clock: bool
    error: str | None

    @classmethod
    def parse(cls, value: str | None) -> DeviceReport | None:
        """Parse the sensor's state; None unless it is a version 1 report."""
        if not value or value in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            data = json.loads(value)
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("v") != PROTOCOL_VERSION:
            return None
        rev = data.get("rev")
        if not isinstance(rev, int) or isinstance(rev, bool):
            return None
        ringing = data.get("ringing")
        nxt = None
        if isinstance(data.get("next"), str):
            parsed = dt_util.parse_datetime(data["next"])
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
                nxt = dt_util.as_utc(parsed)
        error = data.get("error")
        return cls(
            rev=rev,
            count=data.get("count") if isinstance(data.get("count"), int) else 0,
            ringing=ringing if isinstance(ringing, str) and ringing else None,
            next=nxt,
            clock=data.get("clock") is True,
            error=error if isinstance(error, str) and error else None,
        )


@dataclass(slots=True)
class HoldingDevice:
    """A satellite that has the protocol's text sensor and sync action."""

    target: str  # the assist_satellite entity
    device_id: str
    sensor: str  # the text sensor's entity id
    node: str  # the ESPHome node name as its actions are named: <node>_voice_alarms_sync

    def service(self, name: str) -> str:
        """The esphome action ``name`` of this device."""
        return f"{self.node}_{name}"


@dataclass(frozen=True, slots=True)
class _Failed:
    """A list whose sync failed."""

    key: str  # _sent_key of the list
    tries: int
    retry_at: datetime


@dataclass(frozen=True, slots=True)
class _Carried:
    """When and with which schedule an alarm was sent to a device."""

    rev: int  # the first revision that carried it with this schedule
    schedule: str  # what decides when it rings (_schedule)
    at: datetime  # when that revision was sent: the device rings occurrences after it


@dataclass
class _DeviceRecord:
    """What is remembered of one device (stored, keyed by device id)."""

    rev: int = 0  # the last revision sent
    applied: int | None = None  # the last revision the device reported applied
    known: bool = False  # it showed a version 1 report once
    # When its clock was last known to be set: it has noticed every occurrence until then.
    clock_seen: datetime | None = None
    # Per alarm: how the device was last sent it.
    carried: dict[str, _Carried] = field(default_factory=dict)
    # Per alarm: the occurrence a skip_next: true that was sent stood for.
    skips: dict[str, datetime] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "applied": self.applied,
            "known": self.known,
            "clock_seen": self.clock_seen.isoformat() if self.clock_seen else None,
            "carried": {
                key: [value.rev, value.schedule, value.at.isoformat()]
                for key, value in self.carried.items()
            },
            "skips": {key: value.isoformat() for key, value in self.skips.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> _DeviceRecord:
        skips: dict[str, datetime] = {}
        for key, value in (data.get("skips") or {}).items():
            if (parsed := dt_util.parse_datetime(value)) is not None:
                skips[key] = dt_util.as_utc(parsed)
        return cls(
            rev=int(data.get("rev") or 0),
            applied=data.get("applied"),
            known=bool(data.get("known")),
            clock_seen=dt_util.parse_datetime(data.get("clock_seen") or ""),
            carried={
                key: _Carried(
                    int(value[0]),
                    str(value[1]),
                    (dt_util.parse_datetime(value[2]) if len(value) > 2 else None)
                    or REVISION_EPOCH,
                )
                for key, value in (data.get("carried") or {}).items()
            },
            skips=skips,
        )


class DeviceRingSession:
    """An alarm ringing on the satellite itself, shown like a ring session of ours.

    The binary sensor, the Dismiss button, the services and the intents use it as a
    RingSession: it only knows what the device reports, and its dismiss is the device's.
    """

    kind = KIND_ALARM
    message: str | None = None
    origin = "device"

    def __init__(self, devices: DeviceAlarms, target: Target, alarm_id: str) -> None:
        self._devices = devices
        self.target = target
        self.alarms: list[Alarm] = []
        self.id = f"device-{alarm_id}"
        self.label = tr(default_language(), "label_alarm")
        self.started = dt_util.utcnow()
        self.state = "ringing"
        # True while a dismiss or snooze is on its way to the device, and once the ring is
        # over. Not in between: a ring that goes on can be dismissed again.
        self.dismissed = False
        self.dismissed_by: str | None = None
        self.finished_at: datetime | None = None
        self.ringing_ids: list[str] = []
        self.add(alarm_id)

    @property
    def active(self) -> bool:
        """True until the device reports the ring over."""
        return self.finished_at is None

    @property
    def alarm_ids(self) -> list[str]:
        """Ids of the alarms ringing."""
        return [alarm.id for alarm in self.alarms]

    @property
    def ends(self) -> datetime:
        """When the ring stops by itself (as the device was told)."""
        durations = [self._devices.duration(alarm) for alarm in self.alarms]
        return self.started + timedelta(seconds=max(durations or [MAX_DURATION]))

    def add(self, alarm_id: str) -> None:
        """Another alarm joined the device's ring."""
        if alarm_id in self.ringing_ids:
            return
        self.ringing_ids.append(alarm_id)
        alarm = self._devices.manager.get_alarm(alarm_id)
        if alarm is not None:
            self.alarms.append(alarm)
            self.label = " & ".join(a.label for a in self.alarms)

    async def wait_finished(self, timeout: float | None = None) -> None:
        """Nothing runs here: the device rings."""

    def to_dict(self) -> dict[str, Any]:
        """Serialise for the frontend."""
        return {
            "id": self.id,
            "target": self.target.entity_id,
            "target_name": self.target.display,
            "kind": self.kind,
            "label": self.label,
            "message": None,
            "alarm_ids": self.alarm_ids,
            "state": self.state,
            "origin": self.origin,
            "started": self.started.isoformat(),
            "ends": self.ends.isoformat(),
            "dismissed_by": self.dismissed_by,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


class DeviceAlarms:
    """Keep the alarm lists of satellites that hold alarms themselves."""

    def __init__(self, hass: HomeAssistant, manager: AlarmManager) -> None:
        self.hass = hass
        self.manager = manager
        self._store: Store[dict[str, Any]] = Store(hass, DEVICE_STORAGE_VERSION, DEVICE_STORAGE_KEY)
        self._records: dict[str, _DeviceRecord] = {}
        # Once alarms the device rang, kept until it reports the ring over: id -> occurrence.
        self._awaiting: dict[str, datetime] = {}
        self._devices: dict[str, HoldingDevice] = {}  # by satellite entity id
        self._reports: dict[str, DeviceReport | None] = {}  # by device id
        # By device id: since when it reports, without a break, that its clock is set.
        self._clock_since: dict[str, datetime] = {}
        self._sent: dict[str, str] = {}  # by device id: the list last applied by a sync
        # By device id: the list whose sync failed. Sent again when it changes, when the
        # device reconnects, and at growing intervals while it stays connected.
        self._failed: dict[str, _Failed] = {}
        self._errors: dict[str, str | None] = {}
        self._sessions: dict[str, DeviceRingSession] = {}  # by satellite entity id
        # Occurrences Home Assistant rang because the device's clock was not set: id -> time.
        self._rung_here: dict[str, datetime] = {}
        self._force: set[str] = set()
        self._clearing: set[str] = set()  # device ids whose list is being emptied
        # Labels of once alarms removed after their ring, for the device's late reports.
        self._gone: dict[str, str] = {}
        self._sync_task: Any = None
        self._sync_again = False
        self._unsubs: list[CALLBACK_TYPE] = []
        self._unsub_states: CALLBACK_TYPE | None = None
        self._started = False

    # ------------------------------------------------------------- options

    @property
    def enabled(self) -> bool:
        """Whether satellites that can keep alarms ring them themselves."""
        value = self.manager.entry.options.get(CONF_DEVICE_ALARMS)
        return DEFAULT_DEVICE_ALARMS if value is None else bool(value)

    def duration(self, alarm: Alarm) -> int:
        """Ring duration as sent to the device."""
        seconds = alarm.duration or self.manager.default_duration
        return max(MIN_DURATION, min(MAX_DURATION, int(seconds)))

    # ----------------------------------------------------------- lifecycle

    async def async_load(self) -> None:
        """Load what is remembered of the devices."""
        data = await self._store.async_load() or {}
        for device_id, record in (data.get("devices") or {}).items():
            try:
                self._records[device_id] = _DeviceRecord.from_dict(record)
            except (TypeError, ValueError, IndexError):
                _LOGGER.warning("Ignoring corrupt device alarm record of %s", device_id)
        for alarm_id, value in (data.get("awaiting") or {}).items():
            if (parsed := dt_util.parse_datetime(value)) is not None:
                self._awaiting[alarm_id] = dt_util.as_utc(parsed)

    @callback
    def async_start(self) -> None:
        """Find the devices and start following them."""
        self._started = True
        if not self.enabled and self._awaiting:
            # Home Assistant rings them now: once alarms that rang go as they do.
            self._awaiting.clear()
            self._save()
        self._unsubs.append(
            self.hass.bus.async_listen(
                EVENT_SERVICE_REGISTERED, self._service_changed, event_filter=_esphome_service
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen(
                EVENT_SERVICE_REMOVED, self._service_changed, event_filter=_esphome_service
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed)
        )
        self._unsubs.append(self.hass.bus.async_listen(DEVICE_EVENT, self._device_event))
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._tick, CHECK_INTERVAL, cancel_on_shutdown=True
            )
        )
        self._refresh()

    async def async_stop(self) -> None:
        """Stop following the devices."""
        self._started = False
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        if self._sync_task is not None:
            await self._sync_task
        await self._store.async_save(self._data_to_save())

    def _data_to_save(self) -> dict[str, Any]:
        return {
            "devices": {key: record.to_dict() for key, record in self._records.items()},
            "awaiting": {key: value.isoformat() for key, value in self._awaiting.items()},
        }

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(self._data_to_save, 1)

    # ----------------------------------------------------------- discovery

    @callback
    def _service_changed(self, _event: Event) -> None:
        self._refresh()

    @callback
    def _registry_changed(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        entity_id = event.data.get("entity_id", "")
        if entity_id.startswith(("sensor.", "assist_satellite.")):
            self._refresh()

    @callback
    def _refresh(self) -> None:
        """Find the satellites that can hold alarms; sync those that newly can."""
        if not self._started:
            return
        found: dict[str, HoldingDevice] = {}
        for target in self.manager.targets():
            if target.device_id and (device := self._resolve(target)):
                found[target.entity_id] = device
        if not self.enabled:
            self._devices = {}
            self._clear_leftovers(found.values())
            self._track(found.values())
            return
        new = {
            device.device_id
            for entity_id, device in found.items()
            if self._devices.get(entity_id) != device
        }
        self._devices = found
        _LOGGER.debug("Satellites that can keep alarms: %s", sorted(found))
        for device in found.values():
            self._take_report(device, self.hass.states.get(device.sensor))
        self._track(found.values())
        if new:
            self.schedule_sync(force=new)

    def _resolve(self, target: Target) -> HoldingDevice | None:
        """The protocol's sensor and actions of the satellite's device, if it has them."""
        ent_reg = er.async_get(self.hass)
        sensor = next(
            (
                entry.entity_id
                for entry in er.async_entries_for_device(ent_reg, target.device_id or "")
                if entry.domain == "sensor"
                and entry.platform == ESPHOME_DOMAIN
                and _SENSOR_UNIQUE_ID.search(entry.unique_id)
            ),
            None,
        )
        if sensor is None:
            return None
        # The satellite's ESPHome config entry keeps the node name its actions are named by.
        device = dr.async_get(self.hass).async_get(target.device_id or "")
        if device is None:
            return None
        satellite = ent_reg.async_get(target.entity_id)
        entry_ids = [satellite.config_entry_id] if satellite else []
        if hasattr(device, "config_entry_id"):  # 2026.10+: one config entry per device
            entry_ids.append(device.config_entry_id)
        else:
            entry_ids.extend(device.config_entries)
        for entry_id in dict.fromkeys(entry_ids):
            entry = self.hass.config_entries.async_get_entry(entry_id) if entry_id else None
            if entry is None or entry.domain != ESPHOME_DOMAIN:
                continue
            node = _node_name(entry)
            if node and (
                self.hass.services.has_service(ESPHOME_DOMAIN, f"{node}_{SERVICE_SYNC}")
                or self._offline_known(device.id, sensor)
            ):
                return HoldingDevice(target.entity_id, device.id, sensor, node)
        return None

    def _offline_known(self, device_id: str, sensor: str) -> bool:
        """A satellite seen holding alarms that is not connected (yet).

        ESPHome registers a device's actions only once it connects: after a restart of
        Home Assistant a satellite that is still off has none. It still holds its alarms.
        """
        record = self._records.get(device_id)
        state = self.hass.states.get(sensor)
        unseen = state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        return unseen and record is not None and record.known

    @callback
    def _track(self, devices: Iterable[HoldingDevice]) -> None:
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        sensors = sorted(device.sensor for device in devices)
        if sensors:
            self._unsub_states = async_track_state_change_event(
                self.hass, sensors, self._sensor_changed
            )

    def device_for(self, entity_id: str) -> HoldingDevice | None:
        """The satellite as a holding device, if it is one and holding is on."""
        device = self._devices.get(entity_id)
        if device is None:
            return None
        record = self._records.get(device.device_id)
        if self._reports.get(device.device_id) is not None:
            return device
        # Unavailable (reconnecting, Home Assistant just started): as it was last seen.
        state = self.hass.states.get(device.sensor)
        unseen = state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        return device if unseen and record is not None and record.known else None

    # -------------------------------------------------------------- held

    def holds(self, alarm: Alarm, occurrence: datetime | None = None) -> bool:
        """Whether the satellite holds the alarm as it is now (it rings it itself).

        With ``occurrence``: whether it rings that one. When in doubt it does not, as an
        alarm that rings twice is better than one that does not ring.
        """
        if alarm.kind != KIND_ALARM or not self.enabled:
            return False
        device = self.device_for(alarm.target)
        if device is None:
            return False
        report = self._reports.get(device.device_id)
        if report is not None and not report.clock:
            return False  # connected, but it does not know the time: nothing rings there
        record = self._records.get(device.device_id)
        if record is None or record.applied is None:
            return False
        carried = record.carried.get(alarm.id)
        if (
            carried is None
            or record.applied < carried.rev
            or carried.schedule != _schedule(self._entry(alarm, False))
        ):
            return False  # not taken, or changed since (offline, or the sync failed)
        if report is None and (record.clock_seen is None or record.clock_seen < carried.at):
            return False  # it had no clock yet when last seen: it only rings later ones
        if occurrence is None:
            return True
        if occurrence < carried.at:
            return False  # before the device got it: it only rings later ones
        # A skip undone here that the device still has. (One that is past the grace was
        # not undone but forgotten.)
        return (
            record.skips.get(alarm.id) != occurrence
            or alarm.skipped_occurrence == occurrence
            or occurrence < self.manager.missed_before(dt_util.utcnow())
        )

    @callback
    def rung_here(self, alarm: Alarm, occurrence: datetime) -> None:
        """Home Assistant rings ``occurrence``.

        A device whose clock is not set yet would ring it as well once it is (within its
        10 minutes): it is told to skip it. (A one-time alarm leaves its list anyway.)
        """
        device = self.device_for(alarm.target)
        report = self._reports.get(device.device_id) if device else None
        if alarm.is_recurring and report is not None and not report.clock:
            self._rung_here[alarm.id] = occurrence

    def awaiting(self, alarm_id: str) -> bool:
        """A once alarm the device rang, kept until the device reports its ring over."""
        return alarm_id in self._awaiting

    @callback
    def rang(self, alarm: Alarm, occurrence: datetime) -> None:
        """The satellite holds ``alarm`` and its ``occurrence`` has come: it rings it."""
        _LOGGER.info(
            "%s '%s' at %s rings on %s itself",
            alarm.kind.title(),
            alarm.label,
            occurrence,
            alarm.target,
        )
        if not alarm.is_recurring and alarm.id not in self._awaiting:
            self._awaiting[alarm.id] = occurrence
            self._save()

    @callback
    def forget(self, alarm_id: str) -> None:
        """The alarm is gone or rescheduled."""
        self._rung_here.pop(alarm_id, None)
        if self._awaiting.pop(alarm_id, None) is not None:
            self._save()

    @callback
    def _ring_over(self, alarm_id: str, why: str) -> None:
        """A once alarm's ring on the device is over: it goes, as Home Assistant's do."""
        if self._awaiting.pop(alarm_id, None) is None:
            return
        self._save()
        alarm = self.manager.get_alarm(alarm_id)
        if alarm is not None and not alarm.is_recurring:
            _LOGGER.info("Removing one-time %s '%s' (%s)", alarm.kind, alarm.label, why)
            self._gone[alarm_id] = alarm.label
            for old in list(self._gone)[:-MAX_GONE]:
                del self._gone[old]
            self.manager.remove_rung(alarm)

    @callback
    def _check_awaiting(self) -> None:
        """Sensor-only end of a once alarm's ring (device-alarms.md 5.4).

        The device's event is optional, so the sensor decides too: the ring is over once
        the sensor no longer names the alarm and its next ring is not a snooze of it.
        """
        now = dt_util.utcnow()
        for alarm_id, occurrence in list(self._awaiting.items()):
            alarm = self.manager.get_alarm(alarm_id)
            if alarm is None:
                self.forget(alarm_id)
                continue
            if now - occurrence > AWAIT_END_MAX:
                self._ring_over(alarm_id, "its satellite never reported the ring over")
                continue
            device = self._devices.get(alarm.target)
            report = self._reports.get(device.device_id) if device else None
            if report is None or not report.clock or report.ringing == alarm_id:
                continue
            # From when it knew the time: back after a power cut, it may be about to ring.
            since = self._clock_since.get(device.device_id, now) if device else now
            if now < max(occurrence, since) + RING_START_SLACK:
                continue
            if report.next is not None and (
                now - RING_START_SLACK
                <= report.next
                <= now + timedelta(seconds=DEVICE_SNOOZE_SECONDS) + RING_START_SLACK
            ):
                continue  # may be its snooze (or the snooze ringing as the sensor catches up)
            self._ring_over(alarm_id, "its ring on the satellite is over")

    # ------------------------------------------------------------ reports

    @callback
    def _sensor_changed(self, event: Event[EventStateChangedData]) -> None:
        device = next(
            (d for d in self._devices.values() if d.sensor == event.data["entity_id"]), None
        )
        if device is None:
            if not self.enabled:
                self._refresh()  # a satellite whose list is to be emptied may be back
            return
        was = self._reports.get(device.device_id)
        report = self._take_report(device, event.data["new_state"])
        if report is None:
            # Unavailable, or no longer a version 1 device: whatever rang is out of reach.
            self._ring_ended(device.target, "unavailable")
            return
        record = self._records[device.device_id]
        if was is None:
            # Back (reconnected, restarted) or new: it gets its list.
            self.schedule_sync(force={device.device_id})
        elif report.rev != was.rev and report.rev < record.rev:
            # It lost a sync (restarted, flash not written): send the list again.
            _LOGGER.info(
                "%s reports alarm revision %s, %s was sent: sending its alarms again",
                device.target,
                report.rev,
                record.rev,
            )
            self.schedule_sync(force={device.device_id})
        elif report.rev > record.rev:
            # Synced by someone else (a reinstall of the integration): ours goes above it.
            self.schedule_sync(force={device.device_id})
        elif report.clock != was.clock:
            self.schedule_sync()  # which skip it needs depends on it
        self._update_session(device, report)
        self._check_awaiting()

    @callback
    def _take_report(self, device: HoldingDevice, state: Any) -> DeviceReport | None:
        """Remember the sensor's report; it decides what the device holds."""
        now = dt_util.utcnow()
        was = self._reports.get(device.device_id)
        report = DeviceReport.parse(state.state if state is not None else None)
        self._reports[device.device_id] = report
        if report is not None and report.clock:
            if was is None or not was.clock:
                self._clock_since[device.device_id] = now
                self._records.setdefault(device.device_id, _DeviceRecord()).clock_seen = now
                self._save()
        elif was is not None and was.clock:
            self._clock_since.pop(device.device_id, None)
            record = self._records.setdefault(device.device_id, _DeviceRecord())
            until = now if report is not None else now - GONE_UNNOTICED
            record.clock_seen = max(record.clock_seen or until, until)
            self._save()
        if report is None:
            return None
        record = self._records.setdefault(device.device_id, _DeviceRecord())
        if not record.known or record.applied != report.rev:
            record.known = True
            record.applied = report.rev
            self._save()
        if report.error != self._errors.get(device.device_id):
            self._errors[device.device_id] = report.error
            if report.error:
                _LOGGER.warning(
                    "%s did not take its alarms (Home Assistant rings them): %s",
                    device.target,
                    report.error,
                )
        return report

    @callback
    def _update_session(self, device: HoldingDevice, report: DeviceReport) -> None:
        session = self._sessions.get(device.target)
        if report.ringing is not None:
            if session is None or not session.active:
                self._ring_started(device.target, report.ringing)
            else:
                session.add(report.ringing)
                self.manager.session_changed(session)
        elif session is not None and session.active:
            self._ring_ended(device.target, None)

    @callback
    def _ring_started(self, entity_id: str, alarm_id: str) -> DeviceRingSession | None:
        target = self.manager.target(entity_id)
        if target is None:
            return None
        session = DeviceRingSession(self, target, alarm_id)
        self._sessions[entity_id] = session
        _LOGGER.info("%s rings '%s' itself", target.display, session.label)
        self.manager.session_changed(session)
        return session

    @callback
    def _ring_ended(self, entity_id: str, how: str | None) -> None:
        session = self._sessions.get(entity_id)
        if session is None or not session.active:
            return
        if session.dismissed_by is None:
            session.dismissed_by = how or "device"
        session.dismissed = True
        session.state = "done"
        session.finished_at = dt_util.utcnow()
        self.manager.device_session_finished(session)

    @callback
    def _device_event(self, event: Event) -> None:
        """The device's report of one alarm (device-alarms.md 4)."""
        target = get_target_for_device(self.hass, event.data.get("device_id"))
        if target is None or target.entity_id not in self._devices:
            return
        kind = event.data.get("type")
        alarm_id = event.data.get("id") or ""
        alarm = self.manager.get_alarm(alarm_id)
        if kind == "ringing" and alarm_id:
            session = self._sessions.get(target.entity_id)
            if session is None or not session.active:
                self._ring_started(target.entity_id, alarm_id)
            else:
                session.add(alarm_id)
        elif kind in ("dismissed", "snoozed"):
            how = {"timeout": "timeout", "snoozed": "snooze"}.get(
                event.data.get("reason") or kind, "device"
            )
            session = self._sessions.get(target.entity_id)
            if session is not None and session.active and session.dismissed_by is None:
                session.dismissed_by = how
            if kind == "dismissed":
                self._ring_over(alarm_id, "dismissed on the satellite")
        elif kind == "missed":
            _LOGGER.warning(
                "%s missed alarm '%s': it noticed the time more than 10 minutes late "
                "(clock not set after a power cut, or switched off)",
                target.display,
                alarm.label if alarm else self._gone.get(alarm_id, alarm_id),
            )
            self._ring_over(alarm_id, "missed on the satellite")
        elif kind == "refused":
            _LOGGER.warning(
                "%s refused its alarms (Home Assistant rings them): %s",
                target.display,
                event.data.get("reason"),
            )

    @callback
    def _tick(self, _now: datetime) -> None:
        self._check_awaiting()
        if self.enabled:
            # A skip whose occurrence has settled goes out as skip_next: false (and so on),
            # and a failed sync is tried again when it is time.
            self.schedule_sync()
        elif any(dt_util.utcnow() >= failed.retry_at for failed in self._failed.values()):
            self._refresh()  # a list that could not be emptied

    # ---------------------------------------------------------- sessions

    def session_for(self, entity_id: str) -> DeviceRingSession | None:
        """The ring on the satellite itself, while it lasts."""
        session = self._sessions.get(entity_id)
        return session if session is not None and session.active else None

    def sessions(self) -> list[DeviceRingSession]:
        """Rings on satellites."""
        return [s for s in self._sessions.values() if s.active]

    async def async_dismiss(self, session: DeviceRingSession, by: str) -> None:
        """Dismiss the ring on the device; raises when the device cannot be told."""
        if not await self._stop_ring(session, SERVICE_DISMISS, by) and session.active:
            raise LocalizedError("err_satellite_unreachable", name=session.target.display)

    async def _stop_ring(self, session: DeviceRingSession, service: str, by: str) -> bool:
        """Call ``service`` of the session's device; False if that failed."""
        device = self._devices.get(session.target.entity_id)
        if device is None:
            _LOGGER.warning("Cannot reach %s to stop its alarm", session.target.display)
            return False
        session.dismissed = True
        session.dismissed_by = by
        done = False
        try:
            done = await self._call(device, service)
        finally:
            if session.active:
                # Still ringing as far as the device reported: it can be tried again.
                session.dismissed = False
                if not done:
                    session.dismissed_by = None
        return done

    async def _call(self, device: HoldingDevice, service: str, **data: Any) -> bool:
        try:
            await self.hass.services.async_call(
                ESPHOME_DOMAIN, device.service(service), data, blocking=True
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Calling %s of %s failed: %s", service, device.target, err)
            return False
        return True

    async def async_snooze(self, session: DeviceRingSession) -> Alarm:
        """Snooze the ring on the device for the alarm's own snooze length.

        Returns an alarm that is not stored, only telling when it rings again: the
        snooze is the device's. Raises when the device cannot be told.
        """
        if not await self._stop_ring(session, SERVICE_SNOOZE, "snooze"):
            raise LocalizedError("err_satellite_unreachable", name=session.target.display)
        when = dt_util.as_local(dt_util.utcnow() + timedelta(seconds=DEVICE_SNOOZE_SECONDS))
        base = session.alarms[0] if session.alarms else None
        snoozed = Alarm(
            target=session.target.entity_id,
            time=when.time(),
            date=when.date(),
            name=tr(default_language(), "snoozed_name", label=session.label),
            kind=KIND_ALARM,
        )
        if base is not None:
            snoozed.id = base.id
        return snoozed

    # -------------------------------------------------------------- sync

    @callback
    def schedule_sync(self, force: set[str] | None = None) -> None:
        """Send every holding satellite its list where it changed (or ``force``)."""
        if force:
            self._force |= force
        if not self._started or not self.enabled:
            return
        if self._sync_task is not None and not self._sync_task.done():
            self._sync_again = True
            return
        self._sync_task = self.hass.async_create_task(self._sync_all(), eager_start=False)

    async def _sync_all(self) -> None:
        while True:
            self._sync_again = False
            for entity_id in list(self._devices):
                device = self.device_for(entity_id)
                if device is None or not self._started:
                    continue
                force = device.device_id in self._force
                self._force.discard(device.device_id)
                await self._sync(device, force=force)
            if not self._sync_again:
                return

    async def _sync(self, device: HoldingDevice, *, force: bool) -> None:
        if self._reports.get(device.device_id) is None:
            return  # not connected: it gets its list when its sensor reports again
        record = self._records.setdefault(device.device_id, _DeviceRecord())
        now = dt_util.utcnow()
        entries, skips = self._entries(device.target, record, now)
        key = _sent_key(entries, skips)
        failed = self._failed.get(device.device_id)
        if not force and (
            key == self._sent.get(device.device_id)
            or (failed is not None and failed.key == key and now < failed.retry_at)
        ):
            return
        # A skip used up on the device is armed again only by a false (device-alarms.md
        # 2.5): one skip after another, inside the time a passed one is kept, needs it.
        rearm = {
            alarm_id
            for alarm_id, occurrence in skips.items()
            if alarm_id in record.skips and record.skips[alarm_id] != occurrence
        }
        if rearm:
            first = [
                {**entry, "skip_next": False} if entry["id"] in rearm else entry
                for entry in entries
            ]
            if not await self._send(device, record, first, {}, key):
                return
        await self._send(device, record, entries, skips)

    async def _send(
        self,
        device: HoldingDevice,
        record: _DeviceRecord,
        entries: list[dict[str, Any]],
        skips: dict[str, datetime],
        wanted: str | None = None,
    ) -> bool:
        """Send one list. ``wanted``: the key of the list to get to, if not this one."""
        now = dt_util.utcnow()
        seconds = int((now - REVISION_EPOCH).total_seconds())
        revision = max(record.rev + 1, seconds, (record.applied or 0) + 1)
        payload = json.dumps(
            {"v": PROTOCOL_VERSION, "alarms": entries}, separators=(",", ":"), ensure_ascii=False
        )
        record.rev = revision
        report = self._reports.get(device.device_id)
        if report is not None and report.clock:
            record.clock_seen = now
        # Remembered before the call: one that fails may still have reached the device, and
        # what the device then holds is told by the revision it reports.
        carried: dict[str, _Carried] = {}
        for entry in entries:
            alarm_id = entry["id"]
            schedule = _schedule(entry)
            before = record.carried.get(alarm_id)
            skipped = record.skips.get(alarm_id)
            unskipped = skipped is not None and skipped > now and skips.get(alarm_id) != skipped
            if before is None or before.schedule != schedule:
                carried[alarm_id] = _Carried(revision, schedule, now)
            elif record.applied is None or record.applied < before.rev:
                carried[alarm_id] = _Carried(revision, schedule, now)  # not taken yet
            elif unskipped:
                # Held only once the device knows; it keeps the alarm's state meanwhile.
                carried[alarm_id] = _Carried(revision, schedule, before.at)
            else:
                carried[alarm_id] = before
        # Alarms no longer in the list may be gone from the device or not: not held, but
        # remembered (a list that is to be emptied is tried again).
        dropped = {
            alarm_id: _Carried(revision, "", now)
            for alarm_id in record.carried
            if alarm_id not in carried
        }
        record.carried = {**dropped, **carried}
        # Likewise a skip the device may have got.
        record.skips = {**record.skips, **skips}
        self._save()
        _LOGGER.debug(
            "Sending %s alarm(s) to %s, revision %s", len(entries), device.target, revision
        )
        if not await self._call(device, SERVICE_SYNC, revision=revision, alarms=payload):
            key = wanted or _sent_key(entries, skips)
            failed = self._failed.get(device.device_id)
            tries = failed.tries + 1 if failed is not None and failed.key == key else 1
            delay = RETRY_DELAYS[min(tries, len(RETRY_DELAYS)) - 1]
            self._failed[device.device_id] = _Failed(key, tries, dt_util.utcnow() + delay)
            # Which list the device has is not known: going back to the one before is sent.
            self._sent.pop(device.device_id, None)
            return False
        self._failed.pop(device.device_id, None)
        self._sent[device.device_id] = _sent_key(entries, skips)
        record.carried = carried
        record.skips = dict(skips)
        self._save()
        return True

    def _entries(
        self, entity_id: str, record: _DeviceRecord, now: datetime
    ) -> tuple[list[dict[str, Any]], dict[str, datetime]]:
        """The satellite's list: its alarms (never reminders), as many as fit."""
        alarms = [
            alarm
            for alarm in self.manager.alarms_for_target(entity_id)
            if alarm.kind == KIND_ALARM and _ID_RE.match(alarm.id)
        ]
        # A once alarm that is ringing must stay, or the list would stop it.
        alarms.sort(key=lambda alarm: not self.awaiting(alarm.id))
        device = self._devices.get(entity_id)
        report = self._reports.get(device.device_id) if device else None
        entries: list[dict[str, Any]] = []
        skips: dict[str, datetime] = {}
        size = len(_dump({"v": PROTOCOL_VERSION, "alarms": []}))
        left_out = 0
        for alarm in alarms:
            skip = self._skip(
                alarm,
                record,
                now,
                rung_here=self._rung_here.get(alarm.id),
                clock=report is None or report.clock,
            )
            entry = self._entry(alarm, skip is not None)
            grown = len(_dump(entry).encode()) + (1 if entries else 0)
            if len(entries) >= MAX_ALARMS or size + grown > MAX_LIST_BYTES:
                left_out += 1
                continue
            entries.append(entry)
            size += grown
            if skip is not None:
                skips[alarm.id] = skip
        if left_out:
            _LOGGER.warning(
                "%s alarm(s) of %s do not fit into its list (%s at most): Home Assistant "
                "rings them",
                left_out,
                entity_id,
                MAX_ALARMS,
            )
        return entries, skips

    @staticmethod
    def _skip(
        alarm: Alarm,
        record: _DeviceRecord,
        now: datetime,
        *,
        rung_here: datetime | None,
        clock: bool,
    ) -> datetime | None:
        """The occurrence the device should skip, if any (device-alarms.md 2.5).

        The device uses a skip on the first occurrence it has not noticed yet: the next
        one while its clock is set, else maybe one that passed since it last was. So a
        skip is only sent while it is for that one; any other waits.
        """
        if not alarm.is_recurring:
            return None
        seen = now if clock else record.clock_seen or now - SKIP_SETTLE
        first = alarm.next_scheduled(seen - CLOCK_SKEW)
        if first is not None and first <= now - SKIP_SETTLE:
            # Too old to ring there, but if the device did not notice it either, a skip of
            # an occurrence ahead would be used on it. One that passed since may need it.
            first = alarm.next_scheduled(now - SKIP_SETTLE)
            if first is not None and first > now:
                return None
        if first is None:
            return None
        if first == alarm.skipped_occurrence:
            return first
        if first <= now and (
            # Home Assistant rang it (and it was not rescheduled since) ...
            first == rung_here == alarm.last_fired
            # ... or forgot the skip as the occurrence passed.
            or first == record.skips.get(alarm.id)
        ):
            return first
        return None

    def _entry(self, alarm: Alarm, skip_next: bool) -> dict[str, Any]:
        """One alarm as the device takes it (device-alarms.md 2.2)."""
        ramp = self.manager.ramp
        volume = self.manager.alarm_volume
        entry: dict[str, Any] = {
            "id": alarm.id,
            "time": alarm.time.strftime("%H:%M"),
            "days": list(alarm.weekdays),
            "enabled": alarm.enabled,
            "skip_next": skip_next,
            "label": _cut(alarm.label, MAX_LABEL_BYTES),
            "duration_s": self.duration(alarm),
            "ramp_s": max(0, min(MAX_RAMP, round(ramp.seconds))),
            "ramp_start": round(ramp.start, 3),
            "volume": None if volume is None else round(volume, 3),
            "snooze_s": DEVICE_SNOOZE_SECONDS,
        }
        if not alarm.is_recurring and alarm.date is not None:
            entry["date"] = alarm.date.isoformat()
        return entry

    # ----------------------------------------------------- holding off

    @callback
    def _clear_leftovers(self, devices: Iterable[HoldingDevice]) -> None:
        """Holding is off: empty the lists of satellites that were given one.

        Otherwise they would go on ringing what Home Assistant now rings as well.
        """
        for device in devices:
            record = self._records.get(device.device_id)
            if record is None or device.device_id in self._clearing:
                continue
            state = self.hass.states.get(device.sensor)
            report = DeviceReport.parse(state.state if state else None)
            if report is None:
                continue  # not connected: when its sensor reports again
            if not record.carried and report.rev >= record.rev:
                continue  # emptied (a call that did not fail may still have been lost)
            self._clearing.add(device.device_id)
            self.hass.async_create_task(self._clear(device, record))

    async def _clear(self, device: HoldingDevice, record: _DeviceRecord) -> None:
        try:
            if await self._send(device, record, [], {}):
                _LOGGER.info("Emptied the alarm list of %s: keeping alarms is off", device.target)
        finally:
            self._clearing.discard(device.device_id)


def _node_name(entry: Any) -> str | None:
    """The node name ESPHome names a device's actions by (hyphens as underscores).

    ESPHome registers ``esphome.<name>_<action>`` with the name the device reports;
    the config entry keeps that name as ``device_name``.
    """
    runtime = getattr(entry, "runtime_data", None)
    info = getattr(runtime, "device_info", None)
    name = getattr(info, "name", None) or entry.data.get("device_name")
    return name.replace("-", "_") if isinstance(name, str) and name else None


@callback
def _esphome_service(event_data: dict[str, Any]) -> bool:
    return event_data.get("domain") == ESPHOME_DOMAIN and str(
        event_data.get("service", "")
    ).endswith(SERVICE_SYNC)


def _sent_key(entries: list[dict[str, Any]], skips: dict[str, datetime]) -> str:
    """What a sync sent: the list, and which occurrence each skip_next stood for."""
    return _dump([entries, {key: value.isoformat() for key, value in skips.items()}])


def _schedule(entry: dict[str, Any]) -> str:
    """What of a list entry decides when the device rings it.

    Not its label, volume and so on: an alarm whose new label did not reach the device
    still rings there on time. ``skip_next`` is looked at per occurrence.
    """
    return _dump([entry["time"], entry["days"], entry.get("date"), entry["enabled"]])


def _dump(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


def _cut(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` UTF-8 bytes, never inside a character."""
    return text.encode()[:limit].decode(errors="ignore")
