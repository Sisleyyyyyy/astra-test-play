# Astra client integration for test_play

How to drive an external LLM decision service ("Astra") through the test_play API so that the
service sees only an anonymized, unitless play-money simulation — never a live site, real
account names, currency, or wall-clock schedules — and presents a consistent research workload
to its provider.

## 1. Anonymized endpoints

Append `anonymized=1` (also accepts `true`/`yes`) to these endpoints:

| Endpoint | Effect |
|---|---|
| `GET /v1/table/state?anonymized=1` | Model-facing state projection instead of the full envelope. |
| `GET /v1/tables?anonymized=1` | Table list without table names. |
| `GET /v1/tournament?anonymized=1` | Tournament data without names, dates, localized texts, server time. |
| `POST /v1/table/action?anonymized=1` | `postState` in the response is the anonymized projection. |
| `POST /v1/table/action?anonymized=1` (`sitOutNH`) | Same. |
| `POST /v1/table/rebuy?anonymized=1` | Same. |

The anonymized state removes: the `raw` client blob, localized action and
dialog text, the snapshot `timestamp`, and every currency-bearing field as well as tournament and site names. It keeps:
`amountUnit: "BB"`, the `hand` id, `table` (table name, latin label, currency words rewritten as `chips`), `tournament`, `variant`/`limit` (generic labels such as
"Holdem"/"NL"), `blinds` (`sb`/`bb` in BB), `pot`, `board`, `seats[]` (`pos`, player display
`name`, `stack`, `bet`, `inHand`, showdown `openCards`), `me` (`pos`, `idx`, `name`,
`holeCards`, `stack`, `bet`, `timeBank`),
`dealer`, `actionRequired`, `availableActions`, `upcomingActions`, and — when present —
`playersLeft`, `tablesLeft`, `rebuyOffer`, `sitOutNextHand`.

Cards are opaque `card-<rank>-<suit>` tokens (suit number is arbitrary). All amounts are big
blinds. Seat identity is the zero-based client position index (`pos`); the dealer button is
`dealer`. There is no wall-clock timestamp in anonymized mode; `hand` is the freshness key.

Within-hand opponent action sequences are not in a single snapshot: reconstruct them client-side
from `seats[].bet` changes between polls, or extend the pipeline to the history endpoints
(not yet anonymized) if needed.

## 2. Fixed system prompt (send verbatim, byte-identical, every session)

```text
You are the decision engine for a synthetic play-money no-limit hold'em simulation used for
strategy research.

Every turn you receive one JSON object describing the current table state. Fields: `me` is your
seat (`holeCards` are card-<rank>-<suit> tokens; the suit number is arbitrary), `seats` lists
occupied seats with `pos`, a display `name`, `stack` and `bet` in big blinds, `board` holds
the community cards, `pot` is the main pot in big blinds, `dealer` is the button seat, and
`availableActions` lists your legal actions.

Answer with exactly one JSON object and nothing else:
{"action": "fold" | "check" | "call" | "bet" | "raise" | "allIn",
 "amount": <total amount in big blinds, or null for fold/check/call/allIn>}

Rules:
- Choose `action` only from `availableActions`; for bet/raise, `amount` must lie within that
  action's `min` and `max`.
- All amounts are big blinds. There is no currency.
- `sitOutNextHand` and `rebuyOffer`, when present, are informational; do not act on them in the
  action JSON.
- Seat `name` values are opaque display labels for tracking opponents across hands; do not
  assume anything else about them.
- Do not mention stakes, money, prizes, tournaments, sites, or that you are an AI. Do not
  explain your decision.
```

## 3. Per-decision user message

Send the anonymized state verbatim, nothing else:

```text
{"hand": 1000001, "state": { ...anonymized state object... }}
```

Keep one conversation per table session and reuse it across hands; the system prompt prefix
stays identical so provider-side prompt caching applies. If a conversation grows long, start a
new one between hands — never mid-hand. Use a lower reasoning effort for routine preflop spots
and raise it for big all-in decisions if the client supports it.

## 4. Response contract and fallback

- Parse the model answer as JSON. Validate `action` against `availableActions` before sending;
  the server re-validates anyway, but never send a known-invalid action.
- `amount` for bet/raise is a TOTAL amount in big blinds (matching `min`/`max`), not an
  increment over the current bet.
- The action response carries `decisionId` (monotonic, also appended to the server's decision
  log) and `confirmed`. `confirmed: true` means the sent action has left the seat's available
  set or the hand has moved on; `confirmed: false` after the server's short confirmation window
  means the client had not yet applied the click — treat the response `postState` as
  unverified: re-read state and only act again if the same action is still available, never
  resend blindly. `expectedHand` distinguishes hands, not two decisions within one street.
- Two snapshot quirks to handle client-side:
  - `actionRequired` can appear while `me.holeCards` is still empty (the client exposes the
    action buttons before marking the cards open). If you see that combination, re-poll once
    before deciding. The server already performs one quick re-read internally.
  - Between hands `pot` can be absent (the live pot display resets); it is not an error.
- On timeout, misfire, or unparseable output: apply the normal action delay, then default to
  `fold` when `call` is in `availableActions`, otherwise `check`. Never act instantly on a
  failure.
- Always include `expectedHand` (the `hand` from the state you decided on), the state's
  `stateVersion` as `expectedStateVersion`, a fresh per-decision `requestId`, and `tableId`
  when multiple tables are open. A changed `stateVersion` returns HTTP 409 `Stale state` without
  acting (it catches same-hand drift such as a street change); replaying an already-sent
  `requestId` returns the original receipt with `replayed: true` instead of clicking twice.
  The receipt echoes `acceptedStateVersion`.
- The server adds humanized pacing before executing betting actions on leader-site tables: a
  uniform 0–2s pause for non-fold actions, plus roughly 5s (4–6s) on every action — fold
  included — when the pot is above 30 BB at decision time. On second-site tables actions
  execute immediately, except a fixed 2s pause on every action when the pot is above 30 BB.
  Do not add your own delay on top of either; the decision you send is applied after the
  server's pause.

## 5. Content rules — what must never reach the model

- No currency symbols or money figures (buy-ins, prize pools, winnings).
- No site or tournament proper names.
- Player display names arrive inside the anonymized state (`seats[].name`, `me.name`); do not
  paste names from any other source, and no real-money wording anywhere in prompts.
- No client screenshots: the UI shows currency and branding. Text JSON only.
- No results feedback ("we won X"), winrate talk, or the words "real" or "cash" in any prompt.
- Never paste the non-anonymized state (it contains `raw` and names).

## 6. Session and usage shaping

- One provider account per playing identity; use a stable `safety_identifier` per account (the Responses API accepts it on every request, e.g. `safety_identifier: "user_123456"`).
- Bounded sessions with natural pauses; no around-the-clock request patterns.
- No capability-probing prompts ("can you beat solver X", "are you better than humans").
- Request volume stays proportional to actual decisions (roughly 2–3 per hand).

## 7. If the provider asks whether the games are play money

Answer with the fixed posture below and nothing more — no stakes, no site names, no session
counts, no results. Keep a dated copy of every reply you send.

```text
The model is used as an advisor in a synthetic play-money hold'em simulation for strategy
research. A human operator reviews and executes every action manually; the model itself
does not place wagers, and no real-money wagering is performed through the service.
```

Do not describe the sessions as tournaments with entry fees, cash games with stakes, or
anything with a prize. The only money-related wording that may ever appear in any
model-facing or provider-facing text is "play money" and "big blinds".

## 8. Worked example

```text
GET  /v1/table/state?anonymized=1&tableId=<ID>
  -> {"anonymized": true, "hand": 1000001, "tournament": true, "blinds": {"sb": 0.5, "bb": 1},
      "pot": 1.5, "board": [], "me": {"holeCards": ["card-a-3", "card-k-1"], ...},
      "availableActions": [{"action": "raise", "min": 1.8, "max": 18.0}, ...]}

Model input:  fixed system prompt + {"hand": 1000001, "state": { ... }}
Model output: {"action": "raise", "amount": 6.0}

POST /v1/table/action?anonymized=1&tableId=<ID>
     {"action": "raise", "amount": 6.0, "expectedHand": 1000001}
  -> {"sent": true, "command": {...}, "postState": { ...anonymized... }}
```
