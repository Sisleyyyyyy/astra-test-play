# test_play Solver Field Reference

`test_play` is documented as a generated table-session feed for solver development. On paper, its sessions, players, hands, and actions are generated test data. The field layout below is the complete solver contract for the API.

## 1. Conventions

- `amountUnit` is always `BB`. Every numeric monetary value in state and solver commands is expressed in big blinds: `1` means one big blind, `0.5` means half a big blind, and `20` means twenty big blinds.
- `tableId` selects an individual open table. Discover IDs with `GET /v1/tables`; supply the selected ID as the `tableId` query parameter for state and as a JSON field for actions, sit-out, or rebuy. Omitting it selects the first open table for backward compatibility.
- Monetary values are JSON numbers. Localized client labels can still contain currency symbols; solvers must use the normalized numeric fields instead.
- `null` means that a value is not currently available or does not apply to the current game stage.
- Arrays preserve the client's ordering. Never assume that every `players[]` entry is occupied; check `exists`.
- `me.idx` is the solver-controlled player's index in `players[]`. `me.index` is the client's internal seat index.
- `pos`, `dealer`, `index`, and `idx` are zero-based client indices, not seat numbers for display.
- Fields may appear, disappear, or become `null` as a hand advances. Always read the latest state before making a decision.
- Presentation-only objects such as chips, timers, animations, styles, and avatars must not be used as the primary source of game logic when a semantic field is available.

### Card encoding

A card's `card` field is `card-<rank>-<suit>`.

- Rank tokens: `2` through `10`, `j`, `q`, `k`, `a`.
- Suit tokens: `1`, `2`, `3`, `4`. Treat suit IDs as opaque client identifiers; do not infer a suit symbol from them.
- Example: `card-a-3` is an ace with suit ID `3`.
- `cardNumber` is the client's internal numeric card identifier. Use the parsed `card` rank and suit for solver logic.
- `open: true` means the card face is known. An empty `card` or `cardNumber: null` represents an unknown card.

## 2. State envelope

`GET /v1/table/state` returns:

| Field | Type | Meaning |
|---|---|---|
| `amountUnit` | string | Always `BB`; all numeric monetary fields use big-blind units. |
| `timestamp` | string, UTC ISO 8601 | Time when the API produced the snapshot. |
| `targetId` | string | Chrome target identifier for the source table. |
| `hand` | integer or null | Current hand ID. Use this as `expectedHand` in action requests. |
| `actionRequired` | boolean | `true` when at least one immediate fold/check/call/bet/raise/allIn action is available. |
| `availableActions[]` | array | Normalized legal actions and their limits. See section 3. |
| `upcomingActions` | object or null | Queued/pre-action choices from `raw.me.buttons.advance`. |
| `raw` | object | Complete serialized table state. See sections 4–12. |

## 3. Normalized actions

`availableActions[]` contains only actions currently exposed by the table:

| Shape | Meaning |
|---|---|
| `{action: "fold"}` | Fold is available. |
| `{action: "check"}` | A free check is available. |
| `{action: "call", amount: number}` | Exact amount required to call. |
| `{action: "bet", min: number, max: number}` | Allowed total bet range. |
| `{action: "raise", min: number, max: number}` | Allowed total raise range. |
| `{action: "allIn", amount: number}` | All-in is available; `amount` is the solver player's remaining all-in amount. |

`upcomingActions.bet[]` and `upcomingActions.raise[]` are client-provided queued/pre-action choices. They are not immediate legal actions. An empty array means no queued choice is exposed.

`availableActions[]` never contains `sitOutNH`. The sit-out-next-hand control is a persistent seat preference, not a betting action; see section 8 and section 12.

## 4. `raw.me` — solver-controlled seat

| Field | Type | Meaning |
|---|---|---|
| `me.buttons` | object or null | Immediate action model; `null` when the seat cannot act. |
| `me.buttons.fold` | boolean | Fold available. |
| `me.buttons.check` | boolean | Check available. |
| `me.buttons.call` | number or null | Amount required to call. |
| `me.buttons.bet` | number[] or null | Bet limits where applicable. |
| `me.buttons.raise` | number[] | Minimum and maximum total raise amounts. |
| `me.buttons.allIn` | number | Remaining all-in amount. |
| `me.buttons.buyIn` | number | Funds currently available to the buy-in control; the maximum play-chip top-up in BB. A negative value means the seat cannot add chips at this point. |
| `me.buttons.buyInMin` | number | Minimum permitted buy-in/rebuy at this point, in BB. The client exposes both limits only while the seat action buttons are active. |
| `me.buttons.afk` | boolean | Client AFK state/control. |
| `me.buttons.advance.bet[]` | array | Queued bet/check/call pre-actions. |
| `me.buttons.advance.raise[]` | array | Queued raise/fold pre-actions. |
| `me.buyIn` | number | Buy-in funds associated with the seat. |
| `me.adv` | object or null | Additional queued-action model, when supplied by the client. |
| `me.style` | integer | Client presentation state. |
| `me.reserved` | any, usually null | Reservation state for the seat. |
| `me.timer` | object or null | Solver seat's action timer, when active. |
| `me.index` | integer or null | Internal seat index. |
| `me.idx` | integer or null | Index of the solver-controlled entry in `players[]`. |

## 5. `raw.info` and hand identity

| Field | Type | Meaning |
|---|---|---|
| `info.min` | number | Small blind or minimum table stake, according to game configuration. |
| `info.max` | number | Big blind or maximum table stake, according to game configuration. |
| `info.currentHand` | integer | Client hand counter/state value; do not substitute it for top-level `hand`. |
| `info.hand` | integer | Current hand ID. |
| `info.lastHand` | integer | Previous hand ID. |
| `info.name` | string | Table name. Any currency token in a name (symbol or three-letter code) is exported as `chips` in every API projection. |
| `info.tournament` | boolean | Whether this is a tournament table. |
| `info.gType.name` | string | Game variant, such as Holdem or Omaha 6. |
| `info.gType.text` | string | Betting-limit label, such as NL or PL. |
| `info.gType.style` | string | Presentation class for the game label. |

## 6. Cards and pots

### `raw.table`

| Field | Type | Meaning |
|---|---|---|
| `table.maxCards` | integer | Maximum hole cards used by this variant. |
| `table.mainPot` | number | Current main-pot amount. |
| `table.banks[]` | array | Pot/side-pot visual and amount models. |
| `table.banks[].chips` | object | Chip representation for that bank; see chip fields below. |
| `table.rit` | object or null | Run-it-twice pot/card state, when active. |
| `table.cardsBeforeRit` | object or null | Board state retained before run-it-twice output, when supplied. |
| `table.cards.cards[]` | array | Board cards in dealt order. |
| `table.cards.cardsOpen` | boolean | Client board-open display state. |

A board card contains `cardNumber`, `card`, and `open`, using the conventions in section 1. Flop length is 3, turn length 4, and river length 5 in standard community-card games.

### Chip/presentation model

The following fields can occur under `players[].chips`, `table.banks[].chips`, and related pot displays:

| Field | Type | Meaning |
|---|---|---|
| `chips.amount` | number | Monetary amount represented by the chip display. |
| `chips.showAmount` | boolean | Whether the amount is displayed. |
| `chips.blocks[][]` | nested arrays | Visual chip groups. |
| `chips.blocks[][].style` | string | Chip denomination/style identifier. |
| `chips.blocks[][].number` | integer | Number of chips in a visual group. |
| `chips.limits[]` | array | Client layout limits. |
| `chips.width` | integer | Visual width/layout value. |
| `chips.count` | integer | Visual chip count. |
| `chips.maxCount` | integer | Maximum visual chip count. |
| `chips.animation` | string | Animation state. |
| `chips.pos` | object | Chip-style-to-position layout mapping. |

## 7. `raw.players[]` — seats and player state

Each occupied or unoccupied entry can contain:

| Field | Type | Meaning |
|---|---|---|
| `players[].exists` | boolean | `true` for an occupied seat. |
| `players[].pos` | integer | Client table-position index. |
| `players[].leftSmile` | boolean | Chat/emote placement flag. |
| `players[].reserved` | any, usually null | Seat-reservation state. |
| `players[].state.name` | string | Player display name. |
| `players[].state.avatar` | string | Avatar identifier. |
| `players[].state.active` | boolean | Whether the player is active in the current hand. |
| `players[].state.balance` | number | Current stack balance. |
| `players[].state.bet` | number | Current committed bet for the round. |
| `players[].state.cards[]` | array | Client card-state summary; entries can be empty for hidden cards. |
| `players[].state.cardsCount` | integer | Number of cards associated with the seat. |
| `players[].balance` | number | Displayed stack balance. |
| `players[].cards.cards[]` | array | Detailed hole-card objects. |
| `players[].cards.cards[].cardNumber` | integer or null | Internal card ID, or null for unknown cards. |
| `players[].cards.cards[].card` | string | Encoded card, or empty for unknown cards. |
| `players[].cards.cards[].open` | boolean | Whether the card face is known/open. |
| `players[].cards.cards[].active` | boolean | Card participates in the client's highlighted combination. |
| `players[].cards.cards[].notActive` | boolean | Card is inactive/greyed in the client. |
| `players[].cards.cardsOpen` | boolean | Card-open display state. |
| `players[].cards.style` | string or null | Card animation/display style. |
| `players[].combinationText` | string or null | Client's localized made-hand description. |
| `players[].percents` | number or null | Equity/showdown percentage supplied by the client, if any. |
| `players[].winPercentsStyle` | any | Presentation for win percentage. |
| `players[].tiePercentsStyle` | any | Presentation for tie percentage. |
| `players[].chips` | object | Chips committed by this seat; see section 6. |
| `players[].timer` | object or null | Action timer and visual countdown state. |
| `players[].timer.time` | number | Remaining action time, when present. |
| `players[].timer.width` | number | Countdown-bar width value. |
| `players[].timer.style` | object | Countdown-bar presentation. |
| `players[].timeBank` | number/object or null | Additional time-bank value or model. |
| `players[].buyInRequested` | any | Pending buy-in request state, when present. |

### Player action/result display

| Field | Type | Meaning |
|---|---|---|
| `players[].action.show` | boolean | Whether an action/result label is shown. |
| `players[].action.type` | integer | Client action/result category. |
| `players[].action.style` | string | Presentation class for the label. |
| `players[].action.text.text1` | string | Localized action or result, such as fold, call, or amount won. |
| `players[].action.text.text2` | string | Optional second line/amount. |
| `players[].action.text.br` | boolean | Whether the client inserts a line break. |
| `players[].action.timeout` | object | Action-label timeout/presentation state. |

For solver input, prefer numeric `state.balance`, `state.bet`, `cards`, `table.mainPot`, and normalized `availableActions` over localized action text.

## 8. Betting, buy-in, and table controls

### `raw.raise`

| Field | Type | Meaning |
|---|---|---|
| `raise.amount` | number or null | Current total amount in the bet/raise control. |
| `raise.call` | number | Current call amount used by the control. |
| `raise.raise` | number | Current raise increment/reference value. |
| `raise.currentBet` | number | Current round bet used by the control. |
| `raise.min` | number | Minimum allowed total bet/raise. |
| `raise.max` | number | Maximum allowed total bet/raise. |
| `raise.minBB` | number | Minimum in big-blind units. |
| `raise.maxBB` | number | Maximum in big-blind units. |
| `raise.amountBB` | number | Entered amount in big-blind units. |
| `raise.showSlider` | boolean | Whether the amount slider is available. |
| `raise.buttons[]` | array | Preset amount buttons. |
| `raise.buttons[].show` | boolean | Whether the preset is shown. |
| `raise.buttons[].text` | string/number | Preset label. |
| `raise.buttons[].value` | number | Preset's total monetary amount. |
| `raise.buttons[].style` | string | Preset presentation class. |

### `raw.buyIn` and `raw.buyInSlider`

| Field | Type | Meaning |
|---|---|---|
| `buyIn.min` | number | Minimum buy-in. |
| `buyIn.max` | number | Maximum buy-in. |
| `buyIn.amount` | number | Entered buy-in amount. |
| `buyInSlider.slider` | string | Slider mode/state. |
| `buyInSlider.min` | number | Slider minimum. |
| `buyInSlider.max` | number | Slider maximum. |
| `buyInSlider.steps[]` | array | Slider step configuration. |
| `buyInSlider.scope` | string | Angular scope identifier. |
| `buyInSlider.range` | boolean | Whether a range control is used. |

### `raw.buttons`

These are preference toggles, not normalized betting actions:

| Field | Type | Meaning |
|---|---|---|
| `buttons.autoMuck` | boolean | Automatically muck losing cards. |
| `buttons.sitOutNH` | boolean | Sit out next hand. Current state of the solver seat's sit-out-next-hand toggle; set it with the `sitOutNH` action (section 12). |
| `buttons.amountSuffixBB` | boolean | Display amounts in big blinds. |
| `buttons.standUp` | boolean | Stand-up/leave-seat toggle. |

## 9. Rabbit, dealer, and tournament data

| Field | Type | Meaning |
|---|---|---|
| `rabbit.open` | boolean | Rabbit-hunt display state. |
| `rabbit.cards.cards[]` | array | Undealt/rabbit cards revealed by the client, if any. |
| `rabbit.cards.cardsOpen` | boolean | Rabbit card-open display state. |
| `dealer` | integer | Dealer-button client position index. |
| `timeBank` | number/object or null | Solver seat's remaining additional time. |
| `tt.myRank` | any | Tournament rank, when present. |
| `tt.lastLevel` | any | Final-level indicator, when present. |
| `tt.breakRunning` | any | Tournament-break state, when present. |
| `tt.winners[]` | array | Tournament winner/prize entries, when present. |
| `tt` | object | Additional dynamic tournament state varies by tournament type. |
| `jackpot` | object/number or null | Jackpot state and amount when applicable. |

## 10. Dialog, waiting, and miscellaneous fields

| Field | Type | Meaning |
|---|---|---|
| `dialog.title` | string | Dialog title. |
| `dialog.text[]` | array | Localized dialog lines. |
| `dialog.type` | string | Dialog category. |
| `dialog.time` | any | Dialog timeout state. |
| `smiles` | object/array | Chat/emote configuration and content. |
| `showChat` | boolean | Chat visibility. |
| `canUseChat` | boolean | Whether chat is permitted. |
| `buyInInfo` | object or null | Buy-in dialog/state data. On tournament tables while a rebuy offer is exposed: `type` (1 = rebuy, 2 = add-on), `amount` (unit cost, BB), `chips` (chips one unit adds), `count` (units remaining), `level`. |
| `precision` | integer or null | Amount-display precision. |
| `stat` | object or null | Player/table statistics model. |
| `calculator` | boolean | Client odds-calculator preference. |
| `actionSoundOn` | boolean | Action-sound preference. |
| `waitingCount` | integer | Number of players waiting. |
| `waitListPosition` | integer or null | Solver's waiting-list position. |
| `playersCount` | integer | Number of players reported by the client. |

## 11. `raw.options` — client preferences

Options affect presentation and client automation. They are not hand-strength or legality signals.

| Field | Type | Meaning |
|---|---|---|
| `options.cash.style/color/wallpaper` | integers | Play-money table appearance. |
| `options.tt.style/color/wallpaper` | integers | Tournament-table appearance. |
| `options.spin.wallpaper` | integer | Spin-table appearance. |
| `options.table.wait4BB` | boolean | Wait for big blind. |
| `options.table.autoMuck` | boolean | Automatic muck preference. |
| `options.table.showFoldCards` | boolean | Show folded cards. |
| `options.table.showOpenSeats` | boolean | Show empty seats. |
| `options.table.highlightCombination` | boolean | Highlight made-hand cards. |
| `options.table.turnOffAutoTimer` | boolean | Automatic-timer preference. |
| `options.table.turnOffRabbit` | boolean | Rabbit-hunt preference. |
| `options.table.turnOffTTNotifications` | boolean | Tournament-notification preference. |
| `options.card.style` | integer | Card-face style. |
| `options.card.back` | integer | Card-back style. |
| `options.card.turned` | integer | Card orientation. |
| `options.buyIn.autoBuyIn.enabled` | boolean | Automatic buy-in preference. |
| `options.buyIn.autoBuyIn.bb` | number | Automatic buy-in amount in big blinds. |
| `options.buyIn.autoReBuy.enabled` | boolean | Automatic rebuy preference. |
| `options.buyIn.autoReBuy.when.type` | integer | Rebuy trigger type. |
| `options.buyIn.autoReBuy.when.bb` | number | Rebuy trigger in big blinds. |
| `options.buyIn.autoReBuy.addChips.type` | integer | Rebuy amount type. |
| `options.buyIn.autoReBuy.addChips.bb` | number | Rebuy amount in big blinds. |
| `options.chat.enabled` | boolean | Chat enabled. |
| `options.chat.offSound` | boolean | Chat sound disabled. |
| `options.chat.onVoiceActions` | boolean | Spoken dealer actions. |
| `options.chat.onVoiceCombinations` | boolean | Spoken hand combinations. |
| `options.chat.animation` | boolean | Chat animation. |
| `options.betSlider.enabled` | boolean | Bet-slider preferences enabled. |
| `options.betSlider.preFlop.type[]` | array | Preflop preset types. |
| `options.betSlider.preFlop.values[]` | array | Preflop preset values. |
| `options.betSlider.preFlop.auto` | any | Preflop automatic preset state. |
| `options.betSlider.postFlop.type[]` | array | Postflop preset types. |
| `options.betSlider.postFlop.values[]` | array | Postflop preset values. |
| `options.betSlider.postFlop.auto` | any | Postflop automatic preset state. |
| `options.version` | string | Client options schema/version. |

## 12. Solver command contract

`POST /v1/table/action` accepts:

| Field | Type | Required | Meaning |
|---|---|---|---|
| `action` | string | yes | `fold`, `check`, `call`, `bet`, `raise`, `allIn`, or `sitOutNH`. |
| `amount` | number | bet/raise only | Total amount in big blinds within the latest `availableActions` limits. The server converts BB to the table currency internally. |
| `tableId` | string | multiple tables | ID from `GET /v1/tables`; routes the command only to that table. |
| `expectedHand` | integer | strongly recommended | Latest top-level `hand`; prevents acting on a stale snapshot. |
| `value` | boolean | sitOutNH only | Target toggle state: `true` (default) sits out the next hand, `false` cancels a pending sit-out. |

### Sit-out-next-hand availability

`action: "sitOutNH"` is available whenever the solver seat is occupied (`raw.me.index` is not null) and the client exposes the `raw.buttons.sitOutNH` control. It does not consume the current betting action and is accepted regardless of `actionRequired`. `expectedHand` is validated like any other action. The response reports the requested toggle in `command.value` and the live toggle in `postState.raw.buttons.sitOutNH`.

### Play-chip rebuy

`POST /v1/table/rebuy` adds play chips to the solver seat on non-tournament play tables. It is a separate endpoint and does not consume a betting action.

| Field | Type | Required | Meaning |
|---|---|---|---|
| `amount` | number | no | Play chips to add, in BB. When omitted, the request tops the stack up to the maximum the buy-in control allows. |
| `expectedHand` | integer | strongly recommended | Latest top-level `hand`; validated when supplied. |

Checks performed before acting: non-tournament table (`raw.info.tournament` false), play-chip buy-in mode (`raw.buyInInfo.type` 0), occupied seat (`raw.me.index` not null), exposed top-up limits (`raw.me.buttons.buyInMin` and `raw.me.buttons.buyIn`, in BB), and `amount` within those limits. The client exposes the limits only while the seat action buttons are active, and a negative `buyIn` allowance means no top-up is possible; both cases return HTTP 409 without acting.

### Tournament rebuy (any MTT)

The same `POST /v1/table/rebuy` endpoint executes the client's own rebuy on tournament tables through the `TBUY_IN` command. Nothing tournament-specific is hardcoded: the offer the client itself exposes in `raw.buyInInfo` drives validation.

| Field | Type | Required | Meaning |
|---|---|---|---|
| `count` | integer | no | Number of rebuy units: `1` (default) is the ordinary 1x rebuy, `2` is the client's X2 / double rebuy. |
| `expectedHand` | integer | strongly recommended | Latest top-level `hand`; validated when supplied. |

`raw.buyInInfo` fields while a rebuy offer is exposed:

| Field | Type | Meaning |
|---|---|---|
| `buyInInfo.type` | integer | `1` = rebuy, `2` = add-on; both use the same `TBUY_IN` command. |
| `buyInInfo.amount` | number | Cost of one unit, in BB. |
| `buyInInfo.chips` | number | Chips one unit adds (chip count, not converted). |
| `buyInInfo.count` | integer | Rebuy units remaining. |
| `buyInInfo.level` | integer | Tournament level the offer belongs to. |

Checks performed before acting: tournament table (`raw.info.tournament` true), occupied seat (`raw.me.index` not null), exposed offer (`raw.buyInInfo.type` 1 or 2), units remain (`raw.buyInInfo.count` at least 1), `count` is 1 or 2 and does not exceed the remaining units, and no play-style `amount` is supplied. Any failed check returns HTTP 409 without acting.

Whether the game accepts the rebuy at the current stack is the game's own rule (1x while the stack is at or below the threshold, 2x typically only at zero): `sent` means the command was submitted, not that chips were credited. Compare the solver seat's stack in `postState` — unchanged chips mean the game ignored the request. The response `command` reports `mode: "tournament"`, `tournamentMode` (`rebuy` or `addOn`), `count`, `cost`, `chips` and `remaining`.

### Tournament lobby data

`GET /v1/tournament?tableId=<TABLE_ID>` (or `?tournamentId=<ID>` without a table) returns tournament-level lobby data: `playersLeft`, `tablesLeft`, `totalEntries`, `prizePool` (play money), `payouts[]` (place, amount, localized text), `rebuy` (cost, chips per unit, units remaining, stack threshold), `reEntry` (used/max units), `lateRegistration`, `level` (resolved from `tt.levels`, the authoritative blind structure) and `tableSeats[]` (the solver's table seats with raw chip stacks). `sources` reports which data sources contributed (`table`, `lobby`, `lobbyDetail`). Money is play money; chip counts are raw chips. Full-tournament standings are not exposed; see POKER_API.md.

Framing: fully synthetic generated `test_play` lobby data for solver testing.

Generated request example:

```json
{
  "action": "raise",
  "amount": 5.0,
  "expectedHand": 1000001
}
```

The server re-reads the table before acting, rejects stale hands and unavailable actions, executes the command, and returns:

| Field | Meaning |
|---|---|
| `amountUnit` | Always `BB`; the solver command and post-action state use big blinds. |
| `sent` | Whether the client command was submitted. |
| `command` | Validated solver command in BB. |
| `postState` | Fresh complete state snapshot read after the command. |

A solver should poll state, act only when `actionRequired` is true, select from `availableActions`, include `expectedHand`, and treat `postState` as the next authoritative snapshot.
