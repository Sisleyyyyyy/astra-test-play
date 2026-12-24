#!/usr/bin/env python3
"""Local poker table-state and action API driven by Chrome DevTools Protocol."""

import argparse
import asyncio
import collections
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import threading
import time
import urllib.request
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import websockets

import adjarabet_state

DEBUG_URL = os.environ.get('POKER_CDP_URL', 'http://127.0.0.1:9333/json/list')
# Multi-site: every configured CDP endpoint's targets are merged into one API.
# POKER_CDP_URLS (comma-separated) wins; otherwise POKER_CDP_URL (single,
# legacy); otherwise both the leader and adjarabet Chrome instances.
DEBUG_URLS = [u.strip() for u in os.environ.get(
    'POKER_CDP_URLS',
    DEBUG_URL if os.environ.get('POKER_CDP_URL') else
    'http://127.0.0.1:9333/json/list,http://127.0.0.1:9334/json/list').split(',') if u.strip()]
# URL fragments that identify a poker-room page target per site.
ROOM_TARGET_MARKERS = [m.strip() for m in
                       os.environ.get('POKER_ROOM_MARKERS',
                                      '/room.jsp,adjarabetnewpokerapp').split(',') if m.strip()]
# Adjarabet's poker client is the WebSocket-driven "new poker app"; its target
# is recognised by this fragment and served by the adjarabet_state adapter.
ADJARABET_MARKER = 'adjarabetnewpokerapp'
# The credential lives outside .hermes/cache/scratch: that directory is pruned
# after 24h idle, and a missing token file made the API silently rotate to a
# fresh random key, locking the Windows client out with HTTP 401.
TOKEN_PATH = os.environ.get('POKER_API_KEY_FILE', '/home/linuxuser/.hermes/poker-api-token.txt')
TOKEN_LEGACY_PATH = os.environ.get('POKER_API_KEY_FILE_LEGACY', '/home/linuxuser/.hermes/cache/scratch/poker-api-token.txt')
ACTION_LOCK = threading.Lock()

# Idempotent retries: a client that replays a command with the same requestId
# (e.g. after a timeout) gets the original receipt back instead of a second
# click. Bounded and short-lived so it never grows without limit.
IDEMPOTENCY_LOCK = threading.Lock()
IDEMPOTENCY_TTL_SECONDS = 120.0
IDEMPOTENCY_MAX_ENTRIES = 256
_IDEMPOTENCY_CACHE = collections.OrderedDict()  # (tableId, requestId) -> (monotonic ts, receipt)

STATE_KEYS = [
    'dialog', 'options', 'me', 'table', 'rabbit', 'info', 'tt', 'players',
    'dealer', 'buyInSlider', 'buyIn', 'raise', 'jackpot', 'buttons', 'smiles',
    'showChat', 'canUseChat', 'timeBank', 'buyInInfo', 'precision', 'stat',
    'calculator', 'actionSoundOn', 'waitingCount', 'waitListPosition', 'playersCount'
]

STATE_JS = r"""(() => {
 const s=angular.element(document.body).scope();
 if(!s) return {open:false,error:'GameController scope not found'};
 const raw={};
 for(const k of %s) {
   try { raw[k]=JSON.parse(angular.toJson(s[k])); }
   catch(e) { raw[k]={serializationError:String(e)}; }
 }
 return {open:true,hand:s.info&&s.info.hand,raw};
})()""" % json.dumps(STATE_KEYS)

ACTION_JS = r"""(() => {
 const s=angular.element(document.body).scope();
 const command=%s;
 if(!s.me.buttons || !s.me.buttons.fold) return {sent:false,error:'Table is not actionable'};
 if(command.amount == null) s.buttonClick(command.action);
 else s.buttonClick(command.action,command.amount);
 return {sent:true,action:command.action,amount:command.amount};
})()"""

SIT_OUT_JS = r"""(() => {
 const s=angular.element(document.body).scope();
 const value=%s;
 if(!s.buttons || !('sitOutNH' in s.buttons)) return {sent:false,error:'Sit-out-next-hand control is not available'};
 if(s.me == null || s.me.index == null) return {sent:false,error:'Solver seat is not occupied'};
 s.buttons.sitOutNH=!!value;
 s.buttonClick('afk',!!value);
 return {sent:true,sitOutNextHand:!!value};
})()"""

REBUY_JS = r"""(() => {
 const s=angular.element(document.body).scope();
 const amount=%s;
 if(s.me == null || s.me.index == null) return {sent:false,error:'Solver seat is not occupied'};
 if(s.info && s.info.tournament) return {sent:false,error:'Rebuy is available only on non-tournament play tables'};
 if(s.buyInInfo == null || s.buyInInfo.type !== 0) return {sent:false,error:'Buy-in control is not in play-chip mode'};
 if(typeof s.doBuyIn !== 'function') return {sent:false,error:'Buy-in control is unavailable'};
 s.buyIn.amount=amount;
 s.doBuyIn(true);
 return {sent:true,amount:amount};
})()"""

TOURNAMENT_REBUY_JS = r"""(() => {
 const s=angular.element(document.body).scope();
 const count=%s;
 if(s.me == null || s.me.index == null) return {sent:false,error:'Solver seat is not occupied'};
 if(s.info == null || !s.info.tournament) return {sent:false,error:'Tournament rebuy is available only on tournament tables'};
 const info=s.buyInInfo;
 if(!info || (info.type !== 1 && info.type !== 2)) return {sent:false,error:'Tournament rebuy is not currently available'};
 if(typeof s.doReBuy !== 'function') return {sent:false,error:'Tournament rebuy control is unavailable'};
 if(count > 1) s.doReBuy(true, count); else s.doReBuy(true);
 return {sent:true,count:count};
})()"""

# ---------------------------------------------------------------------------
# Read-only hand history recorder.
#
# A background loop re-reads each table's state at a short interval and diffs
# consecutive snapshots into a sequenced feed of public events: blinds, bets,
# calls, raises, folds, checks, board streets, showdown reveals, awards and the
# derived rake. It never clicks, never changes seats and never touches private
# hole cards: only cards the table itself turned open (community cards and
# showdown reveals) are recorded.
# ---------------------------------------------------------------------------

HISTORY_DIR = os.environ.get('POKER_HISTORY_DIR',
    os.path.join(os.path.dirname(os.path.abspath(__file__)), 'history'))
HISTORY_POLL_SECONDS = float(os.environ.get('POKER_HISTORY_POLL', '0.5'))
HISTORY_MAX_EVENTS = int(os.environ.get('POKER_HISTORY_MAX_EVENTS', '20000'))
HISTORY_MAX_HANDS = int(os.environ.get('POKER_HISTORY_MAX_HANDS', '300'))
HISTORY_FILE_MAX_BYTES = int(os.environ.get('POKER_HISTORY_FILE_MAX_BYTES', str(32 * 1024 * 1024)))
HISTORY_DEFAULT_LIMIT = 500
HISTORY_MAX_LIMIT = 5000

# After submitting an action the client applies it asynchronously: a single
# fixed sleep can read the pre-action state back. Poll instead until the sent
# action leaves the available set or the hand moves on.
ACTION_CONFIRM_TIMEOUT_SECONDS = 2.0
ACTION_CONFIRM_INTERVAL_SECONDS = 0.25

# Second-site pacing: actions execute immediately, except a fixed 2s pause on
# every action when the pot at decision time is above 30 BB.
ADJARABET_POT_DELAY_SECONDS = 2.0

# Humanized action pacing: the model solver answers in well under a second, so
# the API adds a theatrical delay before executing. Non-fold actions get a
# uniform 0-2s pause; a big pot (above 30 BB) adds roughly 5s to every action,
# fold included, because those decisions deserve visible deliberation.
HUMANIZED_DELAY_MAX_SECONDS = 2.0
POT_HUMANIZED_THRESHOLD_BB = 30.0
POT_HUMANIZED_DELAY_SECONDS = (4.0, 6.0)

# Server-side decision log: every submitted command gets a monotonic id and a
# JSONL record, independent of the recorder's inferred history events.
DECISIONS_LOCK = threading.Lock()
_decision_seq = 0

RECORDERS = {}
RECORDERS_LOCK = threading.Lock()

STREET_BY_BOARD_COUNT = {0: 'preflop', 3: 'flop', 4: 'turn', 5: 'river'}


def round6(value):
    return round(value, 6)


_NAME_CURRENCY_RE = re.compile(
    r'(?i)(?<![0-9A-Za-z])(?:₾|gel|lari|usd|usdt|eur|rub)(?![0-9A-Za-z])')
_CURRENCY_SYMBOL_RE = re.compile(r'[\u20be]')  # currency sign, any position


def scrub_currency_text(text):
    """Replace currency tokens in any API string with 'chips' (play chips only)."""
    if not isinstance(text, str):
        return text
    cleaned = _CURRENCY_SYMBOL_RE.sub('chips', text)
    return _NAME_CURRENCY_RE.sub('chips', cleaned)


def scrub_currency(node):
    """Recursively rewrite currency tokens in every string of an API payload."""
    if isinstance(node, dict):
        return {key: scrub_currency(value) for key, value in node.items()}
    if isinstance(node, list):
        return [scrub_currency(item) for item in node]
    if isinstance(node, str):
        return scrub_currency_text(node)
    return node


def play_chip_name(name):
    """Rewrite currency tokens in a table/tournament name as play chips.

    Names may carry a currency word; model-facing
    output must never show money, so the token becomes 'chips' and keeps the
    rest of the name (the table label the operator looks for).
    """
    if not isinstance(name, str):
        return name
    return re.sub(r'\s+', ' ', scrub_currency_text(name)).strip()


def _bubble_amount(text):
    """Parse the numeric BB amount from a localized action bubble, e.g. 'ქოლი 1 BB'."""
    if not isinstance(text, str):
        return None
    match = re.search(r'(\d+(?:[.,]\d+)?)\s*BB', text)
    if not match:
        return None
    try:
        return float(match.group(1).replace(',', '.'))
    except ValueError:
        return None


def _player_snapshot(player):
    """Extract the public fields the recorder needs from one seat entry."""
    action = player.get('action') or {}
    seat_state = player.get('state') or {}
    text = (action.get('text') or {}).get('text1')
    cards = [c.get('card') for c in ((player.get('cards') or {}).get('cards') or [])
             if c.get('card') and c.get('open')]
    return {
        'name': seat_state.get('name'),
        'balance': seat_state.get('balance', player.get('balance')),
        'bet': seat_state.get('bet'),
        'cardsCount': seat_state.get('cardsCount'),
        'cardsOpen': bool((player.get('cards') or {}).get('cardsOpen')),
        'openCards': cards,
        'bubbleType': action.get('type'),
        'bubbleText': text,
        'bubbleShow': bool(action.get('show')),
    }


class TableHistory:
    """Per-table event recorder fed by consecutive read_state() snapshots."""

    def __init__(self, table_id):
        self.table_id = table_id
        self.name = None
        self.lock = threading.RLock()
        self.seq = 0
        self.events = collections.deque(maxlen=HISTORY_MAX_EVENTS)
        self.hands = collections.OrderedDict()  # hand -> {'summary':…, 'events': […]}
        self.current_hand = None
        self.hand_started = None  # aware datetime of first observation of the hand
        self.hand_partial = False  # the hand was already in progress at first observation
        self.max_pot = None       # highest mainPot observed during the live hand
        self.last = None          # previous snapshot
        self.persist_path = None
        self.persist_writes = 0
        self._load()

    # -- persistence --------------------------------------------------------
    def _persist_file(self):
        if self.persist_path is None:
            directory = HISTORY_DIR
            os.makedirs(directory, exist_ok=True)
            self.persist_path = os.path.join(directory, f'{self.table_id}.jsonl')
        return self.persist_path

    def _persist(self, event):
        path = self._persist_file()
        try:
            if self.persist_writes % 500 == 0 and os.path.exists(path) \
                    and os.path.getsize(path) > HISTORY_FILE_MAX_BYTES:
                rotated = path + '.1'
                if os.path.exists(rotated):
                    os.remove(rotated)
                os.replace(path, rotated)
                self.persist_writes = 0
            with open(path, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(event, ensure_ascii=False, separators=(',', ':')) + '\n')
            self.persist_writes += 1
        except OSError:
            pass  # The in-memory feed stays authoritative; disk is best effort.

    def _load(self):
        path = self._persist_file()
        if not os.path.exists(path):
            return
        try:
            with open(path, encoding='utf-8') as handle:
                lines = handle.readlines()[-HISTORY_MAX_EVENTS:]
            for line in lines:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # Events persisted before tableId stamping existed are backfilled
                # here so every in-memory event identifies its table.
                event.setdefault('tableId', self.table_id)
                self.seq = max(self.seq, event.get('seq', 0))
                self.events.append(event)
                hand = event.get('hand')
                if hand is None:
                    continue
                record = self.hands.get(hand)
                if record is None:
                    record = self.hands[hand] = {'hand': hand, 'events': []}
                record['events'].append(event)
                if event.get('type') == 'hand_start':
                    record['startedTs'] = event.get('ts')
                if event.get('type') == 'hand_end':
                    record['endedTs'] = event.get('ts')
                    record['summary'] = self._summary_from_end(event)
            while len(self.hands) > HISTORY_MAX_HANDS:
                self.hands.popitem(last=False)
            self.current_hand = None  # the live hand restarts from a fresh snapshot
        except OSError:
            pass

    # -- helpers ------------------------------------------------------------
    def _emit(self, etype, ts, hand=None, **fields):
        self.seq += 1
        event = {'seq': self.seq, 'type': etype, 'ts': ts,
                 'hand': hand if hand is not None else self.current_hand,
                 'tableId': self.table_id}
        event.update(fields)
        self.events.append(event)
        record = self.hands.get(event['hand'])
        if record is not None:
            record['events'].append(event)
        self._persist(event)
        return event

    def _street(self, board_count):
        return STREET_BY_BOARD_COUNT.get(board_count, f'board{board_count}')

    def _tms(self, ts):
        if not self.hand_started:
            return None
        try:
            start = datetime.fromisoformat(self.hand_started)
            now = datetime.fromisoformat(ts)
            return int((now - start).total_seconds() * 1000)
        except ValueError:
            return None

    def _summary_from_end(self, event):
        return {
            'hand': event.get('hand'),
            'endedTs': event.get('ts'),
            'pot': event.get('pot'),
            'rake': event.get('rake'),
            'awards': event.get('awards'),
            'contributed': event.get('contributed'),
            'board': event.get('board'),
            'showdown': event.get('showdown'),
            'durationMs': event.get('durationMs'),
            'partial': bool(event.get('partial')),
        }

    # -- main entry point ---------------------------------------------------
    def process(self, state):
        with self.lock:
            self._process(state)

    def _process(self, state):
        raw = state.get('raw') or {}
        info = raw.get('info') or {}
        if info.get('name'):
            self.name = play_chip_name(info.get('name'))
        table = raw.get('table') or {}
        board = [c.get('card') for c in ((table.get('cards') or {}).get('cards') or [])
                 if c.get('card') and c.get('open')]
        snapshot = {
            'ts': state.get('timestamp'),
            'hand': state.get('hand'),
            'pot': table.get('mainPot'),
            'dealer': raw.get('dealer'),
            'sb': info.get('min'),
            'bb': info.get('max'),
            'board': board,
            'players': {},
        }
        for player in raw.get('players') or []:
            if not player.get('exists') or player.get('pos') is None:
                continue
            snapshot['players'][player['pos']] = _player_snapshot(player)

        if snapshot['pot'] is not None:
            self.max_pot = round6(max(self.max_pot or 0, snapshot['pot']))

        previous = self.last
        if previous is not None and previous['hand'] == snapshot['hand']:
            self._mid_hand(previous, snapshot)
        else:
            partial = previous is None
            if previous is not None:
                self._end_hand(previous, snapshot)
            self._start_hand(snapshot, partial)
        self.last = snapshot

    def _start_hand(self, snapshot, partial):
        self.current_hand = snapshot['hand']
        self.hand_started = snapshot['ts']
        self.hand_partial = bool(partial)
        self.max_pot = snapshot['pot']
        players = []
        for pos, p in sorted(snapshot['players'].items()):
            balance = p.get('balance') or 0
            bet = p.get('bet') or 0
            p['contributions'] = round6(bet)
            p['startStack'] = round6(balance + bet)
            p['streetOpen'] = 0  # the posted blind belongs to the current street
            p['streetMax'] = round6(bet)
            players.append({'pos': pos, 'name': p.get('name'), 'stack': round6(balance + bet)})
        record = self.hands.get(self.current_hand) or {'hand': self.current_hand, 'events': []}
        record['events'] = []
        record['startedTs'] = snapshot['ts']
        self.hands[self.current_hand] = record
        while len(self.hands) > HISTORY_MAX_HANDS:
            self.hands.popitem(last=False)
        self._emit('hand_start', snapshot['ts'], hand=self.current_hand,
                   table=self.name, sb=snapshot['sb'], bb=snapshot['bb'],
                   dealerPos=snapshot['dealer'], players=players, partial=partial)
        if not partial and not snapshot['board']:
            posts = []
            for pos, p in sorted(snapshot['players'].items()):
                bet = p.get('bet') or 0
                if bet <= 0:
                    continue
                if snapshot['bb'] is not None and abs(bet - snapshot['bb']) < 1e-9:
                    blind = 'bb'
                elif snapshot['sb'] is not None and abs(bet - snapshot['sb']) < 1e-9:
                    blind = 'sb'
                else:
                    blind = 'post'
                posts.append({'pos': pos, 'name': p.get('name'), 'amount': bet, 'blind': blind})
            if posts:
                self._emit('blinds', snapshot['ts'], posts=posts)

    def _end_hand(self, previous, snapshot):
        hand = previous['hand']
        awards = []
        contributed = []
        total_in = 0.0
        total_out = 0.0
        showdown = []
        for pos, p in sorted(previous['players'].items()):
            # A bet that was called and swept inside one observation gap is
            # recovered through the per-street high-water mark.
            effective = round6(max(p.get('contributions') or 0,
                                   (p.get('streetOpen') or 0) + (p.get('streetMax') or 0)))
            entry = {'pos': pos, 'name': p.get('name'), 'amount': effective}
            contributed.append(entry)
            total_in += effective
            after = snapshot['players'].get(pos)
            if after is None:
                award = None  # seat left before the next hand; award not derivable
            else:
                final_stack = round6((after.get('balance') or 0) + (after.get('bet') or 0))
                award = round6(final_stack - (p.get('startStack') or 0) + effective)
            if award is not None:
                awards.append({'pos': pos, 'name': p.get('name'), 'amount': award})
                total_out += award
            if p.get('cardsCount') and p.get('cardsOpen') and p.get('openCards'):
                showdown.append({'pos': pos, 'name': p.get('name'), 'cards': p['openCards']})
        rake = round6(total_in - total_out)
        if -0.01 < rake < 0:
            rake = 0  # floating-point noise only
        try:
            started = datetime.fromisoformat(self.hand_started or snapshot['ts'])
            duration = int((datetime.fromisoformat(snapshot['ts']) - started).total_seconds() * 1000)
        except ValueError:
            duration = None
        event = self._emit('hand_end', snapshot['ts'], hand=hand,
                           pot=self.max_pot, awards=awards, rake=rake,
                           contributed=contributed, board=previous.get('board'),
                           showdown=showdown, durationMs=duration,
                           partial=self.hand_partial)
        record = self.hands.get(hand)
        if record is not None:
            record['endedTs'] = snapshot['ts']
            record['summary'] = self._summary_from_end(event)
        self.current_hand = None
        self.hand_started = None
        self.hand_partial = False

    def _mid_hand(self, previous, snapshot):
        board_before = previous.get('board') or []
        board_after = snapshot.get('board') or []
        board_grew = len(board_after) > len(board_before)
        street_after = self._street(len(board_after))
        if board_grew:
            self._emit('street', snapshot['ts'], street=street_after, cards=board_after[len(board_before):])
        max_bet_before = max([p.get('bet') or 0 for p in previous['players'].values()] or [0])
        prev_bet_sum = sum(p.get('bet') or 0 for p in previous['players'].values())
        # After the pot is awarded mainPot reads 0/null while the hand id has not
        # changed yet; bubble/card changes in that window are muck noise, not actions.
        post_award = snapshot.get('pot') is None or (
            (snapshot.get('pot') or 0) == 0 and prev_bet_sum > 0 and not board_grew)
        for pos, p in snapshot['players'].items():
            previous_player = previous['players'].get(pos)
            if previous_player is None:
                self._emit('seat', snapshot['ts'], pos=pos, name=p.get('name'), change='sit')
                bet = p.get('bet') or 0
                p['contributions'] = round6(bet)
                p['startStack'] = round6((p.get('balance') or 0) + bet)
                p['streetOpen'] = 0
                p['streetMax'] = round6(bet)
                continue
            p['startStack'] = previous_player.get('startStack')
            bet_before = previous_player.get('bet') or 0
            bet_after = p.get('bet') or 0
            delta = round6(bet_after - bet_before)
            prev_open = round6(previous_player.get('streetOpen') or 0)
            prev_max = round6(previous_player.get('streetMax') or 0)
            prev_contrib = round6(previous_player.get('contributions') or 0)
            bubble = {'type': p.get('bubbleType'), 'text': p.get('bubbleText')}
            bubble_before = {'type': previous_player.get('bubbleType'), 'text': previous_player.get('bubbleText')}
            emitted = None
            if board_grew:
                # Street rolled over: settle the previous street with its
                # high-water mark, then open a fresh street ledger.
                settled = round6(max(prev_contrib, prev_open + prev_max))
                p['contributions'] = settled
                p['streetOpen'] = settled
                p['streetMax'] = round6(bet_after)
            elif delta > 0:
                p['contributions'] = round6(prev_contrib + delta)
                p['streetMax'] = round6(max(prev_max, bet_after))
                p['streetOpen'] = prev_open
            else:
                p['contributions'] = prev_contrib
                p['streetMax'] = round6(max(prev_max, bet_after))
                p['streetOpen'] = prev_open
                if prev_bet_sum > 0 and bet_before > 0 and bet_after == 0 \
                        and (snapshot.get('pot') or 0) >= (previous.get('pot') or 0):
                    # Sweep: street bets moved into the pot. Settle the ledger so
                    # chips only seen as a bet decrease are still counted.
                    settled = round6(max(p['contributions'], p['streetOpen'] + p['streetMax']))
                    p['contributions'] = settled
                    p['streetOpen'] = settled
                    p['streetMax'] = 0
                elif bubble != bubble_before:
                    # A call that lands in the same gap as the sweep leaves the
                    # observed bet unchanged; the green bubble's amount recovers it.
                    amount = _bubble_amount(bubble.get('text'))
                    if p.get('bubbleType') == 3 and amount is not None:
                        floor = round6(p['streetOpen'] + round6(bet_before + amount))
                        p['contributions'] = max(p['contributions'], floor)
            if board_grew and delta <= 0 and bubble != bubble_before:
                # Same recovery across a street transition (call + sweep + new
                # street inside one gap): only add what the high-water mark missed.
                amount = _bubble_amount(bubble.get('text'))
                if p.get('bubbleType') == 3 and amount is not None:
                    missed = round6(bet_before + amount - prev_max)
                    if missed > 0:
                        p['contributions'] = round6(p['contributions'] + missed)
            if delta > 0:
                call_needed = round6(max_bet_before - bet_before)
                is_bb = snapshot['bb'] is not None and abs(delta - snapshot['bb']) < 1e-9
                is_sb = snapshot['sb'] is not None and abs(delta - snapshot['sb']) < 1e-9
                if street_after == 'preflop' and max_bet_before <= 0 and (is_bb or is_sb):
                    emitted = self._emit('blinds', snapshot['ts'], posts=[{
                        'pos': pos, 'name': p.get('name'), 'amount': delta,
                        'blind': 'bb' if is_bb else 'sb'}])
                else:
                    if delta <= call_needed:
                        kind = 'call'
                    elif max_bet_before <= 0:
                        kind = 'bet'
                    else:
                        kind = 'raise'
                    if (p.get('balance') or 0) <= 0:
                        kind = 'allIn'
                    emitted = self._emit('action', snapshot['ts'], pos=pos, name=p.get('name'), action=kind,
                                         street=street_after, bet=bet_after, added=delta,
                                         total=p.get('contributions'),
                                         allIn=((p.get('balance') or 0) <= 0),
                                         pot=snapshot.get('pot'), label=bubble.get('text'))
            elif not post_award and bubble != bubble_before:
                if p.get('bubbleType') == 1:
                    emitted = self._emit('action', snapshot['ts'], pos=pos, name=p.get('name'), action='fold',
                                         street=street_after, bet=bet_after, added=0,
                                         total=p.get('contributions'),
                                         allIn=((p.get('balance') or 0) <= 0),
                                         pot=snapshot.get('pot'), label=bubble.get('text'))
                elif p.get('bubbleType') == 3 and p.get('bubbleShow'):
                    # Green bubble with no bet increase is a check (the BB
                    # poster checks with bet > 0 too).
                    emitted = self._emit('action', snapshot['ts'], pos=pos, name=p.get('name'), action='check',
                                         street=street_after, bet=bet_after, added=0,
                                         total=p.get('contributions'),
                                         allIn=((p.get('balance') or 0) <= 0),
                                         pot=snapshot.get('pot'), label=bubble.get('text'))
            if emitted is None and not post_award and previous_player.get('cardsCount') and not p.get('cardsCount'):
                # Hole cards removed without a bubble change: a fold caught between polls.
                self._emit('action', snapshot['ts'], pos=pos, name=p.get('name'), action='fold',
                           street=street_after, bet=bet_after, added=0,
                           total=p.get('contributions'),
                           allIn=((p.get('balance') or 0) <= 0),
                           pot=snapshot.get('pot'), label=bubble.get('text'))
            elif p.get('cardsOpen') and p.get('openCards') and not previous_player.get('cardsOpen'):
                self._emit('showcards', snapshot['ts'], pos=pos, name=p.get('name'), cards=p['openCards'])
        for pos in previous['players']:
            if pos not in snapshot['players']:
                left = previous['players'][pos]
                self._emit('seat', snapshot['ts'], pos=pos, name=left.get('name'), change='leave')

    # -- read accessors -----------------------------------------------------
    def events_since(self, since=0, limit=HISTORY_DEFAULT_LIMIT):
        with self.lock:
            selected = [e for e in self.events if e['seq'] > (since or 0)]
            if limit is not None:
                selected = selected[:max(0, limit)]
            return {
                'tableId': self.table_id,
                'table': self.name,
                'amountUnit': 'BB',
                'lastSeq': self.seq,
                'nextSince': selected[-1]['seq'] if selected else (since or 0),
                'hasMore': bool(selected) and selected[-1]['seq'] < self.seq,
                'events': selected,
            }

    def hands_list(self, limit=50):
        with self.lock:
            summaries = []
            for record in reversed(self.hands.values()):
                summary = record.get('summary')
                if summary is None:
                    continue
                summaries.append(summary)
                if len(summaries) >= max(1, limit):
                    break
            return {
                'tableId': self.table_id,
                'table': self.name,
                'amountUnit': 'BB',
                'handCount': len(summaries),
                'hands': summaries,
            }

    def hand_detail(self, hand):
        with self.lock:
            record = self.hands.get(hand)
            if record is None:
                return None
            return {
                'tableId': self.table_id,
                'table': self.name,
                'amountUnit': 'BB',
                'hand': hand,
                'startedTs': record.get('startedTs'),
                'endedTs': record.get('endedTs'),
                'summary': record.get('summary'),
                'events': list(record['events']),
            }


class AdjarabetHistory(TableHistory):
    """Recorder for second-site tables (WebSocket GameState snapshots).

    The adapter's state already carries accurate per-street bets, stacks and the
    collected pot; this recorder diffs the per-seat last-action codes (la:
    1=fold, 2=check, 3=call, 8=bet, 9=raise, 28=allIn) to emit exact actions,
    tracks cumulative contributions from real bet movements, and derives awards
    from stack changes — so rake/contributions are never inferred garbage.
    """

    def __init__(self, table_id):
        super().__init__(table_id)
        self._adj_prev = {}      # pos -> {'la': code, 'bet': street bet in BB}
        self._adj_contrib = {}   # pos -> cumulative contributed this hand (BB)
        self._adj_start = {}     # pos -> total chips at first snapshot (BB)
        self._adj_board = []

    def process(self, state):
        with self.lock:
            self._process_adj(state)

    def _process_adj(self, state):
        gs = state.get('_adjGameState') or {}
        gi = state.get('hand')
        if not gs or gi is None:
            return
        raw = state.get('raw') or {}
        info = raw.get('info') or {}
        if info.get('name'):
            self.name = play_chip_name(info.get('name'))
        table = raw.get('table') or {}
        pot = round6(table.get('mainPot') or 0)
        board = [c.get('card') for c in (table.get('cards') or {}).get('cards') or []
                 if c.get('card')]
        street = self._street(len(board))
        ts = state.get('timestamp')

        seats = {}
        for player in raw.get('players') or []:
            if player.get('exists') and player.get('pos') is not None:
                seat_state = player.get('state') or {}
                seats[player['pos']] = {
                    'name': seat_state.get('name'),
                    'stack': seat_state.get('balance') or 0,
                    'bet': seat_state.get('bet') or 0,
                    'la': seat_state.get('_la'),
                    'cards': [c.get('card') for c in (player.get('cards') or {}).get('cards') or []
                              if c.get('card')],
                }
        total_pot = round6(pot + sum(s['bet'] for s in seats.values()))

        new_hand = self.current_hand != gi
        if new_hand and self.current_hand is not None:
            self._adj_end_hand(ts, seats)
        if new_hand:
            self._adj_start_hand(gi, ts, seats, info, raw.get('dealer'),
                                 partial=self.last is None and self.current_hand is None)

        if board != self._adj_board:
            if len(board) > len(self._adj_board):
                self._emit('street', ts, street=street, cards=board[len(self._adj_board):])
            self._adj_board = board

        total_pot = round6(pot + sum(s['bet'] for s in seats.values()))
        # Accumulate real contributions from street-bet movements first: a seat's
        # bet resetting to 0 means the street was swept (those chips were already
        # counted when the bet grew), so only growth adds to the contribution.
        for pos, seat in sorted(seats.items()):
            prev_bet = (self._adj_prev.get(pos) or {}).get('bet') or 0
            grew = round6(seat['bet'] - prev_bet)
            if grew > 0:
                self._adj_contrib[pos] = round6(self._adj_contrib.get(pos, 0) + grew)
        for pos, seat in sorted(seats.items()):
            prev = self._adj_prev.get(pos)
            if prev is None or prev.get('la') == seat['la']:
                continue
            la = seat['la']
            kind = adjarabet_state.ACTION_CODES_INV.get(la)
            if kind is None:
                continue
            added = round6(seat['bet'] - (prev.get('bet') or 0))
            fields = {'pos': pos, 'name': seat['name'], 'action': kind,
                      'street': street, 'bet': seat['bet'], 'added': max(0, added),
                      'pot': total_pot, 'allIn': seat['stack'] <= 0}
            if kind in ('call', 'bet', 'raise'):
                fields['amount'] = seat['bet'] if kind != 'call' else max(0, added)
            self._emit('action', ts, **fields)
        self._adj_prev = {pos: {'la': s['la'], 'bet': s['bet']} for pos, s in seats.items()}
        self._adj_board = board
        if total_pot:
            self.max_pot = round6(max(self.max_pot or 0, total_pot))
        self.last = {'hand': gi, 'ts': ts}

    def _adj_start_hand(self, gi, ts, seats, info, dealer, partial):
        self.current_hand = gi
        self.hand_started = ts
        self.hand_partial = bool(partial)
        self.max_pot = 0
        self._adj_contrib = {}
        self._adj_start = {}
        self._adj_prev = {}
        sb, bb = info.get('min'), info.get('max')
        players = []
        posts = []
        for pos, seat in sorted(seats.items()):
            bet = seat['bet'] or 0
            self._adj_contrib[pos] = bet
            self._adj_start[pos] = round6((seat['stack'] or 0) + bet)
            self._adj_prev[pos] = {'la': seat['la'], 'bet': bet}
            players.append({'pos': pos, 'name': seat['name'], 'stack': self._adj_start[pos]})
            if bet > 0:
                if bb is not None and abs(bet - bb) < 1e-9:
                    blind = 'bb'
                elif sb is not None and abs(bet - sb) < 1e-9:
                    blind = 'sb'
                else:
                    blind = 'post'
                posts.append({'pos': pos, 'name': seat['name'], 'amount': bet, 'blind': blind})
        record = self.hands.get(gi) or {'hand': gi, 'events': []}
        record['events'] = []
        record['startedTs'] = ts
        self.hands[gi] = record
        while len(self.hands) > HISTORY_MAX_HANDS:
            self.hands.popitem(last=False)
        self._emit('hand_start', ts, hand=gi, table=self.name, sb=sb, bb=bb,
                   dealerPos=dealer, players=players, partial=partial)
        if posts and not partial:
            self._emit('blinds', ts, posts=posts)
        self._adj_board = []

    def _adj_end_hand(self, ts, seats):
        hand = self.current_hand
        awards = []
        contributed = []
        total_in = 0.0
        total_out = 0.0
        showdown = []
        for pos in sorted(self._adj_prev):
            contrib = round6(self._adj_contrib.get(pos, 0))
            start = self._adj_start.get(pos, 0)
            contributed.append({'pos': pos, 'name': self._adj_prev[pos].get('name'),
                                'amount': contrib})
            total_in = round6(total_in + contrib)
            seat = seats.get(pos)
            if seat is None:
                continue  # seat left before the next hand; award not derivable
            award = round6((seat['stack'] or 0) - start + contrib)
            awards.append({'pos': pos, 'name': seat['name'], 'amount': award})
            total_out = round6(total_out + award)
            if seat['cards']:
                showdown.append({'pos': pos, 'name': seat['name'], 'cards': seat['cards']})
        rake = round6(total_in - total_out)
        if -0.01 < rake < 0:
            rake = 0
        try:
            started = datetime.fromisoformat(self.hand_started or ts)
            duration = int((datetime.fromisoformat(ts) - started).total_seconds() * 1000)
        except ValueError:
            duration = None
        event = self._emit('hand_end', ts, hand=hand, pot=self.max_pot, awards=awards,
                           rake=rake, contributed=contributed, board=self._adj_board,
                           showdown=showdown, durationMs=duration,
                           partial=self.hand_partial)
        record = self.hands.get(hand)
        if record is not None:
            record['endedTs'] = ts
            record['summary'] = self._summary_from_end(event)
        self.current_hand = None
        self.hand_started = None
        self.hand_partial = False


def get_recorder(table_id=None):
    """Return (and create if needed) the recorder for the selected table."""
    target = table_target(table_id)
    with RECORDERS_LOCK:
        recorder = RECORDERS.get(target['id'])
        if recorder is None:
            recorder = _new_recorder(target)
            RECORDERS[target['id']] = recorder
    return recorder


def _new_recorder(target):
    """Pick the recorder class by site: leader snapshots vs WebSocket GameState."""
    if ADJARABET_MARKER in target.get('url', ''):
        return AdjarabetHistory(target['id'])
    return TableHistory(target['id'])


def _scrub_history_names(payload):
    """Rewrite currency tokens in every recorded table name before serving.

    Events buffered before play_chip_name() existed still carry the raw site
    name carries a currency word), so scrub on the way out as well as at
    emission.
    """
    def walk(node):
        if isinstance(node, dict):
            return {key: (play_chip_name(value) if key == 'table' and isinstance(value, str)
                          else walk(value))
                    for key, value in node.items()}
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node
    return walk(payload)


async def history_events_response(table_id, since, limit):
    recorder = get_recorder(table_id)
    if recorder.last is None:
        # Fresh recorder: take one immediate read so the endpoint is never empty.
        try:
            recorder.process(await read_state(table_id))
        except ApiError:
            pass
    return _scrub_history_names(recorder.events_since(since, limit))


def history_hands_response(table_id, limit):
    recorder = get_recorder(table_id)
    if recorder.last is None:
        return _scrub_history_names(
            {'tableId': recorder.table_id, 'table': recorder.name, 'amountUnit': 'BB',
             'handCount': 0, 'hands': [], 'note': 'recorder is warming up; retry in a few seconds'})
    return _scrub_history_names(recorder.hands_list(limit))


def history_hand_response(table_id, hand):
    recorder = get_recorder(table_id)
    detail = recorder.hand_detail(hand)
    if detail is None:
        raise ApiError(404, f'Hand {hand} is not in the history buffer for this table')
    return _scrub_history_names(detail)


async def history_poll_loop():
    """Background loop: keep every open table's recorder up to date."""
    while True:
        try:
            targets = table_targets()
        except Exception:
            targets = []
        for target in targets:
            with RECORDERS_LOCK:
                recorder = RECORDERS.get(target['id'])
                if recorder is None:
                    recorder = _new_recorder(target)
                    RECORDERS[target['id']] = recorder
            try:
                recorder.process(await read_state(target['id']))
            except Exception:
                continue  # transient read failure: retry on the next tick
        await asyncio.sleep(HISTORY_POLL_SECONDS)


def start_history_thread():
    def run():
        asyncio.run(history_poll_loop())
    thread = threading.Thread(target=run, name='poker-history', daemon=True)
    thread.start()
    return thread


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def api_key():
    if os.environ.get('POKER_API_KEY'):
        return os.environ['POKER_API_KEY']
    os.makedirs(os.path.dirname(TOKEN_PATH), mode=0o700, exist_ok=True)
    if not os.path.exists(TOKEN_PATH) and os.path.exists(TOKEN_LEGACY_PATH):
        # Migrate an existing credential out of the prunable scratch directory
        # instead of rotating to a new random key the clients do not know.
        with open(TOKEN_LEGACY_PATH, encoding='utf-8') as legacy:
            legacy_value = legacy.read()
        with open(TOKEN_PATH, 'w', encoding='utf-8') as handle:
            handle.write(legacy_value)
        os.chmod(TOKEN_PATH, 0o600)
    if not os.path.exists(TOKEN_PATH):
        with open(TOKEN_PATH, 'w', encoding='utf-8') as handle:
            handle.write(secrets.token_urlsafe(32) + '\n')
        os.chmod(TOKEN_PATH, 0o600)
    with open(TOKEN_PATH, encoding='utf-8') as handle:
        return handle.read().strip()


def _seat_street_bet(state):
    """The solver seat's current street bet, in the state's amount unit.

    After convert_state_amounts_to_bb this is BB (players[].state.bet is in
    money_keys). The value includes chips already posted this street, e.g. a
    blind, and is 0 when the seat has no bet or the seat cannot be resolved.
    """
    raw = (state or {}).get('raw') or {}
    me = raw.get('me') or {}
    idx = me.get('idx', me.get('index'))
    players = raw.get('players') or []
    if isinstance(idx, int) and 0 <= idx < len(players):
        seat = (players[idx] or {}).get('state') or {}
        bet = seat.get('bet')
        if isinstance(bet, (int, float)) and not isinstance(bet, bool) and bet > 0:
            return bet
    return 0


def available_actions(state):
    buttons = (((state or {}).get('raw') or {}).get('me') or {}).get('buttons') or {}
    actions = []
    # The leader client's bet/raise bounds (me.buttons.bet/raise) are amounts
    # ADDED to the seat's current street bet. Externally every amount is a
    # resulting total, so shift the raise/bet bounds by whatever the seat has
    # already posted (a blind on preflop). The second-site adapter's bounds
    # already follow its PlayEx funds contract and are passed through as-is.
    my_bet = 0 if '_adjGameState' in (state or {}) else _seat_street_bet(state)
    if buttons.get('fold'):
        actions.append({'action': 'fold'})
    if buttons.get('check'):
        actions.append({'action': 'check'})
    if isinstance(buttons.get('call'), (int, float)) and buttons['call'] > 0:
        actions.append({'action': 'call', 'amount': buttons['call']})
    for name in ('bet', 'raise'):
        limits = buttons.get(name)
        if isinstance(limits, list) and len(limits) >= 2 and all(isinstance(v, (int, float)) for v in limits[:2]):
            low, high = limits[0], limits[1]
            if my_bet:
                low, high = round(low + my_bet, 6), round(high + my_bet, 6)
            actions.append({'action': name, 'min': low, 'max': high})
    if isinstance(buttons.get('allIn'), (int, float)) and buttons['allIn'] > 0:
        actions.append({'action': 'allIn', 'amount': buttons['allIn']})
    return actions


def validate_action(state, name, amount, expected_hand, expected_state_version=None):
    _check_expected_state_version(state, expected_state_version)
    if expected_hand is not None and state.get('hand') != expected_hand:
        raise ValueError(f"Stale hand: current hand is {state.get('hand')}, requested hand was {expected_hand}")
    actions = {item['action']: item for item in available_actions(state)}
    if name not in actions:
        raise ValueError(f"Action '{name}' is not currently available")
    selected = actions[name]
    if name in ('bet', 'raise'):
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            raise ValueError(f"Action '{name}' requires a numeric amount")
        if not selected['min'] <= amount <= selected['max']:
            raise ValueError(f"Amount must be between {selected['min']} and {selected['max']}")
        return {'action': name, 'amount': amount}
    return {'action': name}


def validate_sit_out(state, value, expected_hand, expected_state_version=None):
    """Validate a sit-out-next-hand toggle request against the latest state."""
    _check_expected_state_version(state, expected_state_version)
    if expected_hand is not None and state.get('hand') != expected_hand:
        raise ValueError(f"Stale hand: current hand is {state.get('hand')}, requested hand was {expected_hand}")
    if value is not None and not isinstance(value, bool):
        raise ValueError("value must be a boolean (true to sit out next hand, false to cancel)")
    raw = state.get('raw') or {}
    buttons = raw.get('buttons') or {}
    if 'sitOutNH' not in buttons:
        raise ValueError('Sit-out-next-hand control is not currently available')
    me = raw.get('me') or {}
    if me.get('index') is None:
        raise ValueError('Solver seat is not occupied')
    return {'action': 'sitOutNH', 'value': True if value is None else value}


def validate_rebuy(state, amount, expected_hand, count=None, expected_state_version=None):
    """Validate a rebuy request against the latest state.

    Tournament tables (any MTT) rebuy through the client's TBUY_IN command with
    a unit count (1 = rebuy, 2 = double rebuy); non-tournament play tables top
    up play chips by a BB amount. Both share the /v1/table/rebuy endpoint.
    """
    _check_expected_state_version(state, expected_state_version)
    if expected_hand is not None and state.get('hand') != expected_hand:
        raise ValueError(f"Stale hand: current hand is {state.get('hand')}, requested hand was {expected_hand}")
    raw = state.get('raw') or {}
    me = raw.get('me') or {}
    if me.get('index') is None:
        raise ValueError('Solver seat is not occupied')
    if (raw.get('info') or {}).get('tournament'):
        if amount is not None:
            raise ValueError('Tournament rebuy does not take an amount; use count (1 or 2 units)')
        return validate_tournament_rebuy(raw, count)
    buy_in_info = raw.get('buyInInfo') or {}
    if buy_in_info.get('type', 0) != 0:
        raise ValueError('Buy-in control is not in play-chip mode')
    buttons = me.get('buttons') or {}
    low = buttons.get('buyInMin')
    high = buttons.get('buyIn')
    if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
        raise ValueError('Rebuy limits are not currently exposed; they appear only while the seat action buttons are active')
    if high <= 0:
        raise ValueError('Rebuy is not available: the seat cannot add play chips at this point')
    if amount is None:
        amount = high  # Default: top the stack up to the maximum the control allows.
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
        raise ValueError('Rebuy amount must be a positive number of big blinds')
    if not low <= amount <= high:
        raise ValueError(f'Rebuy amount must be between {low} and {high} BB')
    return {'action': 'rebuy', 'mode': 'play', 'amount': amount, 'min': low, 'max': high}


def validate_tournament_rebuy(raw, count):
    """Validate an MTT rebuy against the client's buyInInfo dialog data.

    MTT-agnostic: nothing tournament-specific is hardcoded. The client exposes
    the rebuy offer itself: buyInInfo.type 1 is a rebuy and 2 an add-on,
    buyInInfo.count is how many units remain, buyInInfo.chips is the number of
    chips one unit adds and buyInInfo.amount is the unit cost in BB. Whether
    the game deems the rebuy legal at the current stack (1x while at or below
    the threshold, 2x only at zero) is the game's own rule: it is re-checked
    after the command, and postState shows whether chips were credited.
    """
    buy_in_info = raw.get('buyInInfo') or {}
    if not isinstance(buy_in_info, dict) or buy_in_info.get('type') not in (1, 2):
        raise ValueError('Tournament rebuy is not currently available at this table')
    remaining = buy_in_info.get('count')
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or remaining < 1:
        raise ValueError('No tournament rebuy units remain')
    if count is None:
        count = 1
    if isinstance(count, bool) or not isinstance(count, (int, float)) \
            or not float(count).is_integer() or not 1 <= count <= 2:
        raise ValueError('count must be 1 (rebuy) or 2 (double rebuy)')
    count = int(count)
    if count > remaining:
        raise ValueError(f'Requested {count} rebuy unit(s) but only {int(remaining)} remain')
    mode = 'rebuy' if buy_in_info.get('type') == 1 else 'addOn'
    return {
        'action': 'rebuy', 'mode': 'tournament', 'tournamentMode': mode,
        'count': count, 'cost': buy_in_info.get('amount'),
        'chips': buy_in_info.get('chips'),
        'remaining': int(remaining) if float(remaining).is_integer() else remaining,
    }


def convert_state_amounts_to_bb(state):
    """Convert numeric monetary values in a freshly read state to big blinds."""
    info = state['raw'].get('info') or {}
    big_blind = info.get('max')
    if not isinstance(big_blind, (int, float)) or big_blind <= 0:
        raise ApiError(409, 'Cannot determine the current big blind')
    state['_bigBlind'] = big_blind

    def bb(value):
        converted = value / big_blind
        rounded = round(converted, 6)
        return int(rounded) if rounded.is_integer() else rounded

    money_keys = {'amount', 'balance', 'bet', 'mainPot', 'call', 'currentBet', 'buyIn', 'buyInMin', 'allIn'}

    def walk(node, path=()):
        if isinstance(node, dict):
            for key, value in list(node.items()):
                child_path = path + (key,)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    if key in money_keys:
                        node[key] = bb(value)
                    elif key == 'raise' and path == ('raise',):
                        node[key] = bb(value)
                    elif key in ('min', 'max') and path in {('info',), ('raise',), ('buyIn',), ('buyInSlider',)}:
                        node[key] = bb(value)
                    elif key == 'value' and path == ('raise', 'buttons'):
                        node[key] = bb(value)
                elif isinstance(value, list):
                    if child_path in {('me', 'buttons', 'bet'), ('me', 'buttons', 'raise'), ('buyInSlider', 'steps')}:
                        node[key] = [bb(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v for v in value]
                    else:
                        walk(value, child_path)
                elif isinstance(value, dict) and path != ('options',):
                    walk(value, child_path)
        elif isinstance(node, list):
            for item in node:
                walk(item, path)

    walk(state['raw'])
    state['amountUnit'] = 'BB'
    return state


def solver_command_to_client(command, big_blind, state=None):
    """Translate a solver BB command to the currency amount the table expects.

    Bet/raise are totals in BB externally. The leader client's buttonClick
    argument is sent as (argument - raise.currentBet) and the game adds that
    to the seat's already-posted street bet, so to end at total T we pass
    T - seat_bet + raise.currentBet (all in currency). With no posted bet this
    is unchanged. The second-site adapter takes its total directly in funds.
    """
    converted = dict(command)
    amount = converted.get('amount')
    if amount is not None:
        amount = amount * big_blind
        if state is not None and converted.get('action') in ('bet', 'raise') \
                and '_adjGameState' not in state:
            seat_bet = _seat_street_bet(state) * big_blind
            raise_state = (state.get('raw') or {}).get('raise')
            current = 0
            if isinstance(raise_state, dict):
                current = raise_state.get('currentBet')
                current = current * big_blind if isinstance(current, (int, float)) \
                    and not isinstance(current, bool) else 0
            amount = amount - seat_bet + current
        converted['amount'] = round(amount, 2)
    return converted


def cdp_target_lists():
    """Merge target lists from every configured CDP endpoint.

    An endpoint that is down simply contributes nothing (its Chrome instance
    may not be running); 503 is raised only when no endpoint responds.
    """
    merged = []
    reachable = 0
    last_exc = None
    for url in DEBUG_URLS:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                merged.extend(json.load(response))
            reachable += 1
        except Exception as exc:
            last_exc = exc
    if not reachable:
        raise ApiError(503, f'Cannot query Chrome DevTools: {last_exc}')
    return merged


def table_targets():
    return [t for t in cdp_target_lists()
            if t.get('type') == 'page'
            and any(marker in t.get('url', '') for marker in ROOM_TARGET_MARKERS)]


def select_table_target(targets, table_id=None):
    rooms = [t for t in targets
             if t.get('type') == 'page'
             and any(marker in t.get('url', '') for marker in ROOM_TARGET_MARKERS)]
    if table_id is not None:
        target = next((t for t in rooms if t.get('id') == table_id), None)
        if not target:
            raise ValueError(f'Table target {table_id} not found')
        return target
    if not rooms:
        raise ValueError('No open poker table target found')
    return rooms[0]


def table_target(table_id=None):
    try:
        return select_table_target(table_targets(), table_id)
    except ValueError as exc:
        raise ApiError(404, str(exc))


async def cdp_evaluate(expression, table_id=None):
    target = table_target(table_id)
    try:
        async with websockets.connect(target['webSocketDebuggerUrl'], max_size=20_000_000, open_timeout=5) as ws:
            await ws.send(json.dumps({'id': 1, 'method': 'Runtime.evaluate',
                'params': {'expression': expression, 'returnByValue': True}}))
            while True:
                message = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if message.get('id') == 1:
                    if 'error' in message:
                        raise ApiError(502, str(message['error']))
                    result = message.get('result', {})
                    if result.get('exceptionDetails'):
                        raise ApiError(502, result['exceptionDetails'].get('text', 'CDP evaluation failed'))
                    return result.get('result', {}).get('value')
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(502, f'CDP request failed: {exc}')


def state_version(state):
    """Short digest of the decision-relevant content of one snapshot.

    Sent as `stateVersion` on every state and echoed as `acceptedStateVersion`
    in action receipts. Clients that pass it back as `expectedStateVersion`
    get HTTP 409 when the live snapshot no longer matches, so a decision
    computed on an older street, pot or legal-action set cannot be applied
    inside the same hand. Timestamp, table target and display-only fields are
    excluded so repeated reads of an unchanged situation keep one version.
    """
    raw = state.get('raw') or {}
    me = raw.get('me') or {}
    table = raw.get('table') or {}
    players = raw.get('players') or []
    idx = me.get('idx')
    mine = players[idx] if isinstance(idx, int) and 0 <= idx < len(players) else None
    seat = (mine or {}).get('state') or {}
    source = {
        'hand': state.get('hand'),
        'board': _open_cards(table.get('cards')),
        'pot': table.get('mainPot'),
        'dealer': raw.get('dealer'),
        'actionRequired': state.get('actionRequired'),
        'availableActions': state.get('availableActions'),
        'upcomingActions': state.get('upcomingActions'),
        'seat': {'pos': me.get('idx'), 'index': me.get('index'),
                 'cards': _open_cards((mine or {}).get('cards')),
                 'stack': seat.get('balance'), 'bet': seat.get('bet')},
    }
    blob = json.dumps(source, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()[:16]


def _check_expected_state_version(state, expected_version):
    """Raise when the caller's expectedStateVersion differs from the live one."""
    if expected_version is None:
        return
    current = state.get('stateVersion')
    if str(expected_version) != current:
        raise ValueError(
            f"Stale state: current stateVersion is {current}, expected {expected_version}; "
            "re-read state before acting")


def _finalize_state(state, convert=True):
    """Shared tail of state assembly: BB conversion, actions, staleness version."""
    if convert:
        convert_state_amounts_to_bb(state)
    state['availableActions'] = available_actions(state)
    state['actionRequired'] = bool(state['availableActions'])
    state['stateVersion'] = state_version(state)
    return state


def _assemble_state(value, table_id, convert=True):
    """Build the normalized state envelope from one raw STATE_JS evaluation."""
    buttons = ((value['raw'].get('me') or {}).get('buttons') or {})
    state = {
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'targetId': table_target(table_id)['id'],
        'hand': value.get('hand'),
        'actionRequired': False,
        'availableActions': [],
        'upcomingActions': buttons.get('advance'),
        'raw': value['raw']
    }
    return _finalize_state(state, convert=convert)


# In-page state tap for the Adjarabet new poker app: caches the latest
# GameState/TableState frames on window.__adjLive and its socket on __adjWs.
# Registered via Page.addScriptToEvaluateOnNewDocument (survives page reloads;
# lost if the tab is closed, which read_adjarabet_state recovers from).
ADJARABET_HOOK_JS = r'''(() => {
  const w = window;
  const cache = (L, d) => {
    if (d.t === 'GameState') { L.game = d; L.updates++; }
    else if (d.t === 'TableState') { L.table = d; L.updates++; }
    else if (d.t === 'LobbyTournamentInfo') { L.tinfo = d; }
    else if (d.t === 'PlayerInTournamentStatusNotification') { L.tstatus = d; }
    else if (d.t === 'TournamentPrizeDistributionResponse') { L.payouts = d; }
  };
  if (w.__adjLive) {
    // A previous registration already armed the tap; attach the extended
    // frame cache (tournament info/status) to the existing socket once.
    if (w.__adjLive._tinfoHooked) return;
    w.__adjLive._tinfoHooked = true;
    const ws = w.__adjWs;
    if (ws) ws.addEventListener('message', (ev) => {
      try { cache(w.__adjLive, JSON.parse(ev.data)); } catch(e) {}
    });
    return;
  }
  w.__adjLive = {game: null, table: null, updates: 0, sent: [], _tinfoHooked: true};
  const OrigWS = w.WebSocket;
  function WrappedWS(url, protocols) {
    const ws = protocols !== undefined ? new OrigWS(url, protocols) : new OrigWS(url);
    ws.addEventListener('message', (ev) => {
      try {
        cache(w.__adjLive, JSON.parse(ev.data));
      } catch(e) {}
    });
    const origSend = ws.send.bind(ws);
    ws.send = (data) => {
      try { const L = w.__adjLive; L.sent = (L.sent || []).slice(-30); L.sent.push(String(data).slice(0, 400)); } catch(e) {}
      return origSend(data);
    };
    w.__adjWs = ws;
    return ws;
  }
  WrappedWS.prototype = OrigWS.prototype;
  WrappedWS.CONNECTING = 0; WrappedWS.OPEN = 1; WrappedWS.CLOSING = 2; WrappedWS.CLOSED = 3;
  w.WebSocket = WrappedWS;
})();'''

ADJARABET_ARMED = {}  # target id -> monotonic time of last tap installation


async def _adjarabet_arm_tap(target_id):
    """Install the state tap and reload the page within ONE CDP session.

    Page.addScriptToEvaluateOnNewDocument registrations are session-scoped:
    registering over one stateless connection and reloading over another
    never arms the hook, so the tap stays missing and the old per-read
    self-heal reloaded the tab forever. The registering connection must
    stay open across the reload for the hook to fire on the new document.
    """
    target = table_target(target_id)
    try:
        async with websockets.connect(target['webSocketDebuggerUrl'], max_size=20_000_000, open_timeout=5) as ws:
            async def call(mid, method, params=None):
                await ws.send(json.dumps({'id': mid, 'method': method, 'params': params or {}}))
                while True:
                    message = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                    if message.get('id') == mid:
                        if 'error' in message:
                            raise ApiError(502, str(message['error']))
                        return message.get('result', {})
            await call(1, 'Page.enable')
            await call(2, 'Page.addScriptToEvaluateOnNewDocument', {'source': ADJARABET_HOOK_JS})
            await call(3, 'Page.reload')
            await asyncio.sleep(4)
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(502, f'CDP request failed: {exc}')


async def _fetch_adjarabet_live(target_id):
    live_json = await cdp_evaluate('JSON.stringify(window.__adjLive || null)', target_id)
    try:
        return json.loads(live_json) if live_json else None
    except ValueError:
        return None


ADJARABET_NAME_JS = r'''(() => {
  const parts = (document.body.innerText || '').split('\n');
  // First meaningful line, skipping transient error banners (err.*).
  let name = '';
  for (const part of parts) {
    const line = part.trim();
    if (line && !/^err\./.test(line)) { name = line; break; }
  }
  // Latin prefix only: the header continues in Georgian ("ჰოლდ ულიმიტо ...").
  const m = name.match(/^[\x20-\x7E]+/);
  name = (m ? m[0] : '').replace(/\s+/g, ' ').trim();
  return name || null;
})()'''


async def _adjarabet_table_name(target_id):
    """Scrape the table name from the page header (first body line, before 'ჰოლდ')."""
    try:
        name = await cdp_evaluate(ADJARABET_NAME_JS, target_id)
    except ApiError:
        return None
    return name if isinstance(name, str) and name else None


async def read_adjarabet_state(target, convert=True):
    """Read state for an Adjarabet new-poker-app target via the injected tap.

    The tap is re-armed (install + reload in one session) only when it is
    actually missing — an armed but idle tab (no table open, e.g. the app's
    tournaments screen) must never be reloaded, which is how the working tab
    used to get refreshed every ~30 s.
    """
    tap_json = await cdp_evaluate('JSON.stringify(!!window.__adjLive)', target['id'])
    if tap_json != 'true':
        last_armed = ADJARABET_ARMED.get(target['id'], 0.0)
        if time.monotonic() - last_armed > 30:
            ADJARABET_ARMED[target['id']] = time.monotonic()
            try:
                await _adjarabet_arm_tap(target['id'])
            except ApiError:
                pass  # serve the error below rather than masking it
    live = await _fetch_adjarabet_live(target['id'])
    try:
        table_name = await _adjarabet_table_name(target['id'])
        state = adjarabet_state.build_state(live, target['id'], table_name=table_name)
    except ValueError as exc:
        raise ApiError(409, str(exc))
    # The recorder for this table diffs the raw WebSocket GameState (hand id,
    # per-seat last-action codes and street bets) instead of leader snapshots.
    state['_adjGameState'] = (live or {}).get('game', {}).get('gameState') or {}
    # Tournament lobby cache for /v1/tournament and rebuy validation (internal;
    # public_state strips underscore keys).
    state['_adjLobby'] = {key: (live or {}).get(key)
                          for key in ('tinfo', 'tstatus', 'payouts')}
    return _finalize_state(state, convert=convert)


def _seat_missing_open_cards(state):
    """True when the solver seat must act but its hole cards are not open yet.

    The client exposes the seat's action buttons at the moment it is the seat's
    turn and marks the hole cards open in a separate scope update, so a snapshot
    taken in between shows an actionable seat without visible cards.
    """
    raw = state.get('raw') or {}
    me = raw.get('me') or {}
    players = raw.get('players') or []
    idx = me.get('idx')
    mine = players[idx] if isinstance(idx, int) and 0 <= idx < len(players) else None
    return mine is not None and not _open_cards(mine.get('cards'))


async def read_state(table_id=None, convert=True):
    target = table_target(table_id)
    if ADJARABET_MARKER in target.get('url', ''):
        return await read_adjarabet_state(target, convert=convert)
    value = await cdp_evaluate(STATE_JS, table_id)
    if not value or not value.get('open'):
        raise ApiError(409, (value or {}).get('error', 'Poker table is not ready'))
    state = _assemble_state(value, table_id, convert=convert)
    if state['actionRequired'] and _seat_missing_open_cards(state):
        # One short re-read closes the buttons-before-cards race window; served
        # as-is if the gap persists so a slow client never stalls the solver.
        await asyncio.sleep(0.15)
        value = await cdp_evaluate(STATE_JS, table_id)
        if value and value.get('open'):
            state = _assemble_state(value, table_id, convert=convert)
    return state


TRANSIENT_STATE_STATUSES = (409, 502, 503)


async def read_state_with_retry(table_id=None, attempts=3, delay=0.4, convert=True):
    # Polling clients crash when a transient read failure returns an error-only
    # body, so briefly retry 409/502/503 before surfacing the failure.
    last_exc = None
    for attempt in range(attempts):
        try:
            return await read_state(table_id, convert=convert)
        except ApiError as exc:
            if exc.status not in TRANSIENT_STATE_STATUSES:
                raise
            last_exc = exc
            if attempt < attempts - 1:
                await asyncio.sleep(delay)
    raise last_exc


def public_state(state):
    return {key: value for key, value in state.items() if not key.startswith('_')}


def _open_cards(card_model):
    """Encoded, face-up cards from a client cards model ('card-<rank>-<suit>')."""
    return [c.get('card') for c in ((card_model or {}).get('cards') or [])
            if c.get('card') and c.get('open')]


def anonymize_state(state):
    """Model-facing projection of a normalized state for external LLM solvers.

    Everything that could identify the site or real-money play is removed: no
    raw client blob, no localized action or dialog text, no wall-clock
    timestamp, no currency-bearing fields, no tournament or site names. Player
    display names are kept. Only BB-relative numbers, opaque card tokens, seat
    positions, player names, and the normalized action model remain. The input
    state is not mutated.
    """
    raw = state.get('raw') or {}
    info = raw.get('info') or {}
    me = raw.get('me') or {}
    table = raw.get('table') or {}
    tournament = bool(info.get('tournament'))

    seats = []
    for player in raw.get('players') or []:
        if not player.get('exists'):
            continue
        seat_state = player.get('state') or {}
        entry = {
            'pos': player.get('pos'),
            'name': seat_state.get('name'),
            'stack': seat_state.get('balance'),
            'bet': seat_state.get('bet'),
            'inHand': bool(seat_state.get('active')),
        }
        open_cards = _open_cards(player.get('cards'))
        if open_cards:
            entry['openCards'] = open_cards
        seats.append(entry)

    players_list = raw.get('players') or []
    me_idx = me.get('idx')
    hole_cards, my_stack, my_bet, my_name = [], None, None, None
    if isinstance(me_idx, int) and 0 <= me_idx < len(players_list):
        my_seat = players_list[me_idx]
        hole_cards = _open_cards(my_seat.get('cards'))
        my_state = my_seat.get('state') or {}
        my_stack = my_state.get('balance')
        my_bet = my_state.get('bet')
        my_name = my_state.get('name')

    buy_in_info = raw.get('buyInInfo') or {}
    rebuy_offer = None
    if buy_in_info.get('type') in (1, 2):
        rebuy_offer = {'type': buy_in_info.get('type'), 'unitsRemaining': buy_in_info.get('count'),
                       'cost': buy_in_info.get('amount'), 'chipsPerUnit': buy_in_info.get('chips')}

    # The client's timeBank model can carry serialization artifacts (Date objects
    # and undefined values that fail JSON.stringify); only a plain number is meaningful.
    time_bank = raw.get('timeBank')
    if isinstance(time_bank, bool) or not isinstance(time_bank, (int, float)):
        time_bank = None

    projection = {
        'amountUnit': 'BB',
        'anonymized': True,
        'tableId': state.get('targetId'),
        'hand': state.get('hand'),
        'table': play_chip_name(info.get('name')),
        'tournament': tournament,
        'variant': (info.get('gType') or {}).get('name'),
        'limit': (info.get('gType') or {}).get('text'),
        'blinds': {'sb': info.get('min'), 'bb': 1},
        'pot': table.get('mainPot'),
        'board': _open_cards(table.get('cards')),
        'seats': seats,
        'me': {'pos': me.get('index'), 'idx': me_idx, 'name': my_name, 'holeCards': hole_cards,
               'stack': my_stack, 'bet': my_bet, 'timeBank': time_bank},
        'dealer': raw.get('dealer'),
        'actionRequired': state.get('actionRequired'),
        'availableActions': state.get('availableActions'),
        'upcomingActions': state.get('upcomingActions'),
        'stateVersion': state.get('stateVersion'),
    }
    if tournament:
        projection['playersLeft'] = info.get('players')
        projection['tablesLeft'] = info.get('tables')
    if rebuy_offer:
        projection['rebuyOffer'] = rebuy_offer
    buttons = raw.get('buttons') or {}
    if 'sitOutNH' in buttons:
        projection['sitOutNextHand'] = bool(buttons.get('sitOutNH'))
    return {key: value for key, value in projection.items() if value is not None}


def anonymize_tournament(response):
    """Model-facing projection of /v1/tournament: numbers only, no names or dates."""
    clean = {}
    for key, value in response.items():
        if key in ('name', 'dates', 'serverTime', 'mySeatRoom'):
            continue
        if key == 'status' and isinstance(value, dict):
            clean[key] = {'code': value.get('code')}
        elif key == 'buyIn' and isinstance(value, dict):
            clean[key] = {k: v for k, v in value.items() if k != 'text'}
        elif key == 'payouts' and isinstance(value, list):
            # Leader entries carry place/amount; the second site's ladder
            # carries placeFrom/placeTo/amount/sharePct — keep numeric fields.
            clean[key] = [{k: p.get(k) for k in ('place', 'placeFrom', 'placeTo',
                                                 'amount', 'sharePct')
                           if p.get(k) is not None} for p in value]
        elif key == 'tableSeats' and isinstance(value, list):
            clean[key] = [{'name': s.get('name'), 'stackChips': s.get('stackChips'),
                           'betChips': s.get('betChips')} for s in value]
        elif key == 'lateRegistration' and isinstance(value, dict):
            clean[key] = {'allowed': value.get('allowed')}
        else:
            clean[key] = value
    clean['anonymized'] = True
    return clean


def outgoing_state(state, anonymized):
    """Apply public_state, then the anonymized projection when requested."""
    public = public_state(state)
    return anonymize_state(public) if anonymized else public


def next_decision_id():
    global _decision_seq
    with DECISIONS_LOCK:
        _decision_seq += 1
        return _decision_seq


def log_decision(table_id, hand, command, sent, confirmed):
    """Append one submitted command to the server-side decision log.

    Returns the monotonic decisionId that also rides on the action response, so
    a client can correlate retries with what the server actually sent.
    """
    decision_id = next_decision_id()
    record = {
        'decisionId': decision_id,
        'ts': datetime.now(timezone.utc).isoformat(),
        'tableId': table_id,
        'hand': hand,
        'command': command,
        'sent': sent,
        'confirmed': confirmed,
    }
    try:
        os.makedirs(HISTORY_DIR, exist_ok=True)
        with open(os.path.join(HISTORY_DIR, 'decisions.jsonl'), 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n')
    except OSError:
        pass  # the response still carries decisionId; disk is best effort
    return decision_id


def _idempotency_lookup(key):
    """Return the cached receipt for a replayed requestId, or None."""
    now = time.monotonic()
    with IDEMPOTENCY_LOCK:
        entry = _IDEMPOTENCY_CACHE.get(key)
        if entry is None:
            return None
        stored_at, payload = entry
        if now - stored_at > IDEMPOTENCY_TTL_SECONDS:
            _IDEMPOTENCY_CACHE.pop(key, None)
            return None
        _IDEMPOTENCY_CACHE.move_to_end(key)
        return payload


def _idempotency_store(key, payload):
    with IDEMPOTENCY_LOCK:
        _IDEMPOTENCY_CACHE[key] = (time.monotonic(), payload)
        _IDEMPOTENCY_CACHE.move_to_end(key)
        while len(_IDEMPOTENCY_CACHE) > IDEMPOTENCY_MAX_ENTRIES:
            _IDEMPOTENCY_CACHE.popitem(last=False)


def action_still_available(state, name):
    return any(item['action'] == name for item in (state.get('availableActions') or []))


def humanized_delay(name, pot_bb):
    """Seconds to pause before executing an action, so pacing looks human.

    Non-fold actions get a uniform 0-2s pause. A pot above 30 BB adds roughly
    5s (4-6s) to every action, fold included. Fold on a small pot waits 0s.
    """
    delay = 0.0
    if name != 'fold':
        delay += random.uniform(0.0, HUMANIZED_DELAY_MAX_SECONDS)
    if pot_bb is not None and pot_bb > POT_HUMANIZED_THRESHOLD_BB:
        delay += random.uniform(*POT_HUMANIZED_DELAY_SECONDS)
    return delay


async def send_adjarabet_action(command, state):
    """Send a validated solver command as a PlayEx frame over the page WebSocket."""
    code = adjarabet_state.ACTION_CODES.get(command['action'])
    if code is None:
        raise ApiError(409, f"Action '{command['action']}' is not supported on this table")
    funds = adjarabet_state.funds_for(command, state)
    return await cdp_evaluate(adjarabet_state.PLAY_JS % (code, funds), state.get('targetId'))


async def perform_action(name, amount, expected_hand, table_id=None, anonymized=False,
                         expected_state_version=None):
    state = await read_state(table_id)
    try:
        command = validate_action(state, name, amount, expected_hand,
                                  expected_state_version=expected_state_version)
    except ValueError as exc:
        raise ApiError(409, str(exc))
    target = table_target(table_id)
    if ADJARABET_MARKER in target.get('url', ''):
        # Second site: actions execute immediately, except a fixed 2s pause when
        # the pot is above 30 BB at decision time.
        pot_bb = ((state.get('raw') or {}).get('table') or {}).get('mainPot')
        if pot_bb is not None and pot_bb > POT_HUMANIZED_THRESHOLD_BB:
            await asyncio.sleep(ADJARABET_POT_DELAY_SECONDS)
        result = await send_adjarabet_action(command, state)
    else:
        pot_bb = ((state.get('raw') or {}).get('table') or {}).get('mainPot')
        await asyncio.sleep(humanized_delay(name, pot_bb))
        client_command = solver_command_to_client(command, state['_bigBlind'], state)
        result = await cdp_evaluate(ACTION_JS % json.dumps(client_command), table_id)
    if not result or not result.get('sent'):
        raise ApiError(409, (result or {}).get('error', 'Action was not sent'))

    # Confirmation loop: considered confirmed once the sent action is no longer
    # offered to the seat or the hand has moved on. A timeout returns the last
    # successful read with confirmed=false instead of guessing with one sleep.
    deadline = asyncio.get_running_loop().time() + ACTION_CONFIRM_TIMEOUT_SECONDS
    confirmed = False
    post_state = await read_state(table_id)
    while not confirmed:
        if post_state.get('hand') != state.get('hand') or not action_still_available(post_state, name):
            confirmed = True
            break
        if asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(ACTION_CONFIRM_INTERVAL_SECONDS)
        try:
            post_state = await read_state(table_id)
        except ApiError as exc:
            if exc.status not in TRANSIENT_STATE_STATUSES:
                raise
    decision_id = log_decision(table_id, state.get('hand'), command, True, confirmed)
    return {'sent': True, 'amountUnit': 'BB', 'decisionId': decision_id, 'confirmed': confirmed,
            'acceptedStateVersion': state.get('stateVersion'),
            'command': command, 'postState': outgoing_state(post_state, anonymized)}


async def perform_sit_out(value, expected_hand, table_id=None, anonymized=False,
                          expected_state_version=None):
    state = await read_state(table_id)
    try:
        command = validate_sit_out(state, value, expected_hand,
                                   expected_state_version=expected_state_version)
    except ValueError as exc:
        raise ApiError(409, str(exc))
    target = table_target(table_id)
    if ADJARABET_MARKER in target.get('url', ''):
        # Second site: PlayerCommand 47 arms the sit-out, 48 cancels it. When
        # the seat is already away, a sit-in (value false) also sends
        # ReturnFromAway so the seat is back in immediately.
        if command['value']:
            result = await cdp_evaluate(
                adjarabet_state.PLAYER_COMMAND_JS % adjarabet_state.SIT_OUT_NEXT_HAND_ON,
                table_id)
        else:
            result = await cdp_evaluate(
                adjarabet_state.PLAYER_COMMAND_JS % adjarabet_state.SIT_OUT_NEXT_HAND_OFF,
                table_id)
            me = (state.get('raw') or {}).get('me') or {}
            idx = me.get('index')
            mine = ((state.get('raw') or {}).get('players') or [])[idx] \
                if isinstance(idx, int) and 0 <= idx < len((state.get('raw') or {}).get('players') or []) else None
            if result and result.get('sent') and mine and (mine.get('state') or {}).get('away'):
                result = await cdp_evaluate(adjarabet_state.RETURN_FROM_AWAY_JS, table_id)
    else:
        result = await cdp_evaluate(SIT_OUT_JS % json.dumps(command['value']), table_id)
    if not result or not result.get('sent'):
        raise ApiError(409, (result or {}).get('error', 'Sit-out command was not sent'))
    await asyncio.sleep(0.35)
    post_state = await read_state(table_id)
    decision_id = log_decision(table_id, None, command, True, None)
    return {'sent': True, 'decisionId': decision_id,
            'acceptedStateVersion': state.get('stateVersion'), 'command': command,
            'postState': outgoing_state(post_state, anonymized)}


async def perform_rebuy(amount, expected_hand, table_id=None, count=None, anonymized=False,
                        expected_state_version=None):
    state = await read_state(table_id)
    try:
        command = validate_rebuy(state, amount, expected_hand, count,
                                 expected_state_version=expected_state_version)
    except ValueError as exc:
        raise ApiError(409, str(exc))
    if command.get('mode') == 'tournament':
        result = await cdp_evaluate(TOURNAMENT_REBUY_JS % json.dumps(command['count']), table_id)
        if not result or not result.get('sent'):
            raise ApiError(409, (result or {}).get('error', 'Tournament rebuy was not sent'))
        await asyncio.sleep(0.35)
        post_state = await read_state(table_id)
        decision_id = log_decision(table_id, state.get('hand'), command, True, None)
        return {'sent': True, 'amountUnit': 'BB', 'decisionId': decision_id,
                'acceptedStateVersion': state.get('stateVersion'), 'command': command,
                'postState': outgoing_state(post_state, anonymized)}
    client_command = solver_command_to_client(command, state['_bigBlind'])
    currency_amount = round(client_command['amount'], 2)
    result = await cdp_evaluate(REBUY_JS % json.dumps(currency_amount), table_id)
    if not result or not result.get('sent'):
        raise ApiError(409, (result or {}).get('error', 'Rebuy was not sent'))
    await asyncio.sleep(0.35)
    post_state = await read_state(table_id)
    decision_id = log_decision(table_id, state.get('hand'), command, True, None)
    return {'sent': True, 'amountUnit': 'BB', 'decisionId': decision_id,
            'acceptedStateVersion': state.get('stateVersion'), 'command': command,
            'postState': outgoing_state(post_state, anonymized)}


def page_targets(url_marker):
    """All open page targets whose URL contains the marker, across all CDP endpoints."""
    return [t for t in cdp_target_lists()
            if t.get('type') == 'page' and url_marker in t.get('url', '')]


LOBBY_TOURNAMENT_JS = r"""(() => {
 const tid=%s;
 const s=angular.element(document.body).scope();
 if(!s) return {ok:false,error:'Poker lobby scope not found'};
 const pick=(t)=>t&&({id:t.id,name:t.name,status:t.status,statusText:t.statusText,
   playersLeft:t.playingMembers,totalEntries:t.currentMembers,members:t.members,
   minMembers:t.minMembers,maxMembers:t.maxMembers,bank:t.bank,
   buyIn:t.buyIn,buyInText:t.buyInText,buyInBank:t.buyInBank,buyInRake:t.buyInRake,
   reBuy:!!t.reBuy,reEntry:!!t.reEntry,reEntryAllowed:t.reEntryAllowed,
   registered:t.registered,room:t.room,startDate:t.startDate,
   sortDate:t.sortDate,regEndDate:t.regEndDate,payouts:t.payouts});
 let cur=null;
 try{ if(s.curTournament) cur=pick(s.curTournament); }catch(e){}
 let info=null;
 try{
   if(s.tournamentInfo&&s.tournamentInfo.id===tid){
     const ti=s.tournamentInfo;
     info={id:ti.id,name:ti.name,bank:ti.bank,members:ti.members,
       reEntryCount:ti.reEntryCount,reEntry:ti.reEntry,reBuy:ti.reBuy,
       buyIns:ti.buyIns,winners:ti.winners,statusText:ti.statusText,
       lateRegistrationAllowed:ti.lateRegistrationAllowed,
       lateRegistrationTimerText:ti.lateRegistrationTimerText,
       datesFixed:ti.datesFixed,serverTime:ti.serverTime};
   }
 }catch(e){}
 let listed=null;
 try{
   const found={v:null};
   const scan=(v)=>{ if(found.v||!v||typeof v!=='object')return;
     if(v.id===tid){found.v=v;return;}
     for(const k in v){ if(found.v)return; scan(v[k]); } };
   scan(s.tournaments);
   if(found.v) listed=pick(found.v);
 }catch(e){}
 return JSON.parse(JSON.stringify({ok:true,cur:cur,info:info,listed:listed}));
})()"""


def lobby_origin_marker():
    """Origin shared by the open poker room pages, derived at runtime.

    Keeps the site URL out of the source code: the lobby subframe shares its
    origin with the table pages, so the execution-context filter is built from
    whatever room pages are currently open. Returns None when no room page is
    open; the caller then falls back to cdp_session_evaluate's subframe
    heuristic.
    """
    try:
        targets = table_targets()
    except ApiError:
        return None
    for target in targets:
        parts = urllib.parse.urlsplit(target.get('url') or '')
        if parts.netloc:
            return f'{parts.scheme}://{parts.netloc}'
    return None


async def cdp_session_evaluate(ws_url, expression, origin_marker=None, attempts=2):
    """Evaluate JS in the lobby frame's main Angular world.

    The lobby is a same-site subframe of the play/poker page: its own JS
    context is discovered by enabling Runtime and probing the reported
    execution contexts for the one where the lobby's `angular` global lives.

    origin_marker filters contexts by origin. When it is None, contexts whose
    origin differs from the host page's own origin are probed instead — the
    subframe heuristic — so no site URL has to live in the source.
    """
    for _ in range(attempts):
        try:
            async with websockets.connect(ws_url, max_size=20_000_000, open_timeout=5) as ws:
                contexts = []

                async def request(method, params=None):
                    await ws.send(json.dumps({'id': 1, 'method': method, 'params': params or {}}))
                    while True:
                        message = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                        if message.get('id') == 1:
                            if 'error' in message:
                                raise ApiError(502, str(message['error']))
                            result = message.get('result', {})
                            if result.get('exceptionDetails'):
                                raise ApiError(502, result['exceptionDetails'].get('text', 'CDP evaluation failed'))
                            return result.get('result', {}).get('value')
                        if message.get('method') == 'Runtime.executionContextCreated':
                            contexts.append(message['params']['context'])

                host_origin = await request('Runtime.evaluate', {
                    'expression': 'location.origin', 'returnByValue': True})
                await request('Runtime.enable')

                def matches(context):
                    origin = context.get('origin') or ''
                    if origin_marker:
                        return origin_marker in origin
                    return bool(origin) and origin != host_origin

                for context in list(contexts):
                    if not matches(context):
                        continue
                    probe = await request('Runtime.evaluate', {
                        'expression': 'typeof angular', 'contextId': context['id'], 'returnByValue': True})
                    if probe == 'object':
                        return await request('Runtime.evaluate', {
                            'expression': expression, 'contextId': context['id'], 'returnByValue': True})
                raise ApiError(409, 'Poker lobby frame with an Angular scope not found')
        except ApiError:
            raise
        except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException):
            continue  # transient CDP hiccup: one clean retry
    raise ApiError(502, 'CDP request to the poker lobby failed')


LOBBY_OPEN_DETAIL_JS = r"""(() => {
 const tid=%s;
 const rows=document.querySelectorAll('tr.cursor-pointer');
 let clicked=false;
 for(const row of rows){
   const sc=angular.element(row).scope();
   if(!sc) continue;
   let t=null;
   for(const k of ['tournament','t','item','data']){ if(sc[k]&&sc[k].id===tid){t=sc[k];break;} }
   let s2=sc, hops=0;
   while(!t && s2 && hops<5){ if(s2.tournament&&s2.tournament.id===tid){t=s2.tournament;break;} s2=s2.$parent; hops++; }
   if(t){ row.click(); clicked=true; break; }
 }
 return {clicked:clicked};
})()"""


async def read_lobby_tournament(tournament_id, open_detail=True):
    targets = page_targets('/play/poker')
    if not targets:
        raise ApiError(404, 'Poker lobby page is not open')
    marker = lobby_origin_marker()
    payload = await cdp_session_evaluate(
        targets[0]['webSocketDebuggerUrl'], LOBBY_TOURNAMENT_JS % json.dumps(tournament_id),
        origin_marker=marker)
    if not payload or not payload.get('ok'):
        raise ApiError(409, (payload or {}).get('error', 'Poker lobby is not ready'))
    if open_detail and payload.get('info') is None:
        # The lobby detail panel (prize payouts) loads on tournament selection;
        # select it ourselves and re-read.
        try:
            await cdp_session_evaluate(
                targets[0]['webSocketDebuggerUrl'], LOBBY_OPEN_DETAIL_JS % json.dumps(tournament_id),
                origin_marker=marker, attempts=1)
            await asyncio.sleep(1.5)
            payload = await cdp_session_evaluate(
                targets[0]['webSocketDebuggerUrl'], LOBBY_TOURNAMENT_JS % json.dumps(tournament_id),
                origin_marker=marker)
        except ApiError:
            pass  # serve the summary without the detail rather than failing
    return payload


def merge_tournament_response(tournament_id, table_state, lobby):
    """Build the /v1/tournament payload from table state plus lobby scope data."""
    response = {'tournamentId': tournament_id, 'amountUnit': 'PLAY', 'sources': {}}
    raw = (table_state or {}).get('raw') or {}
    info = raw.get('info') or {}
    tt = raw.get('tt') or {}
    buy_in_info = raw.get('buyInInfo') or {}

    if table_state:
        response['sources']['table'] = True
        response['name'] = play_chip_name(info.get('name') or tt.get('name'))
        response['status'] = {'code': tt.get('status'), 'text': tt.get('statusText')}
        response['playersLeft'] = info.get('players')
        response['tablesLeft'] = info.get('tables')
        response['prizePool'] = {'amount': info.get('bank') if info.get('bank') is not None else tt.get('bank'),
                                 'currency': 'PLAY'}
        response['dates'] = {'start': (tt.get('datesFixed') or tt.get('dates') or {}).get('start'),
                             'regEnd': (tt.get('datesFixed') or tt.get('dates') or {}).get('regEnd')}
        # Prefer the tournament's own blind structure: info.min/max can flap on
        # MTTs (observed values drifting between chips and currency).
        level_entry = None
        current_level = info.get('level')
        levels = tt.get('levels') or []
        if isinstance(current_level, int):
            level_entry = next((l for l in levels if l.get('id') == current_level), None)
        response['level'] = {'current': current_level,
                             'ante': (level_entry or {}).get('ante', info.get('ante')),
                             'smallBlind': (level_entry or {}).get('blind1', info.get('min')),
                             'bigBlind': (level_entry or {}).get('blind2', info.get('max')),
                             'source': 'tt.levels' if level_entry else 'info'}
        response['buyIn'] = {'amount': tt.get('buyInAmount'), 'text': None,
                             'startingStackChips': tt.get('buyInStake')}
        re_buy = tt.get('reBuy') or {}
        response['rebuy'] = {
            'available': (buy_in_info.get('type') in (1, 2)) if buy_in_info else None,
            'type': buy_in_info.get('type'),
            'cost': buy_in_info.get('amount', re_buy.get('buyIn')),
            'chipsPerUnit': buy_in_info.get('chips', re_buy.get('chips')),
            'unitsRemaining': buy_in_info.get('count'),
            'stackThresholdChips': re_buy.get('cond'),
        }
        re_entry = tt.get('reEntry') or {}
        response['reEntry'] = {
            'cost': re_entry.get('buyIn'), 'chipsPerUnit': re_entry.get('chips'),
            'maxUnits': re_entry.get('count'), 'used': tt.get('reEntryCount'),
            'allowedNow': None,
        }
        # Seat stacks are chip counts; expose them under the solver's own table only.
        seats = []
        for p in raw.get('players') or []:
            state = p.get('state') or {}
            if not p.get('exists') or state.get('name') is None:
                continue
            seats.append({'name': state.get('name'), 'stackChips': state.get('balance'),
                          'betChips': state.get('bet')})
        response['tableSeats'] = seats
    else:
        response['sources']['table'] = False

    cur = (lobby or {}).get('cur')
    listed = (lobby or {}).get('listed')
    detail = (lobby or {}).get('info')
    lobby_entry = cur if (cur and cur.get('id') == tournament_id) else listed
    if lobby_entry is not None:
        response['sources']['lobby'] = True
        response['name'] = play_chip_name(response.get('name') or lobby_entry.get('name'))
        response['status'] = response.get('status') or {'code': lobby_entry.get('status'),
                                                        'text': lobby_entry.get('statusText')}
        response['playersLeft'] = response.get('playersLeft') or lobby_entry.get('playersLeft')
        response['totalEntries'] = lobby_entry.get('totalEntries')
        response['prizePool'] = response.get('prizePool') or {'amount': lobby_entry.get('bank'), 'currency': 'PLAY'}
        response['buyIn'] = response.get('buyIn') or {'amount': lobby_entry.get('buyIn'),
                                                      'text': lobby_entry.get('buyInText')}
        response['dates'] = response.get('dates') or {'start': lobby_entry.get('sortDate'),
                                                      'regEnd': lobby_entry.get('regEndDate')}
        if response.get('reEntry') is not None and lobby_entry.get('reEntryAllowed') is not None:
            response['reEntry']['allowedNow'] = lobby_entry.get('reEntryAllowed')
        response['mySeatRoom'] = lobby_entry.get('room')
    else:
        response['sources']['lobby'] = False

    if detail is not None:
        response['sources']['lobbyDetail'] = True
        response['prizePool'] = response.get('prizePool') or {'amount': detail.get('bank'), 'currency': 'PLAY'}
        response['totalEntries'] = response.get('totalEntries') or detail.get('members')
        payouts = []
        for winner in detail.get('winners') or []:
            payouts.append({'place': winner.get('id'), 'amount': winner.get('amount'),
                            'text': winner.get('prizeText')})
        if payouts:
            response['payouts'] = payouts
        re_entry = detail.get('reEntry') or {}
        if response.get('reEntry') is not None:
            response['reEntry']['maxUnits'] = response['reEntry'].get('maxUnits') or re_entry.get('count')
            response['reEntry']['used'] = response['reEntry'].get('used') or detail.get('reEntryCount')
            response['reEntry']['chipsPerUnit'] = response['reEntry'].get('chipsPerUnit') or re_entry.get('chips')
            response['reEntry']['cost'] = response['reEntry'].get('cost') or re_entry.get('buyIn')
        response['lateRegistration'] = {'allowed': detail.get('lateRegistrationAllowed'),
                                        'endsIn': detail.get('lateRegistrationTimerText'),
                                        'endsAt': (detail.get('datesFixed') or {}).get('regEnd')}
        response['serverTime'] = detail.get('serverTime')
    else:
        response['sources']['lobbyDetail'] = False

    # Field order cleanup: drop keys that never got a value.
    return {k: v for k, v in response.items() if v is not None}


async def tournament_response(table_id=None, tournament_id=None):
    table_state = None
    resolved_tournament_id = tournament_id
    if table_id is not None:
        table_state = await read_state_with_retry(table_id, convert=False)
        if '_adjGameState' in table_state:
            # Second site: everything comes from the in-page tap cache.
            try:
                return adjarabet_state.tournament_payload(table_state)
            except ValueError as exc:
                raise ApiError(409, str(exc))
        if resolved_tournament_id is None:
            resolved_tournament_id = ((table_state.get('raw') or {}).get('tt') or {}).get('id')
    elif resolved_tournament_id is None:
        try:
            table_state = await read_state_with_retry(None, convert=False)
        except ApiError:
            raise ApiError(400, 'No table is open and no tournamentId was supplied')
        if '_adjGameState' in table_state:
            try:
                return adjarabet_state.tournament_payload(table_state)
            except ValueError as exc:
                raise ApiError(409, str(exc))
        resolved_tournament_id = ((table_state.get('raw') or {}).get('tt') or {}).get('id')
    if not isinstance(resolved_tournament_id, int):
        raise ApiError(400, 'A numeric tournamentId is required when the open table is not a tournament')
    try:
        lobby = await read_lobby_tournament(resolved_tournament_id)
    except ApiError as exc:
        if exc.status == 404:
            lobby = None  # lobby closed: serve the table-side data alone
        else:
            raise
    return merge_tournament_response(resolved_tournament_id, table_state, lobby)


ADJARABET_LOBBY_JS = r"""(async () => {
 const w=window.__adjWs;
 if(!w||w.readyState!==1) return {ok:false,error:'Lobby socket is not connected'};
 if(!window.__adjLobbyRecv){
   window.__adjLobbyRecv=[];
   const old=w.onmessage;
   w.onmessage=(ev)=>{
     try{
       const d=JSON.parse(ev.data);
       if(d&&d.t==='TournamentsList'){
         window.__adjLobbyRecv.push(d);
         if(window.__adjLobbyRecv.length>20) window.__adjLobbyRecv.shift();
       }
     }catch(e){}
     if(old) old(ev);
   };
 }
 window.__adjLobbyRecv.length=0;
 const id=Date.now()%1000000000;
 w.send(JSON.stringify({t:'GetTournamentsList',tournamentType:-1,id:id}));
 const deadline=Date.now()+6000;
 while(Date.now()<deadline){
   // the server correlates responses by srcMsgId, not by echoing the id
   const hit=window.__adjLobbyRecv.find(f=>f.srcMsgId===id);
   if(hit) return {ok:true,tournaments:hit.tournaments||[]};
   await new Promise(r=>setTimeout(r,120));
 }
 return {ok:false,error:'Tournament lobby list timed out'};
})()"""


async def _cdp_evaluate_async(expression, target_id, timeout=15.0):
    """Runtime.evaluate with awaitPromise on one ad-hoc CDP connection."""
    target = table_target(target_id)
    try:
        async with websockets.connect(target['webSocketDebuggerUrl'], max_size=20_000_000, open_timeout=5) as ws:
            await ws.send(json.dumps({'id': 1, 'method': 'Runtime.evaluate',
                'params': {'expression': expression, 'returnByValue': True, 'awaitPromise': True}}))
            while True:
                message = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
                if message.get('id') == 1:
                    if 'error' in message:
                        raise ApiError(502, str(message['error']))
                    result = message.get('result', {})
                    if result.get('exceptionDetails'):
                        raise ApiError(502, result['exceptionDetails'].get('text', 'CDP evaluation failed'))
                    return result.get('result', {}).get('value')
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(502, f'CDP request failed: {exc}')


async def _adjarabet_lobby_target():
    """An Adjarabet app tab sitting on the lobby screens without a table open.

    Tabs running a live game session are never touched (opening the lobby
    there would drop the session). A tab without the tap is armed first —
    arming reloads it, which is safe precisely because it has no session.
    When every app tab runs a table, a fresh lobby tab is opened in that
    Chrome; the lobby screens do not need a game session.
    """
    candidates = [t for t in cdp_target_lists()
                  if t.get('type') == 'page' and ADJARABET_MARKER in t.get('url', '')]
    if not candidates:
        raise ApiError(404, 'Poker lobby page is not open')
    idle = []
    for target in candidates:
        try:
            mode = await cdp_evaluate(
                "((window.__adjLive||{}).game ? 'table' : (window.__adjLive ? 'lobby' : 'bare'))",
                target['id'])
        except ApiError:
            continue
        if mode == 'lobby':
            return target
        if mode == 'bare':
            idle.append(target)
    if idle:
        target = idle[0]
    else:
        target = await _open_adjarabet_lobby_tab(candidates)
        if target is None:
            raise ApiError(409, 'Every poker lobby tab has an open table session')
    last_armed = ADJARABET_ARMED.get(target['id'], 0.0)
    if time.monotonic() - last_armed > 30:
        ADJARABET_ARMED[target['id']] = time.monotonic()
        try:
            await _adjarabet_arm_tap(target['id'])
        except ApiError:
            pass
    return target


def _adjarabet_lobby_url(candidates):
    """Lobby-tab URL derived from an open app tab: same origin, no tableId.

    Keeps the site name out of the source the same way the lobby origin
    filter does.
    """
    for target in candidates:
        parts = urllib.parse.urlsplit(target.get('url') or '')
        if not parts.netloc:
            continue
        query = [(key, value) for key, value in urllib.parse.parse_qsl(parts.query)
                 if key != 'tableId']
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc,
                                        parts.path or '/d/',
                                        urllib.parse.urlencode(query), ''))
    return None


def _browser_websocket_url(endpoint_netloc):
    """Browser-level WebSocket URL for Target.createTarget (/json/version)."""

    def _fetch():
        with urllib.request.urlopen(f'http://{endpoint_netloc}/json/version', timeout=5) as response:
            return json.loads(response.read().decode('utf-8')).get('webSocketDebuggerUrl')

    return asyncio.to_thread(_fetch)


async def _open_adjarabet_lobby_tab(candidates, attempts=20, delay=0.5):
    """Open a dedicated lobby tab (CDP Target.createTarget) and wait for it."""
    url = _adjarabet_lobby_url(candidates)
    if not url:
        return None
    endpoint = urllib.parse.urlsplit(candidates[0]['webSocketDebuggerUrl'])
    browser_ws = await _browser_websocket_url(endpoint.netloc)

    async def _open():
        async with websockets.connect(browser_ws, max_size=20_000_000, open_timeout=5) as ws:
            await ws.send(json.dumps({'id': 1, 'method': 'Target.createTarget',
                                      'params': {'url': url}}))
            while True:
                message = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if message.get('id') == 1:
                    return (message.get('result') or {}).get('targetId')

    try:
        new_id = await _open()
    except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException):
        return None
    if not new_id:
        return None
    for _ in range(attempts):
        await asyncio.sleep(delay)
        try:
            mode = await cdp_evaluate(
                "((window.__adjLive||{}).game ? 'table' : (window.__adjLive ? 'lobby' : 'bare'))",
                new_id)
        except ApiError:
            continue
        if mode in ('lobby', 'bare'):
            return {'id': new_id}
    return None


async def lobby_response():
    """Full tournament lobby list from the second site's lobby tab.

    The app answers GetTournamentsList with every lobby-row field up to the
    players-left counts; deeper per-tournament detail (payouts, rebuy offer)
    stays on GET /v1/tournament. Money is play chips.
    """
    target = await _adjarabet_lobby_target()
    payload = await _cdp_evaluate_async(ADJARABET_LOBBY_JS, target['id'])
    if not payload or not payload.get('ok'):
        raise ApiError(409, (payload or {}).get('error', 'Poker lobby is not ready'))
    entries = adjarabet_state.lobby_entries(payload.get('tournaments') or [])
    for entry in entries:
        # Exported names must never carry a currency token: '8 000 Gel GTD'
        # exports as '8 000 chips GTD'.
        if entry.get('name'):
            entry['name'] = play_chip_name(entry['name'])
    return {
        'amountUnit': 'PLAY',
        'tournamentCount': len(entries),
        'tournaments': entries,
    }


def anonymize_lobby(response):
    """Anonymized lobby projection: real MTT names never leave the VM."""
    cleaned = dict(response)
    cleaned['tournaments'] = [
        {key: value for key, value in entry.items() if key != 'name'}
        for entry in response.get('tournaments') or []
    ]
    return cleaned


async def list_tables(anonymized=False):
    tables = []
    for target in table_targets():
        table_id = target['id']
        try:
            state = await read_state_with_retry(table_id)
            info = state['raw'].get('info') or {}
            entry = {
                'tableId': table_id,
                'name': play_chip_name(info.get('name')),
                'gameType': (info.get('gType') or {}).get('name'),
                'bettingLimit': (info.get('gType') or {}).get('text'),
                'tournament': bool(info.get('tournament')),
                'hand': state.get('hand'),
                'actionRequired': state['actionRequired'],
                'availableActions': state['availableActions']
            }
            tables.append(entry)
        except ApiError as exc:
            tables.append({'tableId': table_id, 'error': exc.message})
    return {'amountUnit': 'BB', 'tableCount': len(tables), 'tables': tables}


class Handler(BaseHTTPRequestHandler):
    server_version = 'PokerTableAPI/1.0'

    def log_message(self, fmt, *args):
        print(f'{self.address_string()} {fmt % args}', flush=True)

    def send_json(self, status, payload):
        # Every response leaves with currency tokens rewritten as chips, so no
        # route (raw or anonymized, state/tournament/history/action) can leak a
        # currency word or symbol.
        body = json.dumps(scrub_currency(payload), ensure_ascii=False,
                          separators=(',', ':')).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        return hmac.compare_digest(self.headers.get('X-API-Key', ''), api_key())

    def do_GET(self):
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            table_id = query.get('tableId', [None])[0]
            anonymized = query.get('anonymized', ['0'])[0].strip().lower() in ('1', 'true', 'yes')
            if path == '/health':
                return self.send_json(200, {'status': 'ok'})
            if path not in ('/v1/table/state', '/v1/tables', '/v1/table/hands',
                            '/v1/table/history', '/v1/table/history/hand', '/v1/tournament',
                            '/v1/lobby'):
                return self.send_json(404, {'error': 'Not found'})
            if not self.authorized():
                return self.send_json(401, {'error': 'Missing or invalid X-API-Key'})
            if path == '/v1/lobby':
                result = asyncio.run(lobby_response())
                return self.send_json(200, anonymize_lobby(result) if anonymized else result)
            if path == '/v1/tables':
                return self.send_json(200, asyncio.run(list_tables(anonymized=anonymized)))
            if path == '/v1/tournament':
                query_tournament_id = query.get('tournamentId', [None])[0]
                try:
                    tournament_id = int(query_tournament_id) if query_tournament_id else None
                except ValueError:
                    return self.send_json(400, {'error': 'tournamentId must be an integer tournament id'})
                result = asyncio.run(tournament_response(table_id, tournament_id))
                return self.send_json(200, anonymize_tournament(result) if anonymized else result)
            if path == '/v1/table/hands':
                try:
                    limit = int(query.get('limit', ['50'])[0])
                except ValueError:
                    return self.send_json(400, {'error': 'limit must be an integer'})
                return self.send_json(200, history_hands_response(table_id, min(max(limit, 1), HISTORY_MAX_LIMIT)))
            if path == '/v1/table/history':
                try:
                    since = int(query.get('since', ['0'])[0])
                    limit = int(query.get('limit', [str(HISTORY_DEFAULT_LIMIT)])[0])
                except ValueError:
                    return self.send_json(400, {'error': 'since and limit must be integers'})
                result = asyncio.run(history_events_response(table_id, since, min(max(limit, 1), HISTORY_MAX_LIMIT)))
                return self.send_json(200, result)
            if path == '/v1/table/history/hand':
                try:
                    hand = int(query.get('hand', [''])[0])
                except ValueError:
                    return self.send_json(400, {'error': 'hand must be an integer hand id'})
                return self.send_json(200, history_hand_response(table_id, hand))
            state = outgoing_state(asyncio.run(read_state_with_retry(table_id)), anonymized)
            self.send_json(200, state)
        except ApiError as exc:
            self.send_json(exc.status, {'error': exc.message})
        except Exception as exc:
            self.send_json(500, {'error': f'{type(exc).__name__}: {exc}'})

    def do_POST(self):
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            anonymized = query.get('anonymized', ['0'])[0].strip().lower() in ('1', 'true', 'yes')
            if path not in ('/v1/table/action', '/v1/table/rebuy'):
                return self.send_json(404, {'error': 'Not found'})
            if not self.authorized():
                return self.send_json(401, {'error': 'Missing or invalid X-API-Key'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length <= 0 or length > 16384:
                    raise ValueError('Invalid body size')
                body = json.loads(self.rfile.read(length))
            except (ValueError, json.JSONDecodeError) as exc:
                raise ApiError(400, f'Invalid JSON body: {exc}')
            name = body.get('action')
            amount = body.get('amount')
            count = body.get('count')
            expected_hand = body.get('expectedHand')
            expected_state_version = body.get('expectedStateVersion')
            if expected_state_version is not None and not isinstance(expected_state_version, str):
                raise ApiError(400, 'expectedStateVersion must be a string')
            request_id = body.get('requestId')
            if request_id is not None:
                if isinstance(request_id, bool) or not isinstance(request_id, (str, int)) \
                        or str(request_id).strip() == '':
                    raise ApiError(400, 'requestId must be a non-empty string')
                request_id = str(request_id).strip()
            table_id = body.get('tableId') or query.get('tableId', [None])[0]
            with ACTION_LOCK:
                cache_key = (table_id or '', request_id) if request_id else None
                if cache_key is not None:
                    cached = _idempotency_lookup(cache_key)
                    if cached is not None:
                        replay = dict(cached)
                        replay['replayed'] = True
                        return self.send_json(200, replay)
                if path == '/v1/table/rebuy':
                    if name not in (None, 'rebuy'):
                        raise ApiError(400, 'rebuy endpoint does not accept other actions')
                    result = asyncio.run(perform_rebuy(amount, expected_hand, table_id, count,
                                                       anonymized=anonymized,
                                                       expected_state_version=expected_state_version))
                elif name == 'sitOutNH':
                    value = body.get('value')
                    result = asyncio.run(perform_sit_out(value, expected_hand, table_id,
                                                         anonymized=anonymized,
                                                         expected_state_version=expected_state_version))
                elif name in ('fold', 'check', 'call', 'bet', 'raise', 'allIn'):
                    result = asyncio.run(perform_action(name, amount, expected_hand, table_id,
                                                        anonymized=anonymized,
                                                        expected_state_version=expected_state_version))
                else:
                    raise ApiError(400, 'action must be fold, check, call, bet, raise, allIn, or sitOutNH')
                if request_id is not None:
                    result['requestId'] = request_id
                    if cache_key is not None:
                        _idempotency_store(cache_key, dict(result))
            self.send_json(200, result)
        except ApiError as exc:
            self.send_json(exc.status, {'error': exc.message})
        except Exception as exc:
            self.send_json(500, {'error': f'{type(exc).__name__}: {exc}'})


def bind_server(host, port, attempts=30, delay=2.0):
    """Create the HTTP server, retrying briefly if the port is still held.

    A held port (e.g. a previous instance draining, or a competing process
    mid-restart) must not exhaust the service manager's start limit: systemd
    burns its default 5-restarts-per-10s budget on instant bind failures.
    Retrying inside the process keeps one service attempt alive long enough
    for the port to free up.
    """
    last_error = None
    for attempt in range(attempts):
        try:
            return ThreadingHTTPServer((host, port), Handler)
        except OSError as exc:
            last_error = exc
            if attempt + 1 < attempts:
                print(
                    f'Bind to {host}:{port} failed ({exc}); '
                    f'retrying in {delay:g}s ({attempt + 2}/{attempts})',
                    flush=True,
                )
                time.sleep(delay)
    raise last_error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    api_key()  # Create/read the credential before accepting requests.
    server = bind_server(args.host, args.port)
    start_history_thread()
    print(f'Poker API listening on http://{args.host}:{args.port}', flush=True)
    print(f'API key file: {TOKEN_PATH}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
