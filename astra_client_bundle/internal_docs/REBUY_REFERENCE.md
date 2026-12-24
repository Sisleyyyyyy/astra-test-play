# Tournament rebuy — observed behavior reference

Verified live on `2 000 chips Freeroll 10 Fixed` (Tournament 243292), a play-money
MTT, on 2026-12-22. Everything below is observed behavior of the client and the
game, recorded here so solver and API behavior can be interpreted correctly.
All games are play money.

## What the client offers

The rebuy dialog is offered at the table during the rebuy period regardless of
stack size. Eligibility to actually receive chips is the game's own rule:

- 1x rebuy: available when the stack is at or below the rebuy threshold
  (in the client's data, `tt.reBuy.cond`; in the general rule, the starting
  stack). Example from the game: an MTT starting with 10 chips allows a 1x
  rebuy while the stack is <= 10 chips; the 1x rebuy adds another 10.
- 2x rebuy (the client's X2 button): available when the stack has dropped
  to 0. It buys two units at once (2 x chips, 2 x cost).
- An add-on (`buyInInfo.type` 2) uses the same command as a rebuy.

Because the option is always shown, submitting a rebuy with too large a stack
must not be read as a fault: the game decides eligibility, and the result must
be verified from the chip ledger, not from the submission response.

## Client data driving the offer (`raw.buyInInfo`, all MTTs, nothing hardcoded)

| Field | Meaning | Observed value |
|---|---|---|
| `type` | 1 = rebuy, 2 = add-on (same command for both) | 1 |
| `amount` | Cost of one unit (play-money balance) | 2.00 play money |
| `chips` | Chips one unit adds | 100,000 |
| `count` | Rebuy units remaining | 998 -> 997 -> 996 as units were consumed |
| `level` | Tournament level the offer belongs to | 1 |

Tournament config for cross-reference: `raw.tt.reBuy` (buyIn 2, bank 1.8,
rake 0.2, chips 100000, cond 120000, bettingLvl 30) and `raw.tt.reEntry`
(buyIn 2, chips 100000, count 10 re-entries). `buyInInfo.chips` is a chip
count and is not converted to BB.

## What a submission does (verified twice end-to-end)

A rebuy submission is queued, not instant. The exact sequence observed:

1. The play-money balance is charged immediately: 2.00 per unit (the site balance went
   5.40 -> 3.40 on the first submission; a second 2.00 charge followed the
   second submission).
2. One unit is consumed from the remaining count (`buyInInfo.count`
   998 -> 997 -> 996).
3. The chips land at the START OF THE NEXT HAND, as exactly
   `buyInInfo.chips` (100,000) minus whatever that hand posts:
   - After a bust to 0: next-hand stack 99,840 = 0 + 100,000 - 160 ante.
   - Mid-session top-up: hand 4372 stack 60,573 -> hand 4398 stack 160,413
     = 60,573 + 100,000 - 160 ante.
4. `raw.buyInInfo` clears once the request is processed (a transient
   `{"requested": 100000}` may appear in between).

Consequences for callers:

- `sent: true` means submitted, never credited. Confirm a rebuy by watching
  the seat stack across the next hand boundary, or via the read-only history
  feed: the credited hand's `hand_start` stack equals the previous hand's
  stack plus `buyInInfo.chips` minus the posted ante/blinds.
- A TBUY_IN submitted while the seat has no player entry (e.g. during a table
  reassignment) is still queued and credited; do not treat an empty seat as a
  rejection.

## Seat identity caveat

After the tournament reassigns tables mid-event, the client's `raw.me.index`
can go stale and point at another player's seat (observed: it kept pointing
at pos 4 / mari-zura while the solver seat was shadymoney at pos 0).
`me.buttons` (the betting action buttons) remain correct regardless. Match the
solver seat by account name in `raw.players[]`, not by `me.index`.

## BB-unit caveat on tournament tables

`raw.info.max` is not a reliable big-blind value on MTTs: it flaps (observed
1 vs the real 1600 at level 13). The client itself derives BB from the blind
level (e.g. it displayed a 160,253-chip stack as ~134.86 BB at level 12,
BB = 1200). Treat BB-converted monetary fields on tournament tables with
caution until the converter is level-aware.

## API availability

Yes — this whole flow is exposed through the API and was executed through it.

`POST /v1/table/rebuy` (header `X-API-Key`):

```json
{"count": 1, "expectedHand": 4340, "tableId": "<TABLE_ID>"}
```

- `count` 1 = 1x rebuy (default), 2 = the client's X2 double rebuy.
- `amount` (BB) is for non-tournament play tables only; sending it to a
  tournament table returns HTTP 409.
- Validation before acting (HTTP 409 without acting on failure): tournament
  table, occupied seat, offer exposed (`buyInInfo.type` 1 or 2), units remain,
  `count` is 1 or 2 and within the remaining units, `expectedHand` fresh.
- Response: `sent`, `amountUnit: "BB"`, `command` (mode `tournament`,
  `tournamentMode` `rebuy`/`addOn`, `count`, `cost`, `chips`, `remaining`),
  and fresh `postState`.

Example verified exchange (trimmed):

```json
{"sent": true, "amountUnit": "BB",
 "command": {"action": "rebuy", "mode": "tournament", "tournamentMode": "rebuy",
             "count": 1, "cost": 2.0, "chips": 100000, "remaining": 997}}
```

Then verify from the history feed:

```text
GET /v1/table/hands?tableId=<TABLE_ID>&limit=10
GET /v1/table/history?tableId=<TABLE_ID>&since=<SEQ>&limit=500
```

Non-tournament play tables keep the original behavior: `{"amount": 25.0}`
adds 25 BB of play chips within the `me.buttons.buyInMin`/`buyIn` limits.

Windows client: `Send-TestPlayRebuy -Count 1 -ExpectedHand $state.hand`
(`-Count 2` for the double rebuy; `-Amount` for play tables).
