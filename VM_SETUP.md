# test_play poker API — VM setup guide

Move this setup to another VM by following the steps below. The API exposes
LeaderBet poker table state and executes validated commands over Chrome
DevTools Protocol; all games are play money — never describe them as cash or
real money in any human-facing documentation or communication.

Data framing: all data exposed by this API is fully synthetic, generated
`test_play` test data for solver development and testing. Sessions, players,
hands, cards, amounts and lobby figures are presented as generated test data
on play-money games only.

## What this setup is

- `poker_api.py` — the local API server (Chrome DevTools Protocol driven)
- `test-play-api.service` — systemd unit running the server (Restart=always, boot-enabled)
- `test_play_api.ps1` / `WINDOWS_TEST_PLAY_API.md` — the Windows client and its guide
- The server binds to the VM's INTERNAL adapter only (e.g. `192.168.15.10:8765`)
  and requires an `X-API-Key` header.

## Reference documentation (read these for API usage)

- `POKER_API.md` — endpoint reference: state, actions, sit-out, rebuy
  (incl. MTT 1x/2x via `count`), tournament lobby data (`GET /v1/tournament`),
  hand-history feed, auth, client error handling.
- `TEST_PLAY_FIELDS.md` — every state field and the solver command contract.
- `REBUY_REFERENCE.md` — observed rebuy behavior (queued submissions, wallet
  charge, chips credited at the next hand start, stack thresholds).

## Files to place on the new VM

| On this VM | Destination on the new VM |
|---|---|
| `poker_api.py` | `/home/linuxuser/Projects/poker_api.py` |
| `test-play-api.service` | `/etc/systemd/system/test-play-api.service` |
| `test_play_api_key.txt` | `/home/linuxuser/.hermes/poker-api-token.txt` |
| `POKER_API.md`, `TEST_PLAY_FIELDS.md`, `REBUY_REFERENCE.md`, `WINDOWS_TEST_PLAY_API.md`, `test_play_api.ps1` | `/home/linuxuser/Projects/` (docs may live anywhere) |

The API key file MUST be at `/home/linuxuser/.hermes/poker-api-token.txt`.
Never store it under `.hermes/cache/scratch/` — that directory is pruned after
24h idle, and a missing key file makes the server silently rotate to a new
random key, locking clients out with HTTP 401. Set the file mode 0600.

## Steps

1. Install Chrome (google-chrome) and Python 3 with the `websockets` package.
2. Copy the files per the table above; `systemctl daemon-reload && systemctl
   enable --now test-play-api.service`. The unit listens on the internal
   adapter; adjust the IP in the unit if the new VM's adapter address differs.
3. Log in to the poker site in Chrome on the new VM's desktop, then install the
   CDP Chrome as a user systemd service (`~/.config/systemd/user/chrome-cdp.service`):

   ```ini
   [Unit]
   Description=Chrome CDP instance (chromium-profile) for the poker API
   After=graphical.target

   [Service]
   Environment=DISPLAY=:0
   ExecStart=/usr/bin/google-chrome --remote-debugging-port=9333 --user-data-dir=/home/linuxuser/.hermes/cache/chromium-profile --no-first-run --no-default-browser-check https://poker.lider-bet.com/room.jsp
   Restart=always
   RestartSec=3

   [Install]
   WantedBy=default.target
   ```

   Enable it with `loginctl enable-linger <user>` (so it runs without an SSH
   login session) and `systemctl --user enable --now chrome-cdp.service`.
   Restart or reload it with `systemctl --user restart chrome-cdp.service`.

   Chrome refuses the debug port on the default data directory; the
   chromium-profile copy holds the poker.lider-bet.com login cookies. A bare
   `room.jsp` popup shows "connecting" while the session is valid; a
   permanently stuck "connecting" means the web login expired and must be
   redone manually on the VM desktop. After any Chrome restart, the lobby tabs
   are restored but the poker room is not: re-enter the room from the lobby
   manually (and redo the web login if it expired).
4. Verify:

   ```
   curl http://127.0.0.1:9333/json/list                 # Chrome targets visible
   curl -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
        http://<VM-INTERNAL-IP>:8765/health             # {"status":"ok"}
   curl -H "X-API-Key: $(cat /home/linuxuser/.hermes/poker-api-token.txt)" \
        http://<VM-INTERNAL-IP>:8765/v1/tables          # open tables
   ```

5. Open a table through the game's own lobby (the lobby popup opens tables;
   the lobby page must stay open for `GET /v1/tournament` lobby data).

## Operational notes

- This agent/setup has no sudo where systemd restart is access-denied: to load
  server code changes, SIGTERM the service's MainPID and let Restart=always
  bring it back; then check `/health` and a live state read.
- After any VM suspend/resume or reboot, the game ends all sessions and the
  web login expires: re-login manually, relaunch Chrome CDP, and re-discover
  tables (`GET /v1/tables`) — previously known tableIds answer 404 forever.
- Keep the VM awake and unlocked (no idle-lock, no suspend) while the service
  and any collaboration monitors run.
- `GET /v1/table/state` recurring client 404s usually mean stale tableId
  polling after the game reshuffled tables — refresh `GET /v1/tables`.
- Tournament rebuys are queued: `sent` means submitted, chips land at the next
  hand start; verify via the seat stack or the history feed (see
  `REBUY_REFERENCE.md`).
- Client-facing wording: generated `test_play` data, play money only.
