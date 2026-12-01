# OpenGate Cloud System

**Architecture:** Webhook-driven, Redis-based, single-phone executor
**Updated:** 2026-12-01

## 1. Overview

OpenGate is designed for low-frequency gate opening (original design target: 5–10 openings per week). The system prioritizes operational reliability, simplicity, low communication overhead and automatic recovery rather than throughput.

Core components:

- Flutter mobile client and optional Python CLI (`SendOpenCommand.py`).
- Python Flask server on Railway, served by Gunicorn.
- Redis for tasks, locking, results and audit logs.
- Android phone running MacroDroid.
- MacroDroid cloud Webhook for waking the phone on demand.
- Gate execution by phone call or PalGate user-interface automation.
- Pushbullet for server timeout notifications to the administrator.

The server owns authorization, task state and cleanup. The phone reads tasks, executes physical actions and reports its result. The client waits for the result.

## 2. Architecture and operating modes

```text
Flutter / Python client
    | POST /open
    v
Railway Flask + Redis ---- HTTPS GET ----> MacroDroid Webhook
    ^                                          |
    | GET /phone_task                          | open_request
    | POST /confirm                            v
    +---------------------------------- Android / MacroDroid
    |                                          |
    | GET /status                              v
    +-- Client                           Gate (call / PalGate)

Railway ---- Pushbullet timeout alert ----> Administrator
```

### Webhook mode (current production configuration)

`WAKE_MODE=webhook`

The Webhook is a wake-up signal only. It does not carry the gate name, phone number or an authorization to open a gate. The phone must fetch an authorized task from `/phone_task` using `DEVICE_SECRET`.

The server sends the Webhook after the task and lock have been created in Redis. No continuous phone-to-server polling is required in idle state. The client still polls `/status` while waiting for an accepted opening request.

The former two-second idle polling generated up to 43,200 requests per day (1,296,000 per 30 days). In Webhook mode those periodic requests are eliminated. The local Watchdog does not communicate with the server. Reduced battery and network usage are expected; actual savings have not yet been measured.

### Polling mode (manual fallback)

`WAKE_MODE=polling`

The server does not send a Webhook. To use this mode, manually disable the Webhook receiver and its current Watchdog, restore the matching legacy MacroDroid receiver and Watchdog configuration, and verify their variable names and dependencies. The legacy receiver polls `/phone_task` every two seconds.

Changing the Railway environment variable alone does not switch MacroDroid modes. There is no automatic fallback or server-side retry queue. Keep a backup of each matching MacroDroid configuration and the Git revision.

## 3. Normal opening sequence

1. The client obtains its permitted gates using `/allowed_gates`.
2. The user selects a gate. The client sends `POST /open` with its token and gate name.
3. The server validates the user, permissions and opening hours, checks for a previous unread result, acquires an atomic Redis lock and stores the task.
4. The server records the opening request in the audit log and sends the Webhook in Webhook mode.
5. `Receiver webhook` wakes, clears the previous `server_cmd` and fetches the task using the existing action block.
6. If `server_cmd[task] = open`, the receiver sets `open_trigger = True`.
7. The main `אפליקציה railway` macro is triggered and performs the requested phone call or PalGate operation.
8. The phone reports its result through `POST /confirm` using the existing response action block. The exact reporting point depends on the execution branch; a reported success is not independent physical gate-position feedback.
9. The server deletes the task and lock and stores the result for the client.
10. The main macro resets `open_trigger = False` when it finishes. The receiver exits its local wait loop when it observes that reset, or forces a reset after its 15-second limit.
11. The client reads `/status`, consumes the result and re-enables the opening controls. While waiting, it displays `פותח את השער` and prevents repeated requests from that client.

No queue is maintained. A request may be rejected as busy or time out if the phone cannot process it. This is an accepted design trade-off for low-frequency usage. Rapid repeated presses are not a required operating mode.

## 4. MacroDroid configuration

### Receiver webhook

Trigger: Webhook (URL), identifier `open_request`.

Constraint: `open_trigger = False`.

Actions (logical representation):

```text
Clear server_cmd
Run action block: check whether a gate should be opened

IF server_cmd[task] = open
    open_trigger = True
END IF

REPEAT 15 TIMES
    IF open_trigger = False
        BREAK LOOP
    END IF
    WAIT 1 SECOND
END REPEAT

open_trigger = False
```

The wait is local, not HTTP polling. If the main macro finishes normally, the receiver can exit early. If the main macro stops without resetting the flag, the receiver resets it after approximately 15 seconds.

### Main opening macro (`אפליקציה railway`)

Trigger: `open_trigger` changes to `True` (formerly `busy_flag`).

- Extract the gate name and phone number from `server_cmd`.
- Perform the existing gate-specific call or PalGate sequence.
- Report success/failure through the existing confirmation action block.
- Reset `open_trigger = False` on normal completion.

`open_trigger` is a local activation/coordination flag, not a Redis lock. The 15-second receiver limit is based on an observed normal opening duration of about 10 seconds plus reserve. It is not proof that all execution branches have stopped. Prevent overlapping runs of both receiver and opening macro, including operations that exceed 15 seconds. A legacy 15-second minimum-repeat constraint is not a substitute for non-reentrancy; its final setting was not independently verified. Do not add a fixed delay after successful completion merely to enforce the receiver's timeout.

### ReceiverWatchDog (new local recovery macro)

Triggers:

- Device boot.
- Fixed interval: `00:02:00` (every two minutes).

Actions:

```text
IF open_trigger = True
AND main opening macro is NOT running
AND Receiver webhook is NOT running
    Fault_Counter += 1
    open_trigger = False
END IF
```

`Fault_Counter` represents the local MacroDroid integer variable `מספר תקלות` (fault count). It counts Watchdog recovery events, not all opening failures.

The Watchdog does not restart the receiver, fetch a task or open a gate. It only releases an orphaned local flag. It does not make HTTP requests. The old heartbeat-style receiver Watchdog is replaced by this configuration.

Do not force `open_trigger = True` for testing while the main opening macro is enabled: it is an actual execution trigger.

## 5. Railway environment variables

| Variable | Purpose |
|---|---|
| `DEVICE_SECRET` | Authenticates the Android executor |
| `REDIS_URL` | Redis connection string |
| `USERS_JSON` | User tokens and gate permissions |
| `PUSHBULLET_API_KEY` | Optional administrator timeout notifications |
| `WAKE_MODE` | `webhook` in production; `polling` for manual fallback (code default) |
| `WEBHOOK_URL` | Complete secret HTTPS MacroDroid URL including `open_request` |

In Webhook mode the server validates that `WEBHOOK_URL` has an HTTPS scheme and hostname. Unsupported wake modes cause startup failure.

The outbound Webhook uses HTTP GET, connect timeout 1 second, read timeout 2 seconds, and no redirects. HTTP 2xx is logged as accepted. This means the Webhook service accepted the request, not necessarily that the phone executed it. A failed Webhook is logged and the task remains pending for normal timeout handling; there is no automatic resend.

Expected Railway logs:

```text
OpenGate wake mode: webhook
Webhook accepted (HTTP 200)
```

## 6. Timing and recovery

| Parameter | Value | Purpose |
|---|---:|---|
| Observed normal opening | ~10 s | Measured during manual operation; varies by gate and method |
| Receiver local wait | 15 × 1 s | Recover if the main macro does not reset its flag |
| `CLIENT_TIMEOUT` | 25 s | Server timeout evaluated by `/status` |
| `TASK_TTL` | 35 s | Redis task and lock expiry |
| `RESULT_TTL` | 10 s | Result retention |
| Local Watchdog interval | 120 s | Recover an orphaned flag when neither macro runs |
| Audit retention | 30 days | Expiry of individual log entries |

### Server timeout

If `/status` is called while a task exists and its age exceeds 25 seconds, the server creates a failure result with `reason: phone_timeout`, attempts a Pushbullet notification, deletes the task and lock, stores the failure result for 10 seconds and returns failure to the client.

If the client stops polling before timeout, Redis expiration still releases the task and lock, but the Pushbullet notification is not guaranteed. TTL expiration alone does not invoke the notification function.

### Absolute cleanup

The task and lock expire independently in Redis after their configured 35-second TTL. The 10-second result TTL prevents an unread result from blocking the server indefinitely. These timers clean server state; they do not cancel an already executing physical action on the phone.

## 7. Redis keys

| Key | Contents | TTL |
|---|---|---:|
| `gate:lock` | Atomic lock (`SET NX EX`) | 35 s |
| `gate:task` | Current task JSON | 35 s |
| `gate:result` | Shared result JSON | 10 s |
| `gate:log:<timestamp>:<short_id>` | Individual audit record | 30 days |

Example task:

```json
{
  "task": "open",
  "gate": "Enter",
  "phone_number": "9725XXXXXX",
  "created_at": 1710000000
}
```

The phone never modifies Redis directly. The server owns all key creation, deletion and expiration logic. Reading a task does not consume it. Reading a result via `/status` consumes the stored result.

## 8. API endpoints

### GET `/`

Health check. Response: `{"status":"ok"}`.

### GET `/allowed_gates`

Query parameter: `token`.

Returns `{"allowed":["Main","Enter","Exit"]}` according to the user's permissions. Invalid token: HTTP 401.

### POST `/open`

```json
{"token":"USER_TOKEN","gate":"Enter"}
```

Validates the token, gate permissions and allowed opening hours (Asia/Jerusalem). Rejects an active task, lock or unread result with HTTP 409 (`device busy`). Creates a task and audit entry, and sends the wake signal in Webhook mode. Successful response: `{"status":"task_created"}`.

### GET `/phone_task`

Query parameter: `device_secret`.

Returns the current task JSON or `{"task":"none"}`. Unauthorized requests return HTTP 403. In Webhook mode this is called on demand, not continuously.

### POST `/confirm`

```json
{"device_secret":"DEVICE_SECRET","gate":"Enter","status":"success"}
```

Allowed reported statuses: `success` or `failed`. The server maps `success` to `opened`, deletes the task and lock and stores the result. Response: `{"ok":true}`. Invalid secret returns HTTP 401; invalid status returns HTTP 400.

### GET `/status`

Current implementation:

1. If a stored result exists, return and delete it.
2. If a task exists and its age exceeds 25 seconds, execute timeout handling.
3. Otherwise, if a task exists, return `pending`.
4. Otherwise return `ready`.

Example responses:

```json
{"status":"pending"}
{"status":"opened","gate":"Enter","created_at":1710000000}
{"status":"failed","gate":"Enter","reason":"phone_timeout"}
{"status":"ready"}
```

The current status endpoint is global and does not accept a task ID or token. This is a limitation of the existing API, not a new Webhook feature.

## 9. User and gate management

Users are configured in Railway `USERS_JSON`, a JSON array loaded at server startup:

```json
[
  {"name":"Example User","token":"REPLACE_WITH_UNIQUE_TOKEN","allowed_gates":["Main","Enter"]},
  {"name":"Example Admin","token":"REPLACE_WITH_ANOTHER_TOKEN","allowed_gates":"ALL"}
]
```

To add a user, append an object to the existing array, choose a unique random token, save the variable and deploy/restart the service. The client obtains its allowed gates from the server. No change to MacroDroid is required for a user-only change.

Gate definitions, phone numbers and allowed opening hours reside in `GATES` in `app.py`. Gate changes require a code update and deploy; a new PalGate execution branch may also require a MacroDroid update.

Do not commit credentials, real Webhook URLs, user tokens or device secrets. Existing audit records contain user tokens and must be treated as sensitive. The local CLI test file may also contain real tokens; keep it private or replace them with placeholders before sharing.

## 10. Audit logs and notifications

Each accepted opening request creates a best-effort audit entry in Redis with a 30-day TTL. This is an audit of requests, not verified physical openings.

Key format: `gate:log:<timestamp>:<short_id>`.

Example (placeholder token):

```json
{"user":"Example User","token":"REDACTED","gate":"Main","time":1765725458}
```

Time is Unix epoch seconds. Logging failure does not interrupt the opening workflow. Inspect records in Railway Redis UI or, for this small dataset, using Redis CLI:

```text
KEYS gate:log:*
GET gate:log:<full_key>
```

Pushbullet is a best-effort administrator notification for server-detected `phone_timeout`. The local Watchdog currently records its recovery count on the phone; a separate Pushbullet alert for local recovery is not part of the confirmed configuration.

## 11. Deployment and maintenance

Dependencies (`requirements.txt`): Flask, requests, gunicorn, redis>=5.0.0. No additional Python package is required for Webhook mode.

Deploy updated server code through GitHub/Railway. Save the current MacroDroid exports separately (receiver, opening macro, Watchdog and dependent action blocks). Disable the old continuous-polling receiver in production Webhook mode.

For documentation-only updates:

```powershell
 git add README.md
 git commit -m "Document webhook architecture and local watchdog recovery"
 git push
```

If the repository uses `README.txt`, keep that filename instead and adjust `git add` accordingly.

## 12. Acceptance tests and operational monitoring

Confirmed by the operator during migration on 2026-12-01:

- Railway startup in Webhook mode.
- Webhook accepted with HTTP 200 and test counter increased.
- Test Webhook delivered while the phone was locked and its screen off.
- Normal gate opening with the new receiver; response reported faster than the old polling flow.
- Consecutive openings successfully executed without a fixed 15-second post-completion wait.
- Local Watchdog reset a manually stuck `open_trigger` while the opening macro was disabled.

After a simulated stuck-flag test, re-enable the main opening macro and verify the fault counter. Reset the test count if desired to establish an operational baseline.

Recommended ongoing checks: opening after overnight idle, network loss and restoration, device reboot, battery consumption, receiver timeout recovery, and fault counter over time. These have not all been confirmed as completed.

## 13. Known limitations and design boundaries

- Webhook delivery depends on the external MacroDroid notification service and Android connectivity/background execution.
- No automatic retry or queue: a missed wake signal may lead to timeout.
- The 25-second timeout is checked only on `/status`; the 35-second TTL handles passive cleanup.
- The existing server has no per-task ID or ownership validation for confirmations and status results. A late confirmation can affect newer server state; concurrent clients can compete for the shared result. These are existing limitations, not addressed in this migration.
- The phone task is not atomically claimed. Prevent parallel macro runs and avoid enabling both old and new receivers together in normal operation.
- The server does not independently verify physical gate position. A failed or timed-out response does not prove that a physical opening did not occur.
- The local Watchdog can reset an orphaned flag, but cannot recover a permanently running macro or a stopped MacroDroid service by itself.

The intended design remains one physical phone, one opening operation at a time, low traffic, and simple recovery. Additional infrastructure or a task queue should be considered only if actual operating requirements change.
