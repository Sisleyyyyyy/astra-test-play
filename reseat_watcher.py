#!/usr/bin/env python3
"""Poker table-drop watcher: reseats dropped tables with the same stack.

Watches every open poker room popup on the leader CDP endpoint. When a seat
is lost (popup window closed by the game, the buy-in dialog visible, our name
missing from the seats, or the client stuck on the reconnecting overlay), it
reseats: confirms the visible buy-in dialog, or reopens the table from the
lobby and buys in for the last seen stack (clamped to the dialog limits).

Anti-spam policy per drop episode: one reseat attempt immediately, one retry
120 s later, then the table is forgotten until it is seen seated again.
"""

import asyncio
import json
import os
import time
import urllib.request

import websockets

CDP_LIST_URL = os.environ.get('RESEAT_CDP_LIST', 'http://127.0.0.1:9333/json/list')
CDP_VERSION_URL = os.environ.get('RESEAT_CDP_VERSION', 'http://127.0.0.1:9333/json/version')
ROOM_MARKER = os.environ.get('RESEAT_ROOM_MARKER', '/room.jsp')
STATE_PATH = os.environ.get('RESEAT_STATE_FILE',
                            '/home/linuxuser/.hermes/reseat_watcher_state.json')
LOG_PATH = os.environ.get('RESEAT_LOG_FILE',
                          '/home/linuxuser/.hermes/logs/reseat_watcher.log')
POLL_SECONDS = 2.0
SEAT_MISSING_GRACE = 12.0     # our name absent from the seats this long -> dropped
SCOPE_DEAD_GRACE = 12.0       # scope gone this long -> dropped
CONNECTION_GRACE = 25.0       # reconnecting overlay this long -> dropped
VERIFY_SECONDS = 30.0         # window to confirm the seat is back
OPEN_WAIT_SECONDS = 45.0      # window for a reopened popup to appear
DIALOG_WAIT_SECONDS = 20.0    # window for the buy-in dialog after reopen
RETRY_DELAY = 120.0           # second attempt this long after a failed attempt
STARTUP_FRESH = 300.0         # popup gone longer than this at startup: just track


def log(msg):
    line = f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}'
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except OSError:
        pass


def load_state():
    try:
        with open(STATE_PATH, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_PATH + '.tmp'
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(state, handle, indent=1)
    os.replace(tmp, STATE_PATH)


def page_targets():
    try:
        data = json.load(urllib.request.urlopen(CDP_LIST_URL, timeout=5))
    except (OSError, ValueError):
        return []
    return [t for t in data if t.get('type') == 'page']


def room_targets():
    return [t for t in page_targets() if ROOM_MARKER in (t.get('url') or '')]


class CdpSession:
    """One JSON-RPC session over a target's debugger websocket."""

    def __init__(self, ws_url):
        self.ws_url = ws_url
        self.ws = None
        self.seq = 0
        self.events = []

    async def __aenter__(self):
        self.ws = await websockets.connect(self.ws_url, max_size=20_000_000,
                                           open_timeout=5)
        return self

    async def __aexit__(self, *exc):
        await self.ws.close()
        return False

    async def call(self, method, params=None, timeout=15):
        self.seq += 1
        mid = self.seq
        await self.ws.send(json.dumps({'id': mid, 'method': method,
                                       'params': params or {}}))
        while True:
            message = json.loads(await asyncio.wait_for(self.ws.recv(),
                                                        timeout=timeout))
            if message.get('id') == mid:
                if 'error' in message:
                    raise RuntimeError(str(message['error']))
                result = message.get('result', {})
                if result.get('exceptionDetails'):
                    detail = result['exceptionDetails']
                    text = (detail.get('exception', {}).get('description')
                            or detail.get('text') or json.dumps(detail))
                    raise RuntimeError(text[:300])
                return result
            if message.get('method') == 'Runtime.executionContextCreated':
                self.events.append(message['params']['context'])


async def eval_js(target, expression, context_id=None, timeout=6):
    async with CdpSession(target['webSocketDebuggerUrl']) as cdp:
        params = {'expression': expression, 'returnByValue': True}
        if context_id:
            params['contextId'] = context_id
        result = await cdp.call('Runtime.evaluate', params, timeout=timeout)
        return (result.get('result') or {}).get('value')


async def eval_lobby(expression):
    """Evaluate JS in the lobby's Angular world.

    The lobby is a same-site subframe of a page: probe every open page target
    for a subframe execution context whose origin differs from the host page
    and whose `angular` global is live, then run the expression there.
    """
    errors = []
    for target in page_targets():
        try:
            async with CdpSession(target['webSocketDebuggerUrl']) as cdp:
                host = ((await cdp.call('Runtime.evaluate', {
                    'expression': 'location.origin',
                    'returnByValue': True})).get('result') or {}).get('value')
                await cdp.call('Runtime.enable')
                # Runtime.enable replays existing contexts as events; one
                # extra round-trip makes sure they have all been delivered.
                await cdp.call('Runtime.evaluate', {
                    'expression': '1', 'returnByValue': True})
                for context in list(cdp.events):
                    origin = context.get('origin') or ''
                    if not origin or origin == host:
                        continue
                    probe = ((await cdp.call('Runtime.evaluate', {
                        'expression': 'typeof angular',
                        'contextId': context['id'],
                        'returnByValue': True})).get('result') or {}).get('value')
                    if probe != 'object':
                        continue
                    value = ((await cdp.call('Runtime.evaluate', {
                        'expression': expression,
                        'contextId': context['id'],
                        'returnByValue': True})).get('result') or {}).get('value')
                    if isinstance(value, dict) and value.get('ok'):
                        return value
        except (OSError, asyncio.TimeoutError, RuntimeError,
                websockets.exceptions.WebSocketException) as exc:
            errors.append(f'{(target.get("url") or "")[:40]}: {exc}')
    raise RuntimeError('lobby not found: ' + ' | '.join(errors[-2:]))


# --- popup probe ------------------------------------------------------------

def probe_js(user_name):
    return r"""(() => {
  const s = angular.element(document.body).scope();
  if (!s || !s.info || !s.info.name) return {scopeReady: false};
  const vis = (sel) => { const e = document.querySelector(sel);
                         return !!e && e.style.display !== 'none'; };
  let my = null;
  const name = """ + json.dumps(user_name or '') + r""";
  for (const p of (s.players || [])) {
    if (p.state && p.state.name === name) {
      my = {pos: p.pos, stack: p.state.balance};
      break;
    }
  }
  return {scopeReady: true, name: s.info.name,
          meSeated: !!(s.me && s.me.index != null),
          buyinVisible: vis('.buyin-dialog'),
          connecting: vis('.connection-problem'),
          my: my};
})()"""


BUYIN_JS = r"""(() => {
  const s = angular.element(document.body).scope();
  if (!s) return {sent: false, error: 'no scope'};
  if (s.me && s.me.index != null) return {sent: false, seated: true};
  const bd = document.querySelector('.buyin-dialog');
  if (!bd || bd.style.display === 'none') return {sent: false, error: 'buy-in dialog is not visible'};
  if (typeof s.doBuyIn !== 'function') return {sent: false, error: 'doBuyIn unavailable'};
  if (!s.buyIn || s.buyIn.min == null) return {sent: false, error: 'buy-in dialog has no limits'};
  const min = s.buyIn.min, max = s.buyIn.max;
  let amount = s.buyIn.amount != null ? s.buyIn.amount : min;
  const want = %(want)s;
  if (want != null && min !== max) {
    amount = Math.min(max, Math.max(min, Math.floor(want * 100) / 100));
    s.buyIn.amount = amount;
  }
  s.buyIn.amount = amount;
  s.doBuyIn(true);
  return {sent: true, amount: amount, min: min, max: max};
})()"""

JOIN_JS = r"""(() => {
  const s = angular.element(document.body).scope();
  if (!s || typeof s.joinRoom !== 'function') return {ok: false, error: 'lobby scope not ready'};
  s.joinRoom(%s);
  return {ok: true};
})()"""

USERNAME_JS = r"""(() => {
  const form = document.forms['roomWindowForm'];
  const field = form && form.querySelector('[name=UserName]');
  return {ok: !!(field && field.value), userName: field ? field.value : null};
})()"""


async def popup_probes(user_name):
    """Probe every open room popup once. Yields (target, probe-or-None)."""
    results = []

    async def one(target):
        try:
            return target, await eval_js(target, probe_js(user_name))
        except (OSError, asyncio.TimeoutError, RuntimeError,
                websockets.exceptions.WebSocketException):
            return target, None

    targets = room_targets()
    if targets:
        results = await asyncio.gather(*(one(t) for t in targets))
    return results


async def find_popup(name, user_name):
    for target, probe in await popup_probes(user_name):
        if probe and probe.get('name') == name:
            return target
    return None


class TableWatch:
    """Per-table state machine."""

    def __init__(self, name):
        self.name = name
        self.stack = None            # last seen seat stack (table currency)
        self.last_seen = 0.0         # last time the popup was seen alive
        self.last_seated = 0.0       # last time our name was on a seat
        self.broken_since = None     # when the current broken condition began
        self.episode = None          # {'attempts': n, 'nextAttempt': ts,
                                     #  'forgotten': bool}
        self.busy = False            # a reseat attempt is in flight

    def to_json(self):
        return {'stack': self.stack, 'lastSeen': self.last_seen,
                'lastSeated': self.last_seated, 'episode': self.episode}

    def from_json(self, data):
        self.stack = data.get('stack')
        self.last_seen = data.get('lastSeen') or 0.0
        self.last_seated = data.get('lastSeated') or 0.0
        self.episode = data.get('episode')


def classify(watch, probe, now):
    """Return 'seated', 'broken:<why>' or 'alive' for one popup probe."""
    if not probe or not probe.get('scopeReady'):
        return _mark(watch, 'scope', SCOPE_DEAD_GRACE, now)
    if probe.get('buyinVisible'):
        return 'broken:buyin-dialog'
    if not probe.get('my'):
        missed = _mark(watch, 'seat-missing', SEAT_MISSING_GRACE, now)
        if missed != 'alive':
            return missed
        if probe.get('connecting'):
            return _mark(watch, 'connecting', CONNECTION_GRACE, now)
        return 'alive'
    watch.broken_since = None
    return 'seated'


def _mark(watch, why, grace, now):
    if watch.broken_since is None:
        watch.broken_since = now
    if now - watch.broken_since >= grace:
        return f'broken:{why}'
    return 'alive'


_episode_tasks = set()


def schedule_episode(watch, reason, now, user_name):
    task = asyncio.get_running_loop().create_task(
        start_episode(watch, reason, now, user_name))
    _episode_tasks.add(task)
    task.add_done_callback(_episode_tasks.discard)


async def start_episode(watch, reason, now, user_name):
    """Run one reseat attempt; schedule the retry or forget on failure."""
    if watch.busy:
        return
    episode = watch.episode or {}
    if episode.get('forgotten'):
        return
    attempts = episode.get('attempts', 0)
    next_at = episode.get('nextAttempt')
    if attempts >= 2:
        watch.episode = {'attempts': attempts, 'forgotten': True}
        log(f'table {watch.name!r} forgotten after {attempts} failed attempts')
        return
    if attempts == 1 and next_at and now < next_at:
        return  # inside the 2-minute waiting slot
    watch.busy = True
    try:
        ok = await attempt_reseat(watch, f'{reason} try{attempts + 1}', user_name)
    finally:
        watch.busy = False
    if ok:
        watch.episode = None
        watch.broken_since = None
        log(f'table {watch.name!r} is back in play')
        return
    attempts += 1
    if attempts >= 2:
        watch.episode = {'attempts': attempts, 'forgotten': True}
        log(f'table {watch.name!r} forgotten after {attempts} failed attempts')
    else:
        watch.episode = {'attempts': attempts,
                         'nextAttempt': time.time() + RETRY_DELAY}
        log(f'table {watch.name!r} retry scheduled in {RETRY_DELAY:.0f}s')


async def attempt_reseat(watch, reason, user_name):
    log(f'RESEAT table={watch.name!r} {reason} lastStack={watch.stack}')
    target = await find_popup(watch.name, user_name)
    if target is not None:
        try:
            probe = await eval_js(target, probe_js(user_name))
        except (OSError, asyncio.TimeoutError, RuntimeError,
                websockets.exceptions.WebSocketException):
            probe = None
        if probe and probe.get('my'):
            log('  seat is still present on the popup; verifying only')
            return await verify_seat(watch, user_name)
        if probe and probe.get('buyinVisible'):
            result = await eval_js(target, BUYIN_JS % {'want': json.dumps(watch.stack)})
            log(f'  buy-in confirm: {json.dumps(result)}')
            if result.get('sent') or result.get('seated'):
                return await verify_seat(watch, user_name)
            log(f'  buy-in not sent: {result.get("error")}')
            return False
        # seatless popup without a dialog: close it so joinRoom opens a fresh one
        try:
            async with CdpSession(_browser_ws()) as cdp:
                await cdp.call('Target.closeTarget', {'targetId': target['id']})
            log('  closed popup for a fresh reopen')
            await asyncio.sleep(1.5)
        except (OSError, RuntimeError) as exc:
            log(f'  close popup failed: {exc}')
    try:
        value = await eval_lobby(JOIN_JS % json.dumps(watch.name))
        log(f'  joinRoom sent from lobby ({json.dumps(value)})')
    except (RuntimeError, OSError) as exc:
        log(f'  joinRoom failed: {exc}')
        return False
    deadline = time.monotonic() + OPEN_WAIT_SECONDS
    popup = None
    while time.monotonic() < deadline and popup is None:
        await asyncio.sleep(2.0)
        popup = await find_popup(watch.name, user_name)
    if popup is None:
        log('  reopened popup did not appear in time')
        return False
    bought = False
    deadline = time.monotonic() + DIALOG_WAIT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(1.5)
        try:
            probe = await eval_js(popup, probe_js(user_name))
        except (OSError, asyncio.TimeoutError, RuntimeError,
                websockets.exceptions.WebSocketException):
            continue
        if not probe or not probe.get('scopeReady'):
            continue
        if probe.get('my'):
            bought = True  # seated without needing the dialog
            break
        if probe.get('buyinVisible'):
            result = await eval_js(popup,
                                   BUYIN_JS % {'want': json.dumps(watch.stack)})
            log(f'  reopen buy-in: {json.dumps(result)}')
            bought = bool(result.get('sent') or result.get('seated'))
            break
    if not bought:
        log('  no buy-in dialog and no seat after reopen')
        return False
    return await verify_seat(watch, user_name)


async def verify_seat(watch, user_name):
    deadline = time.monotonic() + VERIFY_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(2.0)
        target = await find_popup(watch.name, user_name)
        if not target:
            continue
        try:
            probe = await eval_js(target, probe_js(user_name))
        except (OSError, asyncio.TimeoutError, RuntimeError,
                websockets.exceptions.WebSocketException):
            continue
        if probe and probe.get('my') and (probe['my'].get('stack') or 0) > 0:
            log(f'  seat confirmed table={watch.name!r} '
                f"stack={probe['my'].get('stack')} pos={probe['my'].get('pos')}")
            return True
    log(f'  seat NOT confirmed within {VERIFY_SECONDS:.0f}s table={watch.name!r}')
    return False


_browser_ws_cache = None


def _browser_ws():
    global _browser_ws_cache
    if not _browser_ws_cache:
        data = json.load(urllib.request.urlopen(CDP_VERSION_URL, timeout=5))
        _browser_ws_cache = data['webSocketDebuggerUrl']
    return _browser_ws_cache


async def cycle(watch_by_name, user_name):
    now = time.time()
    open_names = set()
    for target, probe in await popup_probes(user_name):
        if not probe or not probe.get('scopeReady') or not probe.get('name'):
            continue  # loading popups: leave them alone this cycle
        name = probe['name']
        open_names.add(name)
        watch = watch_by_name.get(name)
        if watch is None:
            watch = TableWatch(name)
            watch_by_name[name] = watch
            if probe.get('my'):
                log(f'tracking new table {name!r}')
            else:
                log(f'tracking new table {name!r} (not seated yet; '
                    'watching only)')
        watch.last_seen = now
        if probe.get('my'):
            stack = probe['my'].get('stack')
            if stack and stack > 0:
                watch.stack = stack
            watch.last_seated = now
            watch.broken_since = None
            if watch.episode:
                log(f'table {name!r} seated again; drop episode closed')
                watch.episode = None
        if probe.get('my'):
            continue  # seated: nothing to do
        # not seated on an open popup
        known = watch.stack is not None and watch.last_seated > 0
        if known and not watch.busy and \
                not (watch.episode or {}).get('forgotten'):
            status = classify(watch, probe, now)
            if status.startswith('broken:'):
                schedule_episode(watch, status.split(':', 1)[1], now, user_name)
        elif known and (watch.episode or {}).get('nextAttempt') and \
                not watch.busy and \
                now >= watch.episode['nextAttempt'] and \
                not (watch.episode or {}).get('forgotten'):
            schedule_episode(watch, 'retry-slot', now, user_name)
    # popups that vanished
    for name, watch in watch_by_name.items():
        if name in open_names or watch.busy:
            continue
        if (watch.stack or 0) <= 0 or not watch.last_seated:
            continue
        if (watch.episode or {}).get('forgotten'):
            continue
        if watch.episode and watch.episode.get('nextAttempt') \
                and now < watch.episode['nextAttempt']:
            continue
        if now - watch.last_seen <= STARTUP_FRESH:
            schedule_episode(watch, 'popup-closed', now, user_name)


async def refresh_user_name(state, user_name):
    if user_name:
        return user_name
    try:
        value = await eval_lobby(USERNAME_JS)
        if value.get('userName'):
            log(f"account name discovered: {value['userName']!r}")
            state['userName'] = value['userName']
            return value['userName']
    except (RuntimeError, OSError):
        pass
    return None


async def run():
    state = load_state()
    watch_by_name = {}
    for name, data in (state.get('tables') or {}).items():
        watch = TableWatch(name)
        watch.from_json(data)
        watch_by_name[name] = watch
    user_name = state.get('userName')
    log(f'watcher started: account={user_name!r} tables={list(watch_by_name)}')
    while True:
        started = time.monotonic()
        try:
            user_name = await refresh_user_name(state, user_name)
            await cycle(watch_by_name, user_name)
        except Exception as exc:  # never die: log and keep looping
            log(f'cycle error: {exc!r}')
        state['tables'] = {name: w.to_json() for name, w in watch_by_name.items()}
        try:
            save_state(state)
        except OSError as exc:
            log(f'state save failed: {exc}')
        await asyncio.sleep(max(0.0, POLL_SECONDS - (time.monotonic() - started)))


def main():
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
