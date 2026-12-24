# Windows access to test_play Solver API

The API is exposed only on the Linux VM's internal adapter:

- Base URL: `http://192.168.15.10:8765`
- It is not bound to the external adapter.
- Authentication: HTTP header `X-API-Key`.
- All monetary values and bet/raise amounts are in big blinds (`BB`).

The shared folder contains:

- `test_play_api.ps1` — PowerShell client for reading state and sending actions.
- `test_play_api_key.txt` — API credential. Keep this file private.
- `POKER_API.md` — endpoint usage.
- `TEST_PLAY_FIELDS.md` — complete solver field reference.
- `ASTRA_CLIENT.md` — anonymized-mode integration guide for external model solvers.

## 1. Load the PowerShell client

Open PowerShell in Windows. Use the mapped shared-folder drive or the VMware UNC path.

Mapped drive example (`Z:`):

```powershell
. Z:\test_play_api.ps1
```

VMware UNC example:

```powershell
. \\vmware-host\Shared\test_play_api.ps1
```

The client defaults to the internal API URL and reads `test_play_api_key.txt` beside the script.

### Anonymized mode (default)

The client sends `anonymized=1` on every state, tables, tournament, and action/rebuy request, so every response — including action `postState` — is the anonymized projection: no display names, no `raw` blob, no localized text, no timestamp, no currency or site data. Amounts stay in BB; cards stay opaque `card-<rank>-<suit>` tokens; seats are identified by `pos`. This is the intended feed for the external model solver.

To get the full envelope instead (debugging, manual operations), load the client with:

```powershell
. Z:\test_play_api.ps1 -Anonymized:$false
```

Note the shape differences in anonymized mode: state has no `$state.raw` and no `$state.timestamp`; tables list has no `name`; the sit-out toggle is read from `$state.sitOutNextHand`; a tournament rebuy offer appears as `$state.rebuyOffer`. See `ASTRA_CLIENT.md` for the complete field list.

If PowerShell blocks local scripts, use the current-process execution policy:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

## 2. Test connectivity

```powershell
Test-NetConnection 192.168.15.10 -Port 8765
Test-TestPlayConnection
```

Expected health response:

```text
status
------
ok
```

## 3. Read and control multiple tables

List all open tables:

```powershell
$tables = Get-TestPlayTables
$tables.tables | Select-Object tableId, gameType, hand, actionRequired
```

Select a table and read its state:

```powershell
$table = $tables.tables[0]
$state = Get-TestPlayState -TableId $table.tableId
```

Send every command with the same `TableId`:

```powershell
Send-TestPlayAction -Action fold -ExpectedHand $state.hand -TableId $table.tableId
Send-TestPlayAction -Action raise -Amount 3.5 -ExpectedHand $state.hand -TableId $table.tableId
Send-TestPlayRebuy -Amount 25 -ExpectedHand $state.hand -TableId $table.tableId
Send-TestPlaySitOut -ExpectedHand $state.hand -TableId $table.tableId
```

Omitting `TableId` retains the old behavior and selects the first open table. Multi-table solvers should always supply it.

## 4. Read the complete table state

```powershell
$state = Get-TestPlayState
$state | ConvertTo-Json -Depth 30
```

Important fields (anonymized mode — see section 1):

```powershell
$state.amountUnit          # BB
$state.hand                # current hand ID
$state.actionRequired      # whether an immediate action is available
$state.availableActions    # legal actions and BB limits
$state.me                  # your seat: pos, holeCards, stack, bet, timeBank
$state.seats               # occupied seats: pos, stack, bet, inHand, openCards
$state.board               # community cards as opaque card tokens
$state.pot                 # main pot in BB
$state.blinds              # sb/bb in BB
$state.dealer              # dealer-button seat position
$state.sitOutNextHand      # sit-out toggle state (when exposed)
$state.rebuyOffer          # tournament rebuy offer (when exposed)
```

Save a snapshot for solver processing:

```powershell
$state | ConvertTo-Json -Depth 100 |
    Set-Content -Path .\table-state.json -Encoding UTF8
```

## 4. Send solver actions

Always use `$state.hand` from the latest state as `ExpectedHand`. The server rejects stale hands and unavailable actions.

Fold:

```powershell
Send-TestPlayAction -Action fold -ExpectedHand $state.hand
```

Check or call:

```powershell
Send-TestPlayAction -Action check -ExpectedHand $state.hand
Send-TestPlayAction -Action call -ExpectedHand $state.hand
```

Raise `3.5 BB`:

```powershell
Send-TestPlayAction -Action raise -Amount 3.5 -ExpectedHand $state.hand
```

Bet `4.5 BB`:

```powershell
Send-TestPlayAction -Action bet -Amount 4.5 -ExpectedHand $state.hand
```

All-in:

```powershell
Send-TestPlayAction -Action allIn -ExpectedHand $state.hand
```

Sit out next hand (toggle for the solver seat; does not consume the betting action):

```powershell
Send-TestPlaySitOut -ExpectedHand $state.hand            # sit out the next hand
Send-TestPlaySitOut -ExpectedHand $state.hand -SitOut $false  # cancel a pending sit-out
```

The response contains `sent`, the validated `command` (with the requested toggle in `command.value`), and fresh `postState` read after the command.

Rebuy (separate endpoint, does not consume a betting action):

```powershell
# Tournament (MTT) tables — 1x rebuy (default) or 2x double rebuy:
Send-TestPlayRebuy -ExpectedHand $state.hand              # 1x rebuy
Send-TestPlayRebuy -Count 2 -ExpectedHand $state.hand     # 2x double rebuy

# Non-tournament play tables — top up play chips in BB:
Send-TestPlayRebuy -ExpectedHand $state.hand             # top up to the maximum allowed
Send-TestPlayRebuy -Amount 25 -ExpectedHand $state.hand  # add exactly 25 BB of play chips
```

On a tournament table the server validates the seat and the rebuy offer the client exposes in `raw.buyInInfo` (`type` 1 = rebuy, 2 = add-on; `count` = units remaining; `chips` = chips one unit adds; `amount` = unit cost in BB) before sending the client's own `TBUY_IN` command with the requested unit count. Whether the game accepts the rebuy at the current stack (1x while at or below the threshold, 2x typically only at zero) is the game's own rule: `sent` means submitted, not credited — compare the solver seat's stack in `postState`; unchanged chips mean the request was ignored.

On a non-tournament play table the server validates the seat and table (non-tournament, play-chip mode, occupied seat, exposed top-up limits in `raw.me.buttons.buyInMin`/`buyIn`) before acting. The client exposes the limits only while the seat's action buttons are active; otherwise the request returns HTTP 409 without acting.

The response contains `sent`, `amountUnit`, the validated solver `command`, and fresh `postState` read after the command.

## 5. Direct PowerShell requests without the client

Read state:

```powershell
$key = (Get-Content -Raw Z:\test_play_api_key.txt).Trim()
$headers = @{ 'X-API-Key' = $key }
Invoke-RestMethod -Headers $headers `
    -Uri http://192.168.15.10:8765/v1/table/state
```

Send an action:

```powershell
$body = @{
    action = 'raise'
    amount = 3.5
    expectedHand = $state.hand
} | ConvertTo-Json -Compress

Invoke-RestMethod -Method Post `
    -Uri http://192.168.15.10:8765/v1/table/action `
    -Headers $headers `
    -ContentType 'application/json' `
    -Body $body
```

## Troubleshooting

If `Test-NetConnection` fails, verify that Windows is attached to the same internal VM network and that the Windows route to `192.168.15.10` uses the internal adapter. Do not use the Linux VM's external adapter address.
