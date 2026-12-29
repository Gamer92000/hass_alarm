"""Intents (also exposed as LLM tools) for Voice Alarms.

Responses are spoken in the language of the conversation (``intent.language``); the
tool descriptions stay English because they are read by the LLM, not the user.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import intent
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    INTENT_DELETE,
    INTENT_DISMISS,
    INTENT_LIST,
    INTENT_SET,
    INTENT_SKIP_NEXT,
    INTENT_TYPES,
    INTENT_UPDATE,
    KIND_ALARM,
    KIND_REMINDER,
    MAX_IN_MINUTES,
    RECENTLY_DISMISSED_SECONDS,
    SNOOZE_AFTER_DEVICE_STOP_SECONDS,
    WEEKDAY_CODES,
)
from .i18n import LocalizedError, format_clock, normalize_language, tr
from .manager import AlarmManager
from .models import (
    Alarm,
    ParseError,
    both_halves,
    minutes_from_now,
    parse_date,
    parse_minutes,
    parse_time,
    parse_twelve_hour,
    parse_weekdays,
    sooner_half_day,
)
from .ringer import STATE_PAUSED, RingSession
from .speech import (
    capitalize,
    describe_alarm,
    describe_briefly,
    format_day,
    format_days,
    format_duration,
    format_relative,
    format_when,
    join_list,
)
from .targets import Target, get_target, get_target_for_device

_LOGGER = logging.getLogger(__name__)

WEEKDAYS_HELP = (
    "Weekdays the alarm repeats on, as a list or comma separated string of "
    f"{', '.join(WEEKDAY_CODES)}; 'daily', 'weekdays' and 'weekends' are also "
    "accepted. Omit for a one-time alarm."
)
TARGET_HELP = (
    "Name, area or entity id of the voice satellite. Defaults to the satellite the "
    "user is speaking through; only set it when the user names another one."
)
TIME_HELP = "Time in 24-hour HH:MM format, e.g. '06:30' or '18:00'."
DATE_HELP = (
    "Date for a one-time alarm as YYYY-MM-DD, or 'today', 'tomorrow' or a weekday name. "
    "Omit to use the next time the given time comes around."
)
MATCH_HELP = "Filters to pick the alarm(s): alarm_id (exact), name, time, weekdays, date, target."
ID_FILTER_HELP = "Exact alarm id from a previous listing."
NAME_FILTER_HELP = "Name or label of the alarm, to find it."
TIME_FILTER_HELP = "Ring time of the alarm, to find it; 24-hour HH:MM."
# With the twelve hour option a time said without morning or evening reaches the intent as
# said, and the intent picks the half of the day.
TWELVE_HOUR_RULE = (
    "A time from 1 to 12 o'clock said without morning, evening, am or pm: pass it exactly as "
    "said ('8', '10:30'). A time said with morning, evening, am or pm: always add am or pm "
    "('10:30 in the morning' is '10:30 am', never '10:30'; '8 in the evening' is '8 pm'). "
    "A time from 13 to 23 o'clock: 24-hour HH:MM ('20:00')."
)
TIME_HELP_TWELVE_HOUR = (
    "Time. " + TWELVE_HOUR_RULE + " Without am or pm it rings at whichever of the morning "
    "and the evening time comes first, or in the morning when a date or weekdays are given."
)
TIME_FILTER_HELP_TWELVE_HOUR = (
    "Ring time of the alarm, to find it. " + TWELVE_HOUR_RULE + " Without am or pm it finds "
    "both the morning and the evening alarm."
)
NEW_TIME_HELP_TWELVE_HOUR = (
    "New time. " + TWELVE_HOUR_RULE + " Without am or pm a one-time alarm rings at whichever "
    "of the morning and the evening time comes first, a repeating alarm or one given a new "
    "date in the morning."
)
WEEKDAYS_FILTER_HELP = (
    "Repeat days of the alarm, to find it: list or comma separated "
    f"{', '.join(WEEKDAY_CODES)}, or 'daily', 'weekdays', 'weekends'."
)
DATE_FILTER_HELP = (
    "Day the alarm rings on, to find it: YYYY-MM-DD, 'today', 'tomorrow' or a weekday name."
)
TARGET_FILTER_HELP = "Satellite the alarm belongs to (name/area), to find it."


class IntentFailed(LocalizedError):
    """User facing failure; ``key`` names the text in ``i18n.py``."""


class NothingRinging(IntentFailed):
    """Nothing to stop: a local sentence ('stop the alarm') is better left to the LLM."""


class _VoiceAlarmIntent(intent.IntentHandler):
    """Base class."""

    platforms = None
    slots: dict[Any, Any] | None = None
    # Slot descriptions that replace those in ``slots`` with the twelve hour option.
    twelve_hour_help: dict[str, str] = {}

    def __init__(self, manager: AlarmManager) -> None:
        self.manager = manager

    @property
    def slot_schema(self) -> dict[Any, Any] | None:
        """Slots, described for the LLM as the twelve hour option wants them."""
        if self.slots is None or not self.twelve_hour_help or not self.manager.twelve_hour:
            return self.slots
        return {
            (
                type(key)(key.schema, description=self.twelve_hour_help[key.schema])
                if key.schema in self.twelve_hour_help
                else key
            ): validator
            for key, validator in self.slots.items()
        }

    def _said_halves(self, text: Any) -> tuple[time, time] | None:
        """Both readings of a time said without morning or evening, with the option on."""
        if self.manager.twelve_hour and (said := parse_twelve_hour(text)):
            return both_halves(said)
        return None

    @property
    def hass(self) -> HomeAssistant:
        """Home Assistant."""
        return self.manager.hass

    # -------------------------------------------------------------- helpers

    @staticmethod
    def _slot(intent_obj: intent.Intent, name: str) -> Any:
        slot = intent_obj.slots.get(name)
        if not slot:
            return None
        value = slot.get("value")
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @staticmethod
    def _lang(intent_obj: intent.Intent) -> str:
        """Language of the conversation, reduced to one we can speak."""
        return normalize_language(intent_obj.language)

    def _current_target(self, intent_obj: intent.Intent) -> Target | None:
        if intent_obj.satellite_id and (target := get_target(self.hass, intent_obj.satellite_id)):
            return target
        return get_target_for_device(self.hass, intent_obj.device_id)

    def _target_names(self, lang: str) -> str:
        names = [t.display for t in self.manager.targets()]
        return join_list(names, lang) if names else tr(lang, "none_configured")

    def _resolve_target(self, intent_obj: intent.Intent, query: str | None) -> Target:
        lang = self._lang(intent_obj)
        if query:
            matches = self.manager.match_target(query)
            if len(matches) == 1:
                return matches[0]
            if not matches:
                raise IntentFailed(
                    "err_unknown_satellite", query=query, names=self._target_names(lang)
                )
            raise IntentFailed(
                "err_ambiguous_satellite",
                query=query,
                names=join_list([t.display for t in matches], lang),
            )
        current = self._current_target(intent_obj)
        if current is not None:
            return current
        targets = self.manager.targets()
        if len(targets) == 1:
            return targets[0]
        raise IntentFailed("err_no_current_satellite", names=self._target_names(lang))

    def _match_alarms(self, intent_obj: intent.Intent) -> list[Alarm]:
        alarm_id = self._slot(intent_obj, "alarm_id")
        alarms = self.manager.sorted_alarms()
        if alarm_id:
            found = [a for a in alarms if a.id == alarm_id]
            if not found:
                raise IntentFailed("err_no_alarm_id", alarm_id=alarm_id)
            return found
        target_query = self._slot(intent_obj, "target")
        if target_query:
            matches = self.manager.match_target(target_query)
            if not matches:
                raise IntentFailed(
                    "err_unknown_satellite",
                    query=target_query,
                    names=self._target_names(self._lang(intent_obj)),
                )
            ids = {t.entity_id for t in matches}
            alarms = [a for a in alarms if a.target in ids]
        if time_text := self._slot(intent_obj, "time"):
            # 'My alarm at 8' is the one at 08:00 or at 20:00.
            wanted_times = self._said_halves(time_text) or (parse_time(time_text),)
            alarms = [a for a in alarms if a.time in wanted_times]
        if name := self._slot(intent_obj, "name"):
            lowered = str(name).lower()
            exact = [a for a in alarms if (a.name or "").lower() == lowered]
            if exact:
                alarms = exact
            else:
                alarms = [
                    a
                    for a in alarms
                    if lowered in a.label.lower()
                    or lowered in a.label_in(self._lang(intent_obj)).lower()
                    or (a.message and lowered in a.message.lower())
                    or (a.name and a.name.lower() in lowered)
                ]
        if weekdays := self._slot(intent_obj, "weekdays"):
            wanted = set(parse_weekdays(weekdays))
            if wanted:
                same = [a for a in alarms if set(a.weekdays) == wanted]
                alarms = same or [a for a in alarms if wanted & set(a.weekdays)]
        if date_text := self._slot(intent_obj, "date"):
            now = dt_util.utcnow()
            wanted_date = parse_date(date_text, now)
            alarms = [a for a in alarms if a.occurrence_on(wanted_date, now) is not None]
        return alarms

    def _has_filters(self, intent_obj: intent.Intent) -> bool:
        return any(
            self._slot(intent_obj, key)
            for key in ("alarm_id", "name", "time", "weekdays", "date", "target")
        )

    def _names_one(self, intent_obj: intent.Intent) -> bool:
        """True if the slots point at one particular alarm rather than a group."""
        return any(self._slot(intent_obj, key) for key in ("alarm_id", "name", "time"))

    def _pick_one(self, intent_obj: intent.Intent, candidates: list[Alarm], verb: str) -> Alarm:
        """Pick exactly one alarm; ``verb`` is the i18n key of what would be done to it."""
        lang = self._lang(intent_obj)
        if not candidates:
            if not self.manager.alarms:
                raise IntentFailed("err_none_configured")
            raise IntentFailed(
                "err_no_match", all=self._describe_all(self.manager.sorted_alarms(), lang)
            )
        if len(candidates) == 1:
            return candidates[0]
        current = self._current_target(intent_obj)
        if current is not None:
            here = [a for a in candidates if a.target == current.entity_id]
            if len(here) == 1:
                return here[0]
        raise IntentFailed(
            "err_which_one",
            count=len(candidates),
            verb=tr(lang, verb),
            all=self._describe_all(candidates, lang),
        )

    def _describe_all(self, alarms: list[Alarm], lang: str) -> str:
        now = dt_util.utcnow()
        parts = [
            describe_alarm(a, self.manager.target(a.target), now, language=lang)
            + tr(lang, "id_suffix", alarm_id=a.id)
            for a in alarms
        ]
        return "; ".join(parts)

    def _where(self, alarm: Alarm) -> str:
        target = self.manager.target(alarm.target)
        return target.display if target else alarm.target

    # ------------------------------------------------------------- handling

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        """Handle with uniform error reporting in the conversation language."""
        response = intent_obj.create_response()
        lang = self._lang(intent_obj)
        try:
            await self._handle(intent_obj, response)
        except (NothingRinging, ParseError) as err:
            # Not FAILED_TO_HANDLE: a pipeline that prefers local intents hands these on to
            # its conversation agent instead of speaking them. Nothing to stop, or words a
            # local sentence caught as a time, a date, weekdays or minutes but that do not
            # parse as such.
            response.async_set_error(
                intent.IntentResponseErrorCode.NO_VALID_TARGETS, err.localized(lang)
            )
        except LocalizedError as err:  # IntentFailed, AlarmError
            response.async_set_error(
                intent.IntentResponseErrorCode.FAILED_TO_HANDLE, err.localized(lang)
            )
        except vol.Invalid as err:
            response.async_set_error(
                intent.IntentResponseErrorCode.FAILED_TO_HANDLE,
                tr(lang, "err_invalid_input", error=str(err)),
            )
        return response

    async def _handle(self, intent_obj: intent.Intent, response: intent.IntentResponse) -> None:
        raise NotImplementedError


class SetAlarmIntent(_VoiceAlarmIntent):
    """Create an alarm or reminder."""

    intent_type = INTENT_SET
    description = (
        "Create an alarm or a spoken reminder on a voice satellite. Examples: 'wake me at 7', "
        "'set an alarm for 6:30 on weekdays', 'remind me at 17:00 to call mom', 'remind me "
        "to check the oven in 20 minutes'. Give either a time or in_minutes. The alarm is "
        "one-time unless weekdays are given. Give a message to create a reminder that is spoken "
        "aloud instead of an alarm sound. Rings on the satellite the user is talking to unless "
        "a target is named. The response says exactly what was created; repeat it to the user."
    )
    twelve_hour_help = {"time": TIME_HELP_TWELVE_HOUR}
    slots = {
        vol.Optional("time", description=TIME_HELP): cv.string,
        vol.Optional(
            "in_minutes",
            description="Instead of a time: ring this many minutes from now ('in 20 minutes' "
            "is 20, 'in 2 hours' is 120), at most 10 years. Leave out time, date and "
            "weekdays. For weeks, months or years from now give a date and a time instead.",
        ): vol.Coerce(int),
        vol.Optional("date", description=DATE_HELP): cv.string,
        vol.Optional("weekdays", description=WEEKDAYS_HELP): vol.Any(cv.string, [cv.string]),
        vol.Optional(
            "name", description="Short label for the alarm, e.g. 'work' or 'medication'."
        ): cv.string,
        vol.Optional(
            "message",
            description="Text to speak when it fires. Providing it makes this a reminder instead of an alarm.",
        ): cv.string,
        vol.Optional("target", description=TARGET_HELP): cv.string,
        vol.Optional(
            "duration_minutes",
            description="How many minutes the alarm sound plays before it stops by itself (default from settings, normally 5).",
        ): vol.Coerce(int),
    }

    async def _handle(self, intent_obj: intent.Intent, response: intent.IntentResponse) -> None:
        now = dt_util.utcnow()
        lang = self._lang(intent_obj)
        time_text = self._slot(intent_obj, "time")
        in_minutes = self._slot(intent_obj, "in_minutes")
        weekdays = parse_weekdays(self._slot(intent_obj, "weekdays"))
        date_text = self._slot(intent_obj, "date")
        if weekdays and date_text:
            raise IntentFailed("err_date_and_weekdays")
        if in_minutes is not None:
            if time_text or date_text or weekdays:
                raise IntentFailed("err_minutes_alone")
            minutes = parse_minutes(in_minutes)
            if minutes > MAX_IN_MINUTES:
                raise IntentFailed("err_minutes_too_many")
            ring_at = minutes_from_now(minutes, now)
            at, on_date = ring_at.time(), ring_at.date()
        elif time_text is None:
            raise IntentFailed("err_no_time")
        else:
            at = parse_time(time_text)
            on_date = parse_date(date_text, now) if date_text else None
            # 'Wake me at 8' means whichever 8 comes next, as long as no day pins it down.
            if not weekdays and on_date is None and (halves := self._said_halves(time_text)):
                at = sooner_half_day(halves[0], now)
        target = self._resolve_target(intent_obj, self._slot(intent_obj, "target"))
        message = self._slot(intent_obj, "message")
        duration_minutes = self._slot(intent_obj, "duration_minutes")
        alarm = self.manager.build_alarm(
            target=target.entity_id,
            at=at,
            on_date=on_date,
            weekdays=weekdays,
            name=self._slot(intent_obj, "name"),
            message=message,
            kind=KIND_REMINDER if message else KIND_ALARM,
            duration=parse_minutes(duration_minutes) * 60 if duration_minutes else None,
        )
        alarm = await self.manager.async_add_alarm(alarm)
        nxt = alarm.next_pending(dt_util.utcnow())
        response.async_set_speech(
            tr(lang, "created", alarm=describe_alarm(alarm, target, now, language=lang))
        )
        response.async_set_speech_slots(
            {
                "alarm_id": alarm.id,
                "target": target.entity_id,
                "target_name": target.display,
                "next": nxt.isoformat() if nxt else None,
                "repeats": _repeats(alarm, lang),
            }
        )


class ListAlarmsIntent(_VoiceAlarmIntent):
    """List alarms."""

    intent_type = INTENT_LIST
    description = (
        "List all configured alarms and reminders with their next ring time, and anything "
        "currently ringing. Optionally limit to one satellite. Give a date to get only what "
        "rings on that day as a short list of times, e.g. for 'when will you wake me "
        "tomorrow?' or 'do I have an alarm on Friday?'."
    )
    slots = {
        vol.Optional(
            "target", description="Only list alarms on this satellite (name/area)."
        ): cv.string,
        vol.Optional(
            "date",
            description="Only list what rings on this day: YYYY-MM-DD, 'today', 'tomorrow' or "
            "a weekday name.",
        ): cv.string,
    }

    async def _handle(self, intent_obj: intent.Intent, response: intent.IntentResponse) -> None:
        now = dt_util.utcnow()
        lang = self._lang(intent_obj)
        target_query = self._slot(intent_obj, "target")
        alarms = self.manager.sorted_alarms()
        scope = ""
        scoped: list[Target] = []
        if target_query:
            scoped = self.manager.match_target(target_query)
            if not scoped:
                raise IntentFailed(
                    "err_unknown_satellite", query=target_query, names=self._target_names(lang)
                )
            ids = {t.entity_id for t in scoped}
            alarms = [a for a in alarms if a.target in ids]
            scope = tr(lang, "scope_on", names=join_list([t.display for t in scoped], lang))

        if date_text := self._slot(intent_obj, "date"):
            day = parse_date(date_text, now)
            self._list_day(intent_obj, response, alarms, day, scope, scoped, now)
            return

        parts: list[str] = []
        if not alarms:
            parts.append(tr(lang, "list_none", scope=scope))
        else:
            count = len(alarms)
            listing = "; ".join(
                f"{idx}. {describe_alarm(a, self.manager.target(a.target), now, language=lang)}"
                for idx, a in enumerate(alarms, start=1)
            )
            parts.append(
                tr(
                    lang,
                    "list_have",
                    count=count,
                    noun=tr(lang, "noun_alarm" if count == 1 else "noun_alarms"),
                    scope=scope,
                    listing=listing,
                )
            )
        ringing = self.manager.active_sessions()
        if ringing:
            parts.append(
                tr(
                    lang,
                    "list_ringing",
                    list=join_list([_describe_session(s, lang) for s in ringing], lang),
                )
            )
        response.async_set_speech(" ".join(parts))
        response.async_set_speech_slots(
            {
                "count": len(alarms),
                "alarms": [_alarm_summary(a, now, lang) for a in alarms],
                "ringing": [s.to_dict() for s in ringing],
            }
        )

    def _list_day(
        self,
        intent_obj: intent.Intent,
        response: intent.IntentResponse,
        alarms: list[Alarm],
        day: date,
        scope: str,
        scoped: list[Target],
        now: datetime,
    ) -> None:
        """Answer 'what rings on <day>' with just the times, grouped by satellite."""
        lang = self._lang(intent_obj)
        rings: list[tuple[datetime, Alarm, bool]] = []
        for alarm in alarms:
            if not alarm.enabled:
                continue
            at = alarm.occurrence_on(day, now)
            if at is not None:
                rings.append((at, alarm, alarm.skipped_occurrence == at))
        rings.sort(key=lambda ring: (ring[0], ring[1].label.lower()))
        when = format_day(day, now, lang)

        if not rings:
            text = capitalize(tr(lang, "day_none", when=when, scope=scope))
            upcoming = [a for a in alarms if a.next_pending(now) is not None]
            if upcoming:
                nxt = upcoming[0]
                described = describe_alarm(nxt, self.manager.target(nxt.target), now, language=lang)
                text += tr(lang, "day_next", alarm=described)
            response.async_set_speech(text)
            response.async_set_speech_slots({"date": day.isoformat(), "count": 0, "alarms": []})
            return

        # Group by satellite, keeping time order. The satellite is named unless everything
        # is on the one the user is talking to (or the one they asked about).
        groups: dict[str, list[str]] = {}
        for at, alarm, skipped in rings:
            groups.setdefault(alarm.target, []).append(
                describe_briefly(alarm, at, skipped=skipped, language=lang)
            )
        implied = {t.entity_id for t in scoped}
        if (current := self._current_target(intent_obj)) is not None:
            implied.add(current.entity_id)
        name_targets = len(groups) > 1 or not set(groups) <= implied
        segments: list[str] = []
        for entity_id, items in groups.items():
            segment = join_list(items, lang)
            if name_targets:
                target = self.manager.target(entity_id)
                segment = tr(
                    lang,
                    "segment_on",
                    items=segment,
                    target=target.display if target else entity_id,
                )
            segments.append(segment)
        count = len(rings)
        text = capitalize(
            tr(
                lang,
                "day_have",
                when=when,
                count=count,
                noun=tr(lang, "noun_alarm" if count == 1 else "noun_alarms"),
                scope=scope,
                segments="; ".join(segments),
            )
        )
        response.async_set_speech(text)
        response.async_set_speech_slots(
            {
                "date": day.isoformat(),
                "count": count,
                "alarms": [
                    {
                        "alarm_id": alarm.id,
                        "label": alarm.label_in(lang),
                        "kind": alarm.kind,
                        "target": alarm.target,
                        "rings_at": at.isoformat(),
                        "skipped": skipped,
                    }
                    for at, alarm, skipped in rings
                ],
            }
        )


class DeleteAlarmIntent(_VoiceAlarmIntent):
    """Delete alarms."""

    intent_type = INTENT_DELETE
    description = (
        "Delete (cancel, remove) alarms or reminders. " + MATCH_HELP + " Set all=true to delete "
        "every matching alarm, or every alarm when no filter is given. To silence a repeating "
        "alarm for one day use skip next instead. The response lists what was deleted."
    )
    twelve_hour_help = {"time": TIME_FILTER_HELP_TWELVE_HOUR}
    slots = {
        vol.Optional("alarm_id", description=ID_FILTER_HELP): cv.string,
        vol.Optional("name", description=NAME_FILTER_HELP): cv.string,
        vol.Optional("time", description=TIME_FILTER_HELP): cv.string,
        vol.Optional("weekdays", description=WEEKDAYS_FILTER_HELP): vol.Any(cv.string, [cv.string]),
        vol.Optional("date", description=DATE_FILTER_HELP): cv.string,
        vol.Optional("target", description=TARGET_FILTER_HELP): cv.string,
        vol.Optional(
            "all", description="Delete every matching alarm instead of exactly one."
        ): cv.boolean,
    }

    async def _handle(self, intent_obj: intent.Intent, response: intent.IntentResponse) -> None:
        now = dt_util.utcnow()
        lang = self._lang(intent_obj)
        candidates = self._match_alarms(intent_obj)
        if self._slot(intent_obj, "all"):
            if not candidates:
                raise IntentFailed("err_delete_none")
            deleted = [await self.manager.async_delete_alarm(a.id) for a in candidates]
        else:
            if not self._has_filters(intent_obj) and len(candidates) > 1:
                raise IntentFailed(
                    "err_delete_which",
                    count=len(candidates),
                    all=self._describe_all(candidates, lang),
                )
            deleted = [
                await self.manager.async_delete_alarm(
                    self._pick_one(intent_obj, candidates, "verb_delete").id
                )
            ]
        descriptions = [
            describe_alarm(a, self.manager.target(a.target), now, with_next=False, language=lang)
            for a in deleted
        ]
        response.async_set_speech(tr(lang, "deleted", list=join_list(descriptions, lang)))
        response.async_set_speech_slots({"deleted": [a.id for a in deleted]})


class SkipNextIntent(_VoiceAlarmIntent):
    """Skip the next occurrence of a repeating alarm."""

    intent_type = INTENT_SKIP_NEXT
    description = (
        "Skip only the next occurrence of a repeating alarm, e.g. 'skip tomorrow's alarm' or "
        "'don't wake me tomorrow'. Later occurrences stay. " + MATCH_HELP + " Without a name, "
        "time or id it skips every alarm of the next wake-up on the user's satellite (several "
        "alarms a few minutes apart count as one wake-up). Set all=true to skip every matching "
        "alarm, undo=true to reinstate skipped occurrences."
    )
    twelve_hour_help = {"time": TIME_FILTER_HELP_TWELVE_HOUR}
    slots = {
        vol.Optional("alarm_id", description=ID_FILTER_HELP): cv.string,
        vol.Optional("name", description=NAME_FILTER_HELP): cv.string,
        vol.Optional("time", description=TIME_FILTER_HELP): cv.string,
        vol.Optional("weekdays", description=WEEKDAYS_FILTER_HELP): vol.Any(cv.string, [cv.string]),
        vol.Optional(
            "date",
            description="Day of the ring to skip: YYYY-MM-DD, 'today', 'tomorrow' or a weekday "
            "name. Only the alarm's very next ring can be skipped.",
        ): cv.string,
        vol.Optional("target", description=TARGET_FILTER_HELP): cv.string,
        vol.Optional("all", description="Skip (or reinstate) every matching alarm."): cv.boolean,
        vol.Optional(
            "undo", description="Reinstate the skipped occurrence(s) instead."
        ): cv.boolean,
    }

    async def _handle(self, intent_obj: intent.Intent, response: intent.IntentResponse) -> None:
        now = dt_util.utcnow()
        lang = self._lang(intent_obj)
        undo = bool(self._slot(intent_obj, "undo"))
        candidates = [a for a in self._match_alarms(intent_obj) if a.is_recurring]
        if date_text := self._slot(intent_obj, "date"):
            day = parse_date(date_text, now)
            on_day = [a for a in candidates if _next_ring_day(a, now) == day]
            if candidates and not on_day:
                later = join_list(
                    [
                        tr(
                            lang,
                            "rings_next",
                            label=a.label_in(lang),
                            when=format_when(nxt, now, lang),
                        )
                        for a in candidates
                        if (nxt := _next_ring(a, now)) is not None
                    ],
                    lang,
                )
                raise IntentFailed("err_skip_only_next", later=later)
            candidates = on_day
        every = bool(self._slot(intent_obj, "all"))
        if not every and len(candidates) > 1 and not self._names_one(intent_obj):
            # "Don't wake me tomorrow": every alarm of the next wake-up on the user's
            # satellite (or the one asked about), not one picked at random.
            if self._slot(intent_obj, "target"):
                pool = candidates
            else:
                current = self._current_target(intent_obj)
                pool = [a for a in candidates if current and a.target == current.entity_id]
            if len(pool) > 1:
                first = min(_next_ring_day(a, now) for a in pool)
                candidates = [a for a in pool if _next_ring_day(a, now) == first]
                every = True
        if every and len(candidates) > 1:
            await self._skip_many(response, candidates, undo, now, lang)
            return
        alarm = self._pick_one(intent_obj, candidates, "verb_reinstate" if undo else "verb_skip")
        where = self._where(alarm)
        if undo:
            if alarm.skipped_occurrence is None:
                raise IntentFailed("err_no_skipped", label=alarm.label_in(lang), where=where)
            alarm, restored = await self.manager.async_skip_next(alarm.id, undo=True)
            nxt = alarm.next_pending(now)
            text = tr(
                lang,
                "reinstated",
                label=alarm.label_in(lang),
                where=where,
                when=f" {format_when(restored, now, lang)}" if restored else "",
            )
            if nxt:
                text += tr(
                    lang,
                    "rings_next_clause",
                    when=format_when(nxt, now, lang),
                    relative=format_relative(nxt, now, lang),
                )
            response.async_set_speech(text + ".")
            response.async_set_speech_slots(
                {"alarm_id": alarm.id, "next": nxt.isoformat() if nxt else None}
            )
            return
        after = alarm.upcoming_after(now)
        scheduled = alarm.next_scheduled(after)
        if scheduled is not None and alarm.skipped_occurrence == scheduled:
            nxt = alarm.next_pending(now)
            raise IntentFailed(
                "err_already_skipped",
                label=alarm.label_in(lang),
                where=where,
                when=format_when(scheduled, now, lang),
                next=tr(
                    lang,
                    "rings_next_clause",
                    when=format_when(nxt, now, lang),
                    relative=format_relative(nxt, now, lang),
                )
                if nxt
                else "",
            )
        alarm, skipped = await self.manager.async_skip_next(alarm.id)
        nxt = alarm.next_pending(now)
        text = tr(
            lang,
            "skipping",
            label=alarm.label_in(lang),
            where=where,
            when=f" {format_when(skipped, now, lang)}" if skipped else "",
        )
        if nxt:
            text += tr(
                lang,
                "rings_next_sentence",
                when=format_when(nxt, now, lang),
                relative=format_relative(nxt, now, lang),
            )
        response.async_set_speech(text + ".")
        response.async_set_speech_slots(
            {
                "alarm_id": alarm.id,
                "skipped": skipped.isoformat() if skipped else None,
                "next": nxt.isoformat() if nxt else None,
            }
        )

    async def _skip_many(
        self,
        response: intent.IntentResponse,
        alarms: list[Alarm],
        undo: bool,
        now: datetime,
        lang: str,
    ) -> None:
        """Skip (or reinstate) several alarms and describe them grouped by day and satellite."""
        if undo:
            alarms = [a for a in alarms if a.skipped_occurrence is not None]
            if not alarms:
                raise IntentFailed("err_none_skipped")
        results = [await self.manager.async_skip_next(a.id, undo=undo) for a in alarms]
        results.sort(key=lambda r: (r[1] is None, r[1] or now, r[0].label.lower()))
        groups: dict[tuple[date, str], list[str]] = {}
        for alarm, at in results:
            if at is None:
                continue
            key = (dt_util.as_local(at).date(), alarm.target)
            groups.setdefault(key, []).append(describe_briefly(alarm, at, language=lang))
        segments: list[str] = []
        for (day, entity_id), items in groups.items():
            target = self.manager.target(entity_id)
            segments.append(
                tr(
                    lang,
                    "skip_segment",
                    items=join_list(items, lang),
                    where=target.display if target else entity_id,
                    day=format_day(day, now, lang),
                )
            )
        text = tr(
            lang,
            "reinstate_many" if undo else "skip_many",
            count=len(results),
            segments="; ".join(segments),
        )
        nexts = [nxt for alarm, _ in results if (nxt := alarm.next_pending(now)) is not None]
        if nexts:
            nxt = min(nexts)
            text += tr(
                lang,
                "next_ring",
                when=format_when(nxt, now, lang),
                relative=format_relative(nxt, now, lang),
            )
        response.async_set_speech(text)
        response.async_set_speech_slots(
            {
                "alarm_ids": [alarm.id for alarm, _ in results],
                "skipped": [at.isoformat() for _, at in results if at is not None],
                "next": min(nexts).isoformat() if nexts else None,
            }
        )


class UpdateAlarmIntent(_VoiceAlarmIntent):
    """Change an alarm."""

    intent_type = INTENT_UPDATE
    description = (
        "Change an existing alarm or reminder: move it to a new time, date or weekdays, rename it, "
        "move it to another satellite, change its message, or enable/disable it. "
        + MATCH_HELP
        + " Set all=true to change every matching alarm, or every alarm when no filter is "
        "given (e.g. 'disable all my alarms'). The response says exactly what changed."
    )
    twelve_hour_help = {
        "time": TIME_FILTER_HELP_TWELVE_HOUR,
        "new_time": NEW_TIME_HELP_TWELVE_HOUR,
    }
    slots = {
        vol.Optional("alarm_id", description=ID_FILTER_HELP): cv.string,
        vol.Optional("name", description="Current name (to find the alarm)."): cv.string,
        vol.Optional("time", description="Current time (to find the alarm), HH:MM."): cv.string,
        vol.Optional("weekdays", description="Current weekdays (to find the alarm)."): vol.Any(
            cv.string, [cv.string]
        ),
        vol.Optional("date", description=DATE_FILTER_HELP): cv.string,
        vol.Optional("target", description="Current satellite (to find the alarm)."): cv.string,
        vol.Optional(
            "all", description="Change every matching alarm instead of exactly one."
        ): cv.boolean,
        vol.Optional("new_time", description="New time, 24-hour HH:MM."): cv.string,
        vol.Optional(
            "new_date",
            description="New date for a one-time alarm (YYYY-MM-DD, today, tomorrow, weekday).",
        ): cv.string,
        vol.Optional(
            "new_weekdays", description="New repeat days; 'none' makes it one-time."
        ): vol.Any(cv.string, [cv.string]),
        vol.Optional("new_name", description="New label."): cv.string,
        vol.Optional("new_message", description="New reminder text."): cv.string,
        vol.Optional("new_target", description="Satellite to move the alarm to."): cv.string,
        vol.Optional(
            "enabled", description="true to enable, false to disable (pause) the alarm."
        ): cv.boolean,
        vol.Optional("duration_minutes", description="New ring duration in minutes."): vol.Coerce(
            int
        ),
    }

    async def _handle(self, intent_obj: intent.Intent, response: intent.IntentResponse) -> None:
        now = dt_util.utcnow()
        lang = self._lang(intent_obj)
        candidates = self._match_alarms(intent_obj)
        if self._slot(intent_obj, "all"):
            if not candidates:
                raise IntentFailed("err_update_none")
            alarms = candidates
        else:
            alarms = [self._pick_one(intent_obj, candidates, "verb_change")]
        changes: dict[str, Any] = {}
        described: list[str] = []
        new_halves = None
        if new_time := self._slot(intent_obj, "new_time"):
            changes["time"] = parse_time(new_time)
            new_halves = self._said_halves(new_time)
            described.append("")  # the time, once it is known for each alarm
        if (new_weekdays := self._slot(intent_obj, "new_weekdays")) is not None:
            if isinstance(new_weekdays, str) and new_weekdays.lower() in _ONCE_WORDS:
                changes["weekdays"] = []
                described.append(tr(lang, "change_once"))
            else:
                changes["weekdays"] = parse_weekdays(new_weekdays)
                described.append(
                    tr(lang, "change_repeat", days=format_days(changes["weekdays"], lang))
                )
        if new_date := self._slot(intent_obj, "new_date"):
            changes["date"] = parse_date(new_date, now)
            described.append(tr(lang, "change_date", date=changes["date"].isoformat()))
        if new_name := self._slot(intent_obj, "new_name"):
            changes["name"] = new_name
            described.append(tr(lang, "change_name", name=new_name))
        if new_message := self._slot(intent_obj, "new_message"):
            changes["message"] = new_message
            described.append(tr(lang, "change_message", message=new_message))
        if new_target := self._slot(intent_obj, "new_target"):
            target = self._resolve_target(intent_obj, new_target)
            changes["target"] = target.entity_id
            described.append(tr(lang, "change_target", target=target.display))
        if (enabled := self._slot(intent_obj, "enabled")) is not None:
            changes["enabled"] = bool(enabled)
            described.append(tr(lang, "change_enabled" if enabled else "change_disabled"))
        if duration_minutes := self._slot(intent_obj, "duration_minutes"):
            changes["duration"] = parse_minutes(duration_minutes) * 60
            described.append(
                tr(lang, "change_duration", duration=format_duration(changes["duration"], lang))
            )
        if not changes:
            raise IntentFailed("err_nothing_to_change")
        updates: list[tuple[str, dict[str, Any]]] = []
        for alarm in alarms:
            alarm_changes = dict(changes)
            # A new date turns a repeating alarm into a one-time one unless days were given too.
            if "date" in alarm_changes and "weekdays" not in alarm_changes and alarm.is_recurring:
                alarm_changes["weekdays"] = []
            # 'Move it to 8' moves a one-time alarm to whichever 8 comes next, as when it is set.
            if (
                new_halves
                and "date" not in alarm_changes
                and not alarm_changes.get("weekdays", alarm.weekdays)
            ):
                alarm_changes["time"] = sooner_half_day(new_halves[0], now)
            updates.append((alarm.id, alarm_changes))
        if "time" in changes:
            # Alarms can end up at different times; 'às' keeps one spoken time from the next.
            times = sorted({c["time"] for _, c in updates})
            described[0] = tr(
                lang,
                "change_time",
                time=join_list([format_clock(t, lang, "at") for t in times], lang),
            )
        # All or nothing: one invalid change must not leave the others half done.
        updated = await self.manager.async_update_alarms(updates)
        descriptions = [
            describe_alarm(a, self.manager.target(a.target), now, language=lang) for a in updated
        ]
        if len(updated) == 1:
            text = tr(
                lang, "changed_one", changes=join_list(described, lang), alarm=descriptions[0]
            )
        else:
            text = tr(
                lang,
                "changed_many",
                changes=join_list(described, lang),
                count=len(updated),
                alarms="; ".join(descriptions),
            )
        response.async_set_speech(text)
        nexts = [nxt for a in updated if (nxt := a.next_pending(now)) is not None]
        response.async_set_speech_slots(
            {
                "alarm_id": updated[0].id,
                "alarm_ids": [a.id for a in updated],
                "next": min(nexts).isoformat() if nexts else None,
            }
        )


class DismissIntent(_VoiceAlarmIntent):
    """Stop a ringing alarm."""

    intent_type = INTENT_DISMISS
    description = (
        "Stop (dismiss, silence) an alarm or reminder that is ringing right now, optionally "
        "snoozing it. Use for 'stop', 'dismiss the alarm', 'snooze 10 minutes'. Defaults to the "
        "satellite the user is talking to, otherwise whatever is ringing."
    )
    slots = {
        vol.Optional("target", description="Satellite whose alarm to stop (name/area)."): cv.string,
        vol.Optional(
            "snooze_minutes",
            description="If given, the alarm rings again after this many minutes.",
        ): vol.Coerce(int),
    }

    def _raise_if_just_stopped(
        self, lang: str, now: datetime, entity_id: str | None = None
    ) -> None:
        """Say what stopped recently (on ``entity_id``, or anywhere), if anything did.

        Answered here, not handed on: it just stopped, and the LLM might take "stop the
        alarm" as disabling the alarm the user only wanted silenced.
        """
        recent = [
            s
            for s in self.manager.recently_finished(timedelta(seconds=RECENTLY_DISMISSED_SECONDS))
            if entity_id is None or s.target.entity_id == entity_id
        ]
        if not recent:
            return
        last = recent[-1]
        assert last.finished_at is not None
        ago = int((now - last.finished_at).total_seconds())
        how_key = {
            "device": "how_device",
            "user": "how_user",
            "snooze": "how_snooze",
        }.get(last.dismissed_by or "", "how_other")
        raise IntentFailed(
            "err_nothing_ringing_recent",
            kind=tr(lang, f"The_{last.kind}"),
            label=" & ".join(a.label_in(lang) for a in last.alarms) or last.label,
            target=last.target.display,
            how=tr(lang, how_key, ago=ago),
        )

    async def _handle(self, intent_obj: intent.Intent, response: intent.IntentResponse) -> None:
        now = dt_util.utcnow()
        lang = self._lang(intent_obj)
        target_query = self._slot(intent_obj, "target")
        snooze = self._slot(intent_obj, "snooze_minutes")
        sessions: list[RingSession] = []
        if target_query:
            target = self._resolve_target(intent_obj, target_query)
            session = self.manager.session_for_target(target.entity_id)
            sessions = [session] if session else []
            wanted: Target | None = target
        else:
            wanted = self._current_target(intent_obj)
            if wanted and (session := self.manager.session_for_target(wanted.entity_id)):
                sessions = [session]
            else:
                sessions = self.manager.active_sessions()
        if not sessions and snooze:
            sessions = self._stopped_on_device(wanted)
        if not sessions:
            self._raise_if_just_stopped(lang, now, target.entity_id if target_query else None)
            if target_query:
                raise NothingRinging("err_nothing_ringing_on", target=target.display)
            raise NothingRinging("err_nothing_ringing")

        if snooze:
            snooze = parse_minutes(snooze)
            created = [await self.manager.async_snooze(s, snooze) for s in sessions]
            parts = []
            for session, alarm in zip(sessions, created, strict=True):
                nxt = alarm.next_pending(dt_util.utcnow())
                when = (
                    tr(
                        lang,
                        "snooze_at",
                        time=format_clock(dt_util.as_local(nxt).time(), lang, "at"),
                        relative=format_relative(nxt, now, lang),
                    )
                    if nxt
                    else ""
                )
                parts.append(
                    tr(lang, "snooze_item", session=_describe_session(session, lang), when=when)
                )
            response.async_set_speech(tr(lang, "snoozed", list=join_list(parts, lang)))
            response.async_set_speech_slots({"snoozed": [a.id for a in created]})
            return

        await self.manager.async_dismiss_sessions(sessions)
        response.async_set_speech(
            tr(
                lang,
                "stopped",
                list=join_list([_describe_session(s, lang) for s in sessions], lang),
            )
        )
        response.async_set_speech_slots({"stopped": [s.target.entity_id for s in sessions]})

    def _stopped_on_device(self, target: Target | None) -> list[RingSession]:
        """The ring that the wake word of this very request stopped on the device.

        "<wake word>, snooze" first stops the ring on the satellite, which dismisses it
        unless the device stop pause is set; the snooze still means that ring.
        """
        recent = self.manager.recently_finished(timedelta(seconds=SNOOZE_AFTER_DEVICE_STOP_SECONDS))
        stopped = [
            session
            for session in recent
            if session.dismissed_by == "device"
            and (target is None or session.target.entity_id == target.entity_id)
        ]
        return stopped[-1:]


_ONCE_WORDS = (
    "none",
    "never",
    "once",
    "one-time",
    "one time",
    "nie",
    "einmal",
    "einmalig",
    "nunca",
    "uma vez",
    "uma vez só",
    "só uma vez",
)


def _repeats(alarm: Alarm, lang: str) -> str:
    return format_days(alarm.weekdays, lang) if alarm.is_recurring else tr(lang, "repeats_once")


def _describe_session(session: RingSession, lang: str) -> str:
    return tr(
        lang,
        "session",
        kind=tr(lang, f"the_{session.kind}"),
        label=" & ".join(a.label_in(lang) for a in session.alarms) or session.label,
        target=session.target.display,
        state=tr(lang, "paused") if session.state == STATE_PAUSED else "",
    )


def _alarm_summary(alarm: Alarm, now: datetime, lang: str) -> dict[str, Any]:
    """Compact alarm record for tool responses (the LLM sees speech slots too)."""
    nxt = alarm.next_pending(now)
    return {
        "alarm_id": alarm.id,
        "label": alarm.label_in(lang),
        "kind": alarm.kind,
        "target": alarm.target,
        "time": alarm.time.strftime("%H:%M"),
        "repeats": _repeats(alarm, lang),
        "date": alarm.date.isoformat() if alarm.date else None,
        "next": nxt.isoformat() if nxt else None,
        "enabled": alarm.enabled,
    }


def _next_ring(alarm: Alarm, now: datetime) -> datetime | None:
    """The alarm's very next scheduled ring, skipped or not."""
    return alarm.next_scheduled(alarm.upcoming_after(now))


def _next_ring_day(alarm: Alarm, now: datetime) -> date:
    """Local date of the very next ring (far future if there is none)."""
    nxt = _next_ring(alarm, now)
    return dt_util.as_local(nxt).date() if nxt is not None else date.max


@callback
def async_register_intents(hass: HomeAssistant, manager: AlarmManager) -> None:
    """Register all intents."""
    for handler_cls in (
        SetAlarmIntent,
        ListAlarmsIntent,
        DeleteAlarmIntent,
        SkipNextIntent,
        UpdateAlarmIntent,
        DismissIntent,
    ):
        intent.async_register(hass, handler_cls(manager))
    _LOGGER.debug("Registered %s intents for %s", len(INTENT_TYPES), DOMAIN)


@callback
def async_unregister_intents(hass: HomeAssistant) -> None:
    """Remove all intents."""
    for intent_type in INTENT_TYPES:
        intent.async_remove(hass, intent_type)
