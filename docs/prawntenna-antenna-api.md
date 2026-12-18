# prawntenna feature request: antenna hardware per dongle

Instructions for the AI working on **prawntenna**. prawnceiver is already
prepared to poll this (since 2026-11-24, `noaa_receiver/sdr/radio.py`
`_manager_dongle_antenna`); until prawntenna serves the endpoints below,
prawnceiver treats 404 as "not configured" and shows nothing — no errors.

## What to implement

Two **separate** GET endpoints on the manager API (default port 8080),
so each can be deployed independently:

```
GET /antenna_form?d=<dongle id>    -> 200 {"success": true, "antenna_form": "v-dipole"}
GET /antenna_tuned?d=<dongle id>   -> 200 {"success": true, "tuned_mhz": 127.0}
```

- `d` is the manager's dongle id (the USB serial, e.g. `00000002`), as
  listed in `/dongles.json`.
- `antenna_form`: free-form string describing the antenna type
  ("v-dipole", "moxon", "discone", ...). `null` when unset.
- `tuned_mhz`: float, the frequency in MHz the antenna is cut/tuned for.
  `null` when unset.
- Unknown dongle id, or a value that is not configured:
  `200 {"success": false, "message": "..."}` (prawnceiver only reads the
  value when `success` is true; a 404 is also fine and means "older
  prawntenna").

## Where the data comes from

Antenna form and tuned frequency are **operator-entered hardware facts**,
not derivable from the dongle. Suggested storage: a small per-host JSON
config (e.g. `antenna.json`) mapping dongle id → `{antenna_form,
tuned_mhz}`, plus manager endpoints to set them, e.g.:

```
GET /antenna_set?d=<id>&form=v-dipole&tuned_mhz=127.0   -> {"success": true}
```

(prawnceiver does not call `/antenna_set`; humans/other tools do.)

## Current hardware (seed the config with this, host 192.168.3.146)

| dongle id (serial) | rtl_tcp port | antenna_form | tuned_mhz |
|---|---|---|---|
| 00000002 | 1234 | `v-dipole` | 127.0 |
| 00000001 | 1235 | `moxon` | 1090.0 |

## Contract summary for the client (prawnceiver)

- Poll at dongle registration and again when a capture thread connects
  (manager may have come up later).
- Never raise on missing endpoints/manager; missing values are `null`
  in prawnceiver's `/dongles.json` (`antenna_form`, `antenna_tuned_mhz`).
- Values are memory-only on the prawnceiver side — re-polled on every
  (re)registration, so prawntenna may change them at runtime.
