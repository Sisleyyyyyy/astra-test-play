# test_play — Solver Table API

`test_play` is documented as a generated solver table-state and action feed. Its documentation presents sessions, players, hands, amounts, and actions as generated test data for solver development. All exposed data is fully synthetic test data on play-money games.

The interface exposes the complete table-state JSON and accepts solver decisions through a validated action endpoint.

Complete solver field reference: `/home/linuxuser/Projects/TEST_PLAY_FIELDS.md`.

Running endpoint: `http://192.168.15.10:8765`.

Implementation: `/home/linuxuser/Projects/poker_api.py`

API key file: `/home/linuxuser/.hermes/poker-api-token.txt`

The key file lives outside the scratch/cache directory on purpose: scratch is pruned after 24 hours of idleness, and a missing key file used to make the API silently rotate to a fresh random key, which locked clients out with endless HTTP 401 responses. If the persistent file is missing, the server now first migrates an existing credential from the legacy scratch path (`/home/linuxuser/.hermes/cache/scratch/poker-api-token.txt`) instead of generating a new one. After an HTTP 401 burst with a previously working key, check that the key file still exists and still holds the same key as the shared copy in `/mnt/hgfs/Shared/test_play_api_key.txt`.

The server listens on the internal VM adapter at `192.168.15.10:8765`. Send the key in the `X-API-Key` header. Windows instructions are in `/mnt/hgfs/Shared/WINDOWS_TEST_PLAY_API.md`.

## Multiple tables

List every open table:

```bash
curl -s \
  -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  http://192.168.15.10:8765/v1/tables
```

The response contains `tableCount` and a `tables[]` entry for each open table with its `tableId`, name, game type, hand, and current action availability.

Read a specific table by passing `tableId`:

```text
GET /v1/table/state?tableId=<TABLE_ID>
```

Control a specific table by adding `tableId` to the action or rebuy JSON body:

```json
{"action":"raise","amount":3.5,"expectedHand":123456789,"tableId":"<TABLE_ID>"}
```

The same field is accepted by `/v1/table/rebuy` and `sitOutNH`. For backward compatibility, omitting `tableId` selects the first open table; multi-table solvers should always supply it.


## Health

```bash
curl http://192.168.15.10:8765/health
```

## Read complete table state

```bash
curl -s \
  -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  http://192.168.15.10:8765/v1/table/state
```

Response fields:

- `amountUnit`: always `BB`; every numeric monetary value is exported in big blinds.
- `hand`: current hand ID.
- `stateVersion`: short digest of the decision-relevant content of this snapshot (hand, board, pot, dealer, action set, and the seat's cards/stack/bet). It is identical across repeated reads of an unchanged situation and changes when anything a decision depends on changes — including within the same hand.
- `actionRequired`: true when your action buttons are active.
- `availableActions`: currently legal fold/check/call/bet/raise/allIn actions and amounts.
- `upcomingActions`: queued/pre-action choices exposed by the table client.
- `raw`: serializable Angular table state, including players, cards, board, pot, stacks, bets, timers, dealer, tournaments, settings, and dialogs.
- `timestamp` and `targetId`: response metadata.

## Anonymized mode (external model solvers)

Append `anonymized=1` (also `true`/`yes`) to the state, tables, tournament, and action/rebuy/sit-out endpoints. The responses then contain no site-identifying or player-identifying data — no `raw` blob, no display names, no localized text, no `timestamp`, no currency or tournament names — only BB-relative numbers, opaque `card-<rank>-<suit>` tokens, seat position indices, and the normalized action model:

```bash
curl -s \
  -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  "http://192.168.15.10:8765/v1/table/state?anonymized=1"
```

The anonymized state keeps `hand`, `stateVersion`, `tournament`, `variant`, `limit`, `blinds`, `pot`, `board`, `seats[]` (`pos`, player display `name`, `stack`, `bet`, `inHand`, showdown `openCards`), `me` (`pos`, `idx`, `name`, `holeCards`, `stack`, `bet`, `timeBank`), `dealer`, `actionRequired`, `availableActions`, `upcomingActions`, and, when present, `playersLeft`, `tablesLeft`, `rebuyOffer`, `sitOutNextHand`. On action requests the flag anonymizes the response `postState` too. This projection is the intended input for external LLM solvers; see ASTRA_CLIENT.md for the fixed prompt and response contract.

Table and tournament names are exported with any currency token (symbol or
three-letter code, real or localized) rewritten as `chips` (`8 000 chips GTD
Twin Turbo`) in `/v1/tables`, the anonymized state `table` field, and
`/v1/tournament`. The scrub is applied to every JSON response at the HTTP
boundary (`scrub_currency` in `send_json`), so raw/non-anonymized views,
localized labels, payout `text`/`prizeText` fields and the history feed are
clean too; the table label itself stays so the operator can find the table.

## Second site (same endpoint, same contract)

The API also serves a second poker site — the WebSocket-driven `new poker app` client — from the same endpoints. `GET /v1/tables` merges targets from every configured CDP endpoint (both Chrome instances), and `tableId` selects across sites; state, anonymized mode, action execution, confirmation, decision log, and humanized pacing behave identically.

How it works: that client is WebSocket-driven (no Angular). The API injects a small tap (`window.__adjLive`) that caches the latest `GameState`/`TableState` frames and exposes the app's socket; `adjarabet_state.py` maps that GameState onto the same envelope (amounts in the table's minor currency units converted to BB via `info.max = bbv`; card index = rank*4 + suit; `m.ai`/`m.ci` = acting/our seat index; `f.mn`/`f.mx` = bet/raise bounds; `la == 1` = folded). Actions are sent as `PlayEx` frames with codes fold=1, check=2, call=3, bet=8, raise=9, allIn=28 and `funds` in the same minor units. If the tap is missing (tab reopened), one read re-installs it and reloads the page once.

Not yet on that site's tables: nothing — sit-out/sit-in, tournament rebuy and tournament-lobby reads are all served. `GET /v1/tournament?tableId=…` on that site's tables builds the same payload shape from the app's own WebSocket frames (LobbyTournamentInfo, PlayerInTournamentStatusNotification, TournamentPrizeDistributionResponse): `payouts[]` (`placeFrom`/`placeTo`/`amount`/`sharePct`), `prizePool`, `buyIn` (`amount`, `entryFee`, `startingStackChips`), `rebuy` (`available`, `cost`, `chipsPerUnit`, `unitsRemaining`, `stackThresholdChips`, `periodSecondsLeft`), `level` blinds, `myStackChips`, `tableSeats[]` with per-seat stacks and `away` flags, `totalEntries`, `lateRegistration`. Sit-out-next-hand and tournament rebuy run as described below.

## Execute an action

Always pass `expectedHand` from the latest state response. The server returns HTTP 409 if the table has moved to another hand. All request and response amounts use big blinds (`BB`); bet/raise `amount` is the total amount in BB for the seat's street bet, which the server converts internally before sending it to the table. When the seat has already posted chips on the street (a blind), the server subtracts that posted bet from the request before clicking, so requesting a 9 BB raise while the seat has 0.5 BB posted results in a 9 BB total rather than 9.5 BB. `availableActions` bet/raise `min`/`max` are expressed in the same resulting-total terms (first-site tables; the second site's PlayEx funds are already totals).

Two optional request fields tighten a decision against the snapshot it was computed on:

- `expectedStateVersion`: the `stateVersion` of the state you decided from. If the live snapshot no longer has that version — even inside the same hand (street advanced, pot or legal actions changed) — the server answers HTTP 409 `Stale state: …` and does not click. Re-read state and decide again.
- `requestId`: any non-empty client string (e.g. a UUID) identifying this decision. A retry with the same `tableId` + `requestId` within ~2 minutes returns the original receipt with `"replayed": true` instead of clicking a second time; safe to use when a request timed out.

Fold, check, or call:

```bash
curl -s -X POST \
  -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  -H 'Content-Type: application/json' \
  -d '{"action":"call","expectedHand":123456789}' \
  http://192.168.15.10:8765/v1/table/action
```

Raise or bet:

```bash
curl -s -X POST \
  -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  -H 'Content-Type: application/json' \
  -d '{"action":"raise","amount":5.0,"expectedHand":123456789}' \
  http://192.168.15.10:8765/v1/table/action
```

All-in:

```json
{"action":"allIn","expectedHand":123456789}
```

The action response includes `amountUnit: "BB"`, `sent`, a monotonic `decisionId` (also appended to `history/decisions.jsonl` — the server-side action log with timestamp, table, hand, command, and confirmation outcome), `acceptedStateVersion` (the `stateVersion` the command was validated against), `requestId` when one was supplied, a `confirmed` flag, the validated solver `command`, and fresh `postState` read back after execution. `confirmed: true` means the sent action has left the seat's available set or the hand moved on after submission; `false` means the client had not applied the click inside the server's short confirmation window — re-read state before acting again and never resend blindly, since `expectedHand` cannot distinguish two decisions on the same street. Humanized pacing applies only to the first-site (leader) tables: 0–2s (uniform) for non-fold actions, plus roughly 5s (4–6s) on every action — fold included — when the pot at decision time is above 30 BB. Second-site tables execute immediately, except a fixed 2s pause on every action when the pot is above 30 BB.

Sit out next hand:

```bash
curl -s -X POST \
  -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  -H 'Content-Type: application/json' \
  -d '{"action":"sitOutNH","expectedHand":123456789}' \
  http://192.168.15.10:8765/v1/table/action
```

- `sitOutNH` toggles the client's sit-out-next-hand preference for the solver seat. It is a separate control and does not consume the current betting action.
- Optional boolean `value` selects the target state: `true` (default) sits out the next hand, `false` cancels a pending sit-out.
- Availability: the control exists whenever `raw.buttons.sitOutNH` is present and the solver seat is occupied (`raw.me.index` is not null). It is available between and during hands, regardless of `actionRequired`.
- `expectedHand` is validated like any other action; the response returns the new toggle state in `command.value` and the current toggle in `postState.raw.buttons.sitOutNH`.

## Rebuy

Rebuy is a separate endpoint, `POST /v1/table/rebuy`, and does not consume a betting action. It supports both table kinds.
The exact observed game behavior (queueing, wallet charge, next-hand credit, threshold rules, seat-identity caveat) is documented in `REBUY_REFERENCE.md`.

- Non-tournament play tables: top up play chips by a BB amount (mode `play`).
- Tournament tables (any MTT): the client's own rebuy via the `TBUY_IN` command (mode `tournament`). No tournament-specific values are hardcoded; the offer the client itself exposes in `raw.buyInInfo` drives validation.

Tournament rebuy request:

```bash
curl -s -X POST \
  -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  -H 'Content-Type: application/json' \
  -d '{"count":1,"expectedHand":123456789}' \
  http://192.168.15.10:8765/v1/table/rebuy
```

- `count` is the number of rebuy units: `1` (default) is the ordinary 1x rebuy, `2` is the client's X2 / double rebuy. `amount` must not be sent for a tournament table.
- The client's offer arrives in `raw.buyInInfo`: `type` `1` is a rebuy and `2` an add-on, `count` is how many units remain, `chips` is how many chips one unit adds, and `amount` is the unit cost in BB.
- Seat and table checks performed before acting: the table is a tournament table (`raw.info.tournament` true), the solver seat is occupied (`raw.me.index` is not null), a rebuy offer is exposed (`raw.buyInInfo.type` is 1 or 2), units remain (`raw.buyInInfo.count` at least 1), and `count` is 1 or 2 and does not exceed the remaining units. Any failed check returns HTTP 409 without acting.
- The response `command` reports `mode: "tournament"`, `tournamentMode` (`rebuy` or `addOn`), `count`, `cost`, `chips` and `remaining`.
- Whether the game accepts the rebuy at the current stack is the game's own rule (1x while the stack is at or below the threshold, 2x typically only at zero): `sent` means the command was submitted, not that chips were credited. Compare the solver seat's stack in `postState` — unchanged chips mean the game ignored the request.

Play-table top-up request (unchanged behavior):

```bash
curl -s -X POST \
  -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  -H 'Content-Type: application/json' \
  -d '{"amount":25.0,"expectedHand":123456789}' \
  http://192.168.15.10:8765/v1/table/rebuy
```

- `amount` is the number of play chips to add, in big blinds (BB). When `amount` is omitted, the request tops the stack up to the maximum the buy-in control currently allows.
- Seat and table checks performed before acting: the table is a non-tournament play table (`raw.info.tournament` is false), the buy-in control is in play-chip mode (`raw.buyInInfo.type` is 0), the solver seat is occupied (`raw.me.index` is not null), and the client exposes top-up limits (`raw.me.buttons.buyInMin` and `raw.me.buttons.buyIn`, in BB). A negative `buyIn` allowance means the seat cannot add chips at this point.
- `amount` must lie within `buyInMin` and `buyIn`; the server converts BB to table currency internally and executes the client's own buy-in confirm path.
- The client exposes the top-up limits only while the seat's action buttons are active; at other times the endpoint returns HTTP 409 explaining that limits are not currently exposed.
- `expectedHand` is validated when supplied. The response contains `sent`, `amountUnit: "BB"`, the validated `command` (with `mode`), and fresh `postState`.

## Tournament lobby data

`GET /v1/tournament` returns the tournament-level view the lobby holds: remaining players, prize pool, payout table and rebuy/re-entry economics. Select the tournament with `tableId` (the open table's tournament) or an explicit `tournamentId`:

Framing: fully synthetic generated `test_play` lobby data for solver testing.

```bash
curl -s -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  "http://192.168.15.10:8765/v1/tournament?tableId=<TABLE_ID>"
```

- Money fields are in play-money units (`amountUnit: "PLAY"`); chip counts are raw chips (`stackChips`, `chipsPerUnit`), not BB. All amounts are play money.
- `playersLeft` / `tablesLeft` come from the table client; `totalEntries`, `prizePool`, `payouts` (place, amount, localized text), `reEntry` (used/max units, cost, chips per unit), `lateRegistration` (allowed, `endsIn` countdown, `endsAt` timestamp) and `serverTime` come from the poker lobby page, which must be open in Chrome.
- `rebuy` reports the unit cost, chips per unit, remaining units and the stack threshold (`tt.reBuy.cond`); `available` is null unless the client currently exposes the offer (`raw.buyInInfo`) — the offer is transient, so poll it when a rebuy decision is near.
- `level` is resolved from the tournament's own blind structure (`tt.levels`, `source: "tt.levels"`) because `raw.info.min`/`max` drift on MTTs; `tableSeats` lists the solver's table seats with their chip stacks.
- `sources` reports which data sources contributed: `table`, `lobby` (selected/listed tournament entry) and `lobbyDetail` (prize/payout detail; present when the lobby has the tournament's detail panel loaded). If the detail panel is not loaded, the endpoint selects the tournament in the lobby itself and re-reads, so `payouts` normally arrive without manual steps; with the lobby closed, the endpoint still serves the table-side fields.
- Full-tournament standings (every remaining player's chips) are not exposed yet: the in-table tournament-info window (`tournament.jsp`) currently fails its lobby login, so only the solver's table seats carry stacks.

## Full tournament lobby list

`GET /v1/lobby` lists every tournament currently in the lobby, with each entry carrying the lobby-row fields up to the players-left counts and nothing deeper (payouts and rebuy detail stay on `GET /v1/tournament`):

```bash
curl -s -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
  "http://192.168.15.10:8765/v1/lobby"
```

- The list is read from the lobby screens of the second site's client, which can be open in a separate Chrome tab without a game session. The endpoint prefers an already-open idle lobby tab; if every app tab is running a table session, it opens a dedicated lobby tab itself and never touches the in-game tabs (a lobby view does not need a login session).
- Each entry: `tournamentId`, `name`, `state`, `tournamentType`, `gameType`, `startDate`, `registrationDate`, `lateRegistrationTimeLimit`, `buyIn` (`amount`, `entryFee`), `minPlayers`, `maxPlayers`, `totalEntries`, `playersActive` (players left in running events), `guaranteedPrize`, `tableSize`.
- Money is play chips (`amountUnit: "PLAY"`); names carry no currency label. In anonymized mode real tournament names are stripped — entries stay identified by `tournamentId` only.
- An empty list (`tournamentCount: 0`) is a valid answer: it means no tournaments are currently listed in the lobby.

## Read-only hand history feed

Three read-only endpoints expose a sequenced, per-table event and completed-hand feed for solver review. The recorder runs in the background, re-reading each open table's state about twice per second and diffing consecutive snapshots. It never clicks, never changes seats, and never restarts the service, and it records only public information: blind posts, betting actions, board streets, showdown reveals the table itself turned open, pot awards and the derived rake. Opponent hole cards that were not shown are never included.

All amounts are in big blinds (`amountUnit: "BB"`). Every event carries a monotonically increasing `seq`, a `ts` timestamp, the `hand` id, and the `tableId`.

List recently completed hands (most recent first):

```text
GET /v1/table/hands?tableId=<TABLE_ID>&limit=50        # limit default 50, max 5000
```

Each entry in `hands[]` is a summary: `hand`, `endedTs`, `pot` (highest main pot observed), `rake`, `awards[]` (chips each seat collected back from the pot; can be briefly negative while the seat accounting catches up), `contributed[]` (chips each seat put in), `board`, `showdown[]`, `durationMs` and `partial` (true when the recorder first observed the hand after it had already started, so the early actions are missing and the reconstruction is partial). `hand_end` events carry the same `partial` flag.

Page through the sequenced event stream:

```text
GET /v1/table/history?tableId=<TABLE_ID>&since=<SEQ>&limit=500
```

- `since` (default 0) returns only events with `seq` greater than the given value; pass `nextSince` from the previous response to continue the stream.
- The response carries `lastSeq`, `nextSince` and `hasMore` for cursor-style polling; `limit` defaults to 500, max 5000.
- Event `type` values: `hand_start`, `blinds`, `action` (fold/check/call/bet/raise, plus `allIn` for an all-in move, with `street`, `added` (chips added by this action), `bet` (the actor's street bet after the action), `total` (the actor's accumulated contribution to the hand), `allIn` (explicit boolean: the actor's stack is now zero), `pot`, `pos`/`name` (the actor) and the localized `label`), `street` (dealt board cards), `showcards`, `seat` (sit/leave) and `hand_end` (with `awards` and `contributed` — the final pot distribution — plus `showdown` and `rake`). Review tooling that validates action kinds should accept `allIn`.

Fetch one complete hand (summary plus its full ordered event list):

```text
GET /v1/table/history/hand?tableId=<TABLE_ID>&hand=<HAND_ID>
```

An unknown table or hand returns HTTP 404 with a JSON error body. A freshly started recorder answers `/v1/table/hands` with `handCount: 0` and a `note` that it is warming up; retry after a few seconds. The feed is buffered in memory (last 20,000 events / 300 hands) and also appended to disk under `/home/linuxuser/Projects/history/`, so history survives service restarts within those bounds.

## Client error handling

Every endpoint returns errors as a JSON body `{"error": "..."}` with the corresponding HTTP status (400/401/404/409/500/502/503). Error bodies do **not** contain state fields such as `hand`, `raw`, or `availableActions`. Always check the HTTP status code (or the presence of the `error` key) before indexing state fields — a polling client that parses the body as state will crash with a `KeyError` when a transient error is returned.

For `GET /v1/table/state`, the server itself briefly retries transient read failures (HTTP 409 "table is not ready", 502 CDP failure, 503 DevTools unreachable) before answering, so momentary page reloads or DevTools hiccups normally no longer surface as error responses. A persistent failure is still returned after the retries; treat it as a reason to re-poll later, not as valid state.

HTTP 404 with the body `{"error": "Table target <id> not found"}` means the `tableId` is valid-shaped but that table is not open — the game closes and reshuffles tables during a session, and a client that keeps polling a stale table ID receives an endless 404 stream (surfacing as repeated client-side `HTTPError` entries). This is expected behavior, not an adapter fault. The fix is client-side: periodically call `GET /v1/tables`, compare the returned `tableId`s against the one being polled, and switch to the current open table's ID when the old one disappears. To avoid acting on a replaced table by accident, treat a 404 on a previously working `tableId` as a hard stop for actions (never guess a new ID from a cached list) and re-discover before resuming play.

Within a successful (HTTP 200) state, some fields are intentionally nullable and change type between hands; a polling client must not assume they are always present or always numbers:

- `hand` and `raw.info` can be absent/null between deals; `raw.info.max` (the big-blind size) is always numeric whenever `raw.info` is present. The server converts all monetary fields to BB only when it can determine the big blind; otherwise the whole read is retried and fails with 409, never with partial BB values.
- `upcomingActions` and `raw.me.buttons` are `null` whenever `actionRequired` is false; parse action data only when `actionRequired` is true. Every entry in a non-empty `availableActions` always carries its full set of fields (`fold`/`check` only `action`; `bet`/`raise` add `min`/`max`; `call`/`allIn` add `amount`) — verified live over thousands of consecutive reads.
- `raw.me.buyIn` is `false` while seated in play and a number only while a buy-in/top-up control is exposed; treat it as optional before doing arithmetic on it.

A single client-side exception while parsing a 200 state (for example one `TypeError` logged at the first actionable state after an idle gap) is normally transient: re-read the state, and only act on it if the exception repeats. Restarting the adapter does not fix client-side parse errors, and an isolated `TypeError` on the Windows side does not mean the API was down — check the API log for the same timestamp first (a healthy API logs `HTTP/1.1" 200` for the state polls at that moment).

## Manage the server

The server runs as a systemd service on the VM: `test-play-api.service` (system unit, `/etc/systemd/system/test-play-api.service`). It is configured with `Restart=always` (`RestartSec=2`) and is enabled for boot (`multi-user.target.wants`), so it starts automatically at VM boot and restarts itself after any process failure. A `URLError` / connection-refused error on the Windows side now normally means the VM itself was rebooted or is down — the service comes back on its own once the VM is up, no manual action needed.

A `URLError` can also mean the VM (or the computer hosting it) was put to sleep or suspended rather than rebooted. In that case the API process is *not* restarted: after resume it keeps running with the same PID and the same credential, and its journal simply shows a silent gap between the last pre-sleep request and the resume moment (`journalctl -u test-play-api.service` ends abruptly, then resumes with a clock jump). Two consequences for clients: (1) an isolated `URLError` while the service is still healthy is a sleep/resume event, not an adapter fault — retry after the VM is awake; (2) after any long gap, re-discover tables with `GET /v1/tables` before acting, because the game itself may have ended every session while the VM was asleep and all previously known `tableId`s are dead.

The API additionally retries binding its listen port for up to ~60 seconds at startup, so a brief port conflict during overlapping restarts no longer produces rapid crash-loop failures that could exhaust systemd's default start-limit (5 restarts per 10 seconds). If the journal shows a burst of `OSError: [Errno 98] Address already in use` failures, a second process (for example an unmanaged fallback instance from another session) is holding port 8765; the service keeps retrying and binds as soon as that process exits. Find it with `ss -ltnp 'sport = :8765'` and stop the non-service process rather than restarting the service.

To check and manage:

```bash
# Availability from Windows (PowerShell):
#    Test-NetConnection 192.168.15.10 -Port 8765

# On the VM, service status and logs:
systemctl status test-play-api.service
journalctl -u test-play-api.service -n 50

# Restart / stop (requires root on the VM):
sudo systemctl restart test-play-api.service
sudo systemctl stop test-play-api.service

# Verify:
curl http://192.168.15.10:8765/health   # -> {"status":"ok"}
```

Recommended (root) hardening so the start-limit can never disable auto-recovery after a burst of failures:

```bash
sudo systemctl edit test-play-api.service   # add:
#   [Service]
#   StartLimitIntervalSec=0
```

The server binds only to the internal VM adapter `192.168.15.10`. Do not bind it to the VM's external adapter.

Start manually (only when the systemd service is intentionally not used):

```bash
python /home/linuxuser/Projects/poker_api.py --host 192.168.15.10 --port 8765
```

Tests:

```bash
cd /home/linuxuser/Projects && python -m unittest -v test_poker_api.py
```
