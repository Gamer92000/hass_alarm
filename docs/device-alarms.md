# Alarms kept on the satellite: the device protocol, version 1

This is the specification of how Voice Alarms hands a voice satellite its alarms, so that the
satellite stores them and rings each one on its own clock, and an alarm rings even when Home
Assistant or the network is down at alarm time. Voice Alarms owns this protocol; devices
implement it.

* **Version:** 1.
* **Reference device implementation:** the ESPHome external component
  [esphome-voice-alarms](https://github.com/Nt-f/esphome-voice-alarms)
  (`components/voice_alarms`, with Home Assistant Voice PE's firmware as an example). hassmic
  (Amazon Echos) implements it too.
* **Home Assistant side:** `custom_components/voice_alarms/device.py`, switched on by the option
  *Satellites that can keep alarms ring them themselves* (off by default).

It is written at the level of the ESPHome native API, so that a device that is not built with
ESPHome but speaks that API can implement it too.

The key words MUST, MUST NOT, SHOULD and MAY are used as in RFC 2119.

## 1. Discovery

The device exposes a **text sensor** named "Voice Alarms" (object id `voice_alarms`). Its state
is a JSON object, at most 255 bytes:

```json
{"v":1,"rev":17,"count":3,"ringing":null,"next":"2026-12-01T06:30","clock":true,"error":null}
```

| Field | Meaning |
| --- | --- |
| `v` | Protocol version, `1`. Its presence with `"v":1` means: this device can hold alarms. |
| `rev` | The revision of the last sync the device applied, `0` if none yet. |
| `count` | Number of alarms held (enabled or not). |
| `ringing` | Id of the alarm ringing now (the first one, if several ring together), else `null`. |
| `next` | Next ring time held, device local time `YYYY-MM-DDTHH:MM` (a snooze counts), else `null`. `null` also while the clock is not set. |
| `clock` | `true` once the device's clock is set (time synchronised). |
| `error` | Why the last sync was refused (short text), `null` after a sync that was applied. Also set when the device could not write the list to flash: then the list is held and rings, but a restart loses it (Home Assistant sends it again). |

The sensor is updated on every change. It is the one source of truth Home Assistant can always
read (it needs no permission on the device).

A device MUST NOT be treated as holding alarms when the sensor is missing, or its `v` is not `1`.

**How Voice Alarms finds it.** For each assist satellite it looks at the satellite's device in
the registries:

* the text sensor is the device's `sensor` entity of the `esphome` platform whose unique id ends
  in ESPHome's form for it: `-text_sensor-voice_alarms` (unique id version 1, by object id) or
  `-text_sensor-Voice Alarms` / `/text_sensor/Voice Alarms` (versions 2 and 3, by name);
* the actions are named after the node name that the satellite's ESPHome config entry keeps
  (`device_name`, hyphens as underscores, as ESPHome registers them):
  `esphome.<node>_voice_alarms_sync` must exist.

It looks again whenever entities or `esphome` actions appear or disappear (a device that
connects, is reflashed or removed). ESPHome registers a device's actions only once it has
connected: a device that held alarms before and is not connected yet (after a restart of Home
Assistant) still counts as holding them, by what Voice Alarms remembered of it.

## 2. Sync

### 2.1 The actions

The device offers user-defined native API actions (ESPHome "services"):

| Name | Arguments, in this order |
| --- | --- |
| `voice_alarms_sync` | `revision` (INT, 32-bit signed), `alarms` (STRING) |
| `voice_alarms_dismiss` | none |
| `voice_alarms_snooze` | none |

In Home Assistant these are `esphome.<node name>_voice_alarms_sync` and so on. The action keys
are ESPHome's (FNV-1 hash of the name), as for every user-defined action.

### 2.2 The list

`alarms` is a JSON document of at most **8192 bytes**:

```json
{"v":1,"alarms":[
  {"id":"a1b2c3","time":"06:30","days":[0,1,2,3,4],"enabled":true,"skip_next":false,
   "label":"Work","duration_s":300,"ramp_s":30,"ramp_start":0.1,"volume":null,"snooze_s":540},
  {"id":"d4e5f6","time":"09:00","date":"2026-12-06","label":"Saturday"}
]}
```

`v` MUST be `1`. `alarms` holds at most **32** alarms. Each alarm:

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `id` | string, 1–32 of `A-Z a-z 0-9 _ -` | required | Unique within the list. The device keys its own state (what rang, a snooze, a consumed skip) by it. |
| `time` | string `HH:MM`, 00:00–23:59 | required | Device local wall-clock time. |
| `days` | array of distinct integers 0–6, 0 = Monday | `[]` | Weekdays it repeats on. Empty: a once alarm. |
| `date` | string `YYYY-MM-DD` | none | Once alarms: the day it rings. Without it, the next time `time` comes after the alarm reached the device. Ignored when `days` is not empty. |
| `enabled` | bool | `true` | |
| `skip_next` | bool | `false` | Repeating alarms: skip the next occurrence only (2.5). Ignored for once alarms. |
| `label` | string, at most 64 bytes UTF-8 | `""` | For the device's own display and its triggers. |
| `duration_s` | integer 10–3600 | `300` | How long it rings before it stops by itself. |
| `ramp_s` | integer 0–300 | `30` | Time from `ramp_start` to full loudness. |
| `ramp_start` | number 0.0–1.0 | `0.1` | Loudness at the start of the ramp, as a fraction (amplitude) of the full loudness. 0.0 means the quietest the device can play. The shape of the ramp is the device's (Voice PE: linear in dB). |
| `volume` | `null` or number 0.0–1.0 | `null` | The device's volume while it rings (restored after). `null`: the volume it has. |
| `snooze_s` | integer 60–3600 | `540` | Snooze length. |

Unknown fields inside an alarm are ignored (so that later additions do not break older
devices); unknown top-level fields too. Integers are JSON numbers without a fraction or
exponent; numbers may have them. Strings are JSON strings with the usual escapes, `\u` escapes
included (a lone surrogate is invalid).

**What Voice Alarms sends.** The satellite's alarms of kind *alarm* (never reminders: they are
spoken by Home Assistant, which the device cannot do on its own), once alarms that rang and wait
for the end of their ring first, then by next ring, disabled ones last; as many as fit into 32
alarms and 8192 bytes. Those that do not fit are rung by Home Assistant as usual (a warning is
logged). Each alarm is mapped from the integration's alarm and options:

| Field | From |
| --- | --- |
| `id` | The alarm's id (12 hex digits). |
| `time`, `days`, `date` | The alarm's time, weekdays, and for a one-time alarm its date (always sent). |
| `enabled` | The alarm's switch. |
| `skip_next` | The skipped occurrence (2.5). |
| `label` | The alarm's name, else "Alarm 07:00" in the instance language; cut to 64 bytes. |
| `duration_s` | The alarm's ring duration, else the option *Ring duration*; brought into 10–3600. |
| `ramp_s`, `ramp_start` | The options *Volume ramp-up time* and *Start level of the volume ramp*. The *ramp curve* does not travel: the device uses its own shape. |
| `volume` | The option *Satellite volume while ringing*, else `null`. |
| `snooze_s` | 540 (9 minutes, the default of Voice Alarms' snooze). |

A custom alarm sound does not travel either: the device rings its own sound.

### 2.3 What the device does with it

* **Whole-list replace.** The list replaces everything the device held. An alarm missing from
  it is deleted; if it was ringing (or snoozed), the ring stops (`dismissed`) and the snooze is
  dropped. The same holds for an alarm the list disables or reschedules (another `time`,
  `days` or `date`).
* **Validation first.** Anything invalid (bad JSON, a field out of range or of the wrong type,
  a duplicate id, more than 32 alarms, more than 8192 bytes, `v` not 1) refuses the **whole**
  sync: nothing changes, the sensor's `error` says why, and a `refused` event is sent.
* **Revisions.** A sync whose `revision` is lower than the applied one is stale and ignored
  (nothing changes, no event). An equal one is applied again, harmlessly (2.4). A negative
  revision is refused.
* **Idempotent.** Home Assistant sends the list at every change and on every reconnect.
  Applying the same list again changes nothing: for an alarm whose `id`, `time`, `days` and
  `date` are unchanged the device keeps its state (which occurrence rang last, a running
  snooze, a consumed skip, the day it resolved for a once alarm without a date). An alarm whose
  `time`, `days` or `date` changed starts afresh: its next occurrence is the first one after
  the sync.
* **Persistence.** The list, the revision and the per-alarm state are stored in flash and
  survive a restart. Data that does not read back (another layout, a bad checksum) gives an
  empty list and revision 0.
* After a sync that was applied the device sends a `synced` event and updates the sensor.

### 2.4 Once alarms

A once alarm rings at most once. After it rang (whether dismissed or stopped by its time) it
is inert: the device keeps it in the list (it is Home Assistant's to delete) but it does not
ring again, also when the same alarm is sent again. Sending it with another `time`, `date` or
`days` arms it anew. Home Assistant SHOULD always send `date` for once alarms (Voice Alarms
does): an alarm without `date` is resolved to a day when it first reaches the device (or when
the clock is first set), and that day is kept for as long as the alarm is sent unchanged.

### 2.5 skip_next

`skip_next` is a level the device acts on once: while it is `true` the next occurrence of a
repeating alarm does not ring, and after that occurrence the skip counts as used, also when
the same list is sent again with `skip_next` still `true`. The skip is armed again only after
a sync with `skip_next` `false` (or a changed `time`, `days` or `date`). Home Assistant MUST
therefore send `skip_next: false` once the skipped occurrence has passed, and before it asks
for the next skip. A skipped occurrence sends no event.

The device uses the skip on the first occurrence it has not noticed yet. While its clock is set
that is the next one; without a clock it may be one that has passed, which it will only notice
(and ring, within the 10 minutes of 3.1, or report missed) once its clock is set.

**What Voice Alarms does.** It remembers until when the device's clock was known to be set, takes
the alarm's first occurrence after that, and sends `true` only if that occurrence is not to ring:
because it was skipped, or because Home Assistant rang it while the device's clock was not set
(see 5). If that
occurrence is more than 11 minutes old, the last one within them counts, as only that one could
still ring. Otherwise it sends `false`, and a skip of a later occurrence waits until the device's
clock is set. So with the clock set, `true` is sent from the request until a minute after the
skipped occurrence (the clocks may differ); without a clock, until 11 minutes after it. When the
sensor's `clock` changes, the list is checked again at once. A skip that follows another one goes
out as a sync with `false` followed by one with `true`.

## 3. Ringing

* At an occurrence's local time, if the alarm is enabled and the occurrence is not skipped, the
  device rings for `duration_s`, its loudness ramping from `ramp_start` to full (at `volume`
  where set, else the current volume) over `ramp_s`.
* **Snooze** (on the device, e.g. a short press of the button; or `voice_alarms_snooze`): the
  ring stops and the alarm rings again `snooze_s` later, again for `duration_s` with the ramp.
* **Dismiss** (on the device, e.g. a long press or the stop word; or `voice_alarms_dismiss`):
  the ring stops. A ring that reaches `duration_s` stops as well (reported as `dismissed`,
  reason `timeout`).
* Alarms that come due while one rings join that ring: one sound, each alarm reported as
  `ringing`, one snooze or dismiss for all of them.
* An alarm removed or disabled by a sync while it rings stops ringing.

A stop on the device is final for that ring: Voice Alarms' option *Resume ringing after device
stop* does not apply to alarms a satellite rings itself.

### 3.1 The clock

* Times are device local wall-clock times, by the device's time zone (ESPHome: its `time`
  component, `homeassistant` or `sntp` with its `timezone`).
* A local time that does not exist on a day (the spring-forward gap) rings at the first valid
  minute after it. A local time that exists twice (the fall-back overlap) rings once, at its
  first instance.
* **Grace.** An occurrence the device notices late, because its clock was not set at that time
  (after a power cut, before a time source answered), because the device was off, or because
  the clock jumped forward, still rings if it is no more than **10 minutes** old when the
  device notices it. An older one is reported `missed` (once per alarm and check, however
  many occurrences were missed) and does not ring.
* A clock that jumps backwards does not make an occurrence ring twice.
* While the clock is not set nothing rings.

## 4. Reports

* The **text sensor** of section 1, always.
* An **event entity** "Voice Alarms event" (object id `voice_alarms_event`) with the event
  types `synced`, `refused`, `ringing`, `snoozed`, `dismissed`, `missed`. Event entities carry
  no data: which alarm is in the sensor (`ringing`) or in the Home Assistant event below.
* A **Home Assistant event** `esphome.voice_alarms` with data (all values strings, as the
  native API sends them; ESPHome adds `device_id`):

  | Key | Value |
  | --- | --- |
  | `type` | one of the event types above |
  | `id` | the alarm's id (empty for `synced` and `refused`) |
  | `rev` | the applied revision (for `refused`: the refused one) |
  | `at` | device local time of the event, ISO 8601 with offset (`2026-12-01T06:30:02+01:00`), empty while the clock is not set |
  | `reason` | `dismissed`: `dismissed` or `timeout`; `refused`: the reason (as in the sensor's `error`); else empty |

  The device can only send it where Home Assistant lets it perform actions (ESPHome: the
  device option "Allow the device to perform Home Assistant actions"). It is a convenience;
  the text sensor is the source that is always there, and Voice Alarms works from the sensor
  alone.

## 5. Rules for the Home Assistant side, and how Voice Alarms follows them

1. **Held.** An alarm is held by the device once the device's sensor shows `rev` >= the
   revision of a sync that contained it as it is now. From then on the device rings it and Home
   Assistant MUST NOT also announce it on that satellite. Until then (the device unreachable,
   an older firmware, a refusal) Home Assistant rings it the usual way. The exception is a
   device that is connected and reports `clock` `false`: it rings nothing, so Home Assistant
   SHOULD ring what comes due, and then MUST keep the device from ringing the same occurrence
   when its clock is set within the grace of 3.1 (`skip_next` for a repeating alarm, a list
   without it for a once alarm).
   *Voice Alarms* remembers, per device, the first revision that carried each alarm with its
   current `time`, `days`, `date` and `enabled`, when it was sent, and the last revision the
   device reported. An alarm changed since (the device offline, or the call failed) is not held,
   nor is an occurrence from before the device got the alarm, nor one whose skip was undone
   without the device knowing, nor any alarm of an unreachable device whose clock has not been
   set since it got the alarm. A held alarm is not announced, not
   waited for while the satellite is offline, and not reported as missed by Home Assistant: the
   device rings it, or reports it missed.
2. **Revisions** MUST increase with every change of the list and survive a restart of Home
   Assistant. A device ignores lower ones, so a counter that starts again at 1 (a reinstall)
   would never reach it again.
   *Voice Alarms* uses seconds since 2026-01-01T00:00Z (a signed 32-bit integer until 2094),
   at least one more than the last revision it sent to that device and than the revision the
   device reports, and stores the last one it sent.
3. **Send** the whole list of the satellite's alarms (never reminders) at every change, at
   every (re)connect of the device, and when the sensor's `rev` is lower than the last revision
   sent.
   *Voice Alarms* also sends it at its start, and when the device reports a revision above the
   last one sent (synced by an earlier install). A list that did not change is not sent again.
   A refusal is logged and not retried until something changes, so that a list the device
   refuses is not sent over and over; the device's alarms are then rung by Home Assistant. A
   sync whose call failed is tried again when the list changes or the device reconnects, and
   while the device stays connected after 30 seconds, then at growing intervals up to an hour.
   Nothing is sent to a device whose sensor is unavailable (it gets its list when it is back).
4. **Once alarms**: send `date`. A once alarm that rang is inert on the device (2.4), so it may
   stay in the list. Remove it only once its ring is over: after the device reported it
   `dismissed` (any reason) or `missed`, or when the sensor's `ringing` no longer names it and
   `next` is not its snooze. Removing it while it rings or is snoozed stops it (2.3).
   *Voice Alarms* removes a one-time alarm when it rings, as usual, except for one a satellite
   rang itself: that one stays until the device's event, or until the sensor (with the clock
   set for at least a minute, and a minute after the alarm's time) names no ring of it and shows no next ring
   within the snooze length; after a day without either it goes anyway.
5. **skip_next**: see 2.5.
6. **Time zone**: the device rings by its own clock and zone. Home Assistant SHOULD give the
   device its zone (ESPHome: `time: platform: homeassistant`), so both agree on "06:30".
7. **Dismiss and snooze from Home Assistant** (the satellite's Dismiss button, a voice "stop",
   "snooze for 5 minutes") go to `voice_alarms_dismiss` / `voice_alarms_snooze` while the
   sensor's `ringing` is not `null`. The device snoozes for the ringing alarm's own `snooze_s`;
   a snooze of another length is a sync with a once alarm at that time plus a dismiss.
   *Voice Alarms* shows a ring on the satellite as ringing on its *Ringing* binary sensor
   (origin `device`) and acts on it with the *Dismiss* button, the `dismiss` and `snooze`
   services and the voice intents. A snooze of 9 minutes is the device's; any other length
   dismisses the ring and adds a one-time alarm, which the satellite gets in its list.

## 6. Versioning

Additions that an older device may safely ignore (a new optional field) keep `v` 1. Anything
else is a new `v`; a device refuses lists of a `v` it does not know (`refused`), and reports
its own in the sensor.
