"""Adapter for the Adjarabet new poker app (adjarabetnewpokerapp.adjarabet.com).

The app is a WebSocket-driven client with no Angular scope. Its live state is
cached on window.__adjLive by an injected tap (latest GameState/TableState
frames). This module maps that GameState onto the same envelope shape the
leader API exports: raw values in client-currency units (here: tetri, 1/100
GEL) with info.max = big blind, so convert_state_amounts_to_bb /
available_actions / anonymize_state all run unchanged.

Decoded from live frames:
- card index = rank*4 + suit (0-51, rank 0=2 ... 12=A); verified against the
  client's own hand label ("Pair of Queens" for indices 39,40,42,33,20).
- gs['s']: seat array; entries null when unoccupied. dn=display name,
  c=stack, b=street bet (absent when 0), d=hole cards "39;42" or "-1;-1".
- gs['m']: moves: ai=acting seat index, ci=our seat index, di=dealer index,
  r=street ordinal.
- gs['d']: c=board card indexes, p=pot (tetri).
- gs['sbv']/gs['bbv']: blinds in tetri.
- gs['f']: {mn, mx, s} bet/raise bounds for the acting seat (tetri).
- PlayEx action codes (client enum): fold=1, check=2, call=3, bet=8, raise=9,
  allIn=28. funds = amount in tetri (bet/raise total, call amount).
- PlayerCommand codes: 47 = sit out at next hand (enable), 48 = cancel it.
  GoToAway/ReturnFromAway ({tableId, playerEntryIdx}) sit out / sit back in
  immediately. Seat 'f' bitmask bit 1 (value 1) = away.
- RebuyRequest frame: {tournamentId (gs.tri), playerEntryIdx, chipsAmount, type}
  with type 82 = rebuy (chipsAmount = one unit) and 50 = double rebuy (2x
  chipsAmount); 65 = add-on. Unit size and cost come from the LobbyTournamentInfo
  response (rcha/rchc/rfee short keys) and the rebuy-period flags from
  PlayerInTournamentStatusNotification; the tap caches both.
"""

from datetime import datetime, timezone

RANKS = '23456789tjqka'

# Legal solver actions -> Adjarabet PlayEx 'action' codes.
ACTION_CODES = {'fold': 1, 'check': 2, 'call': 3, 'bet': 8, 'raise': 9, 'allIn': 28}
# Inverse: PlayEx/state last-action codes -> solver action names.
ACTION_CODES_INV = {code: name for name, code in ACTION_CODES.items()}

# PlayerCommand codes for the sit-out-next-hand toggle.
SIT_OUT_NEXT_HAND_ON = 47
SIT_OUT_NEXT_HAND_OFF = 48
# RebuyRequest 'type' codes (65 = add-on, not exposed yet).
REBUY_TYPE = 82
REBUY_2X_TYPE = 50
# Seat 'f' bitmask bit for the away (sat out) state.
AWAY_FLAG_BIT = 1

# In-page action sender: PlayEx frame over the tapped WebSocket.
PLAY_JS = r'''(() => {
  const L = window.__adjLive || {};
  const gs = (L.game || {}).gameState;
  const ws = window.__adjWs;
  if (!gs || !ws || ws.readyState !== 1) return {sent: false, error: 'Table socket is not ready'};
  const msg = {t: 'PlayEx', tableId: gs.ti, playerEntryIdx: 0, action: %d, funds: %d,
               subAction: 0, cardIndexes: [], id: Date.now()};
  ws.send(JSON.stringify(msg));
  return {sent: true};
})()'''

# In-page table command sender: PlayerCommand frame over the tapped WebSocket.
PLAYER_COMMAND_JS = r'''(() => {
  const L = window.__adjLive || {};
  const gs = (L.game || {}).gameState;
  const ws = window.__adjWs;
  if (!gs || !ws || ws.readyState !== 1) return {sent: false, error: 'Table socket is not ready'};
  ws.send(JSON.stringify({t: 'PlayerCommand', tableId: gs.ti, playerEntryIdx: 0,
                          command: %d, cardIndexes: [], id: Date.now()}));
  return {sent: true};
})()'''

# Sit back in immediately (the client's "I'm back" button).
RETURN_FROM_AWAY_JS = r'''(() => {
  const L = window.__adjLive || {};
  const gs = (L.game || {}).gameState;
  const ws = window.__adjWs;
  if (!gs || !ws || ws.readyState !== 1) return {sent: false, error: 'Table socket is not ready'};
  ws.send(JSON.stringify({t: 'ReturnFromAway', tableId: gs.ti, playerEntryIdx: 0, id: Date.now()}));
  return {sent: true};
})()'''

# Tournament rebuy/add-on: one frame per submission; chipsAmount in chips.
REBUY_REQUEST_JS = r'''(() => {
  const L = window.__adjLive || {};
  const gs = (L.game || {}).gameState;
  const ws = window.__adjWs;
  if (!gs || !ws || ws.readyState !== 1) return {sent: false, error: 'Table socket is not ready'};
  if (!gs.tri) return {sent: false, error: 'Table is not a tournament table'};
  ws.send(JSON.stringify({t: 'RebuyRequest', tournamentId: gs.tri, playerEntryIdx: 0,
                          chipsAmount: %d, type: %d, id: Date.now()}));
  return {sent: true};
})()'''


def card_token(index):
    """Adjarabet card index -> opaque card token (same shape as the leader feed).

    Rank 8 is a ten and is spelled '10' (card-10-<suit>), exactly like the
    leader client's tokens; the bare 't' form fails clients that parse
    card-(10|[2-9jqka])-[1-4] and is rejected as an invalid visible card.
    """
    if not isinstance(index, int) or index < 0:
        return None
    if index >= 52:
        return None
    rank = RANKS[index // 4]
    return f'card-{"10" if rank == "t" else rank}-{index % 4 + 1}'


def card_tokens(text):
    tokens = []
    if not isinstance(text, str):
        return tokens
    for part in text.split(';'):
        part = part.strip()
        if not part:
            continue
        try:
            token = card_token(int(part))
        except ValueError:
            token = None
        if token:
            tokens.append(token)
    return tokens


def _find_tournament_entry(node, tri, depth=0):
    """Locate our tournament inside a cached LobbyTournamentInfo frame.

    The wire shape nests the entry under `info` and keys the tournament id as
    `i` (single-tournament frames) — but tolerate other shapes (lists, `id`)
    by searching recursively for the entry whose id matches the table's
    tournament id and that carries the rebuy fields (rcha = rebuyChipsAmount
    short key).
    """
    if depth > 4 or node is None:
        return None
    if isinstance(node, dict):
        node_id = node.get('i', node.get('id'))
        if node_id == tri and 'rcha' in node:
            return node
        for value in node.values():
            found = _find_tournament_entry(value, tri, depth + 1)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_tournament_entry(value, tri, depth + 1)
            if found is not None:
                return found
    return None


def tournament_rebuy_offer(live, gs):
    """buyInInfo-shaped rebuy offer from cached lobby/status frames, or None.

    Mirrors the leader client's buyInInfo contract (type 1 = rebuy unit,
    count = units remaining, chips = chips one unit adds, amount = unit cost
    in raw currency so the shared BB converter converts it). All conditions
    come from the client's own data: the rebuy period must be active, the
    player must be allowed to rebuy, and units must remain (nra - nrmade).
    """
    tri = gs.get('tri')
    if not tri:
        return None
    entry = _find_tournament_entry((live or {}).get('tinfo'), tri) or {}
    status = (live or {}).get('tstatus') or {}
    chips = entry.get('rcha')
    if not isinstance(chips, (int, float)) or isinstance(chips, bool) or chips <= 0:
        return None
    if not status.get('isRebuyPeriodActive'):
        return None
    if status.get('rebuyAllowedPersonal') is False:
        return None
    allowed, made = entry.get('nra'), entry.get('nrmade') or 0
    if isinstance(allowed, (int, float)) and not isinstance(allowed, bool) and allowed > 0:
        remaining = max(0, int(allowed) - int(made or 0))
    else:
        remaining = 99  # no explicit cap advertised by the frame
    if remaining <= 0:
        return None
    cost = (entry.get('rchc') or 0) + (entry.get('rfee') or 0)
    return {'type': 1, 'count': remaining, 'chips': int(chips), 'amount': int(cost)}


def build_state(live, target_id, table_name=None):
    """Map window.__adjLive onto the normalized state envelope (pre-convert).

    table_name, when known (scraped from the page header), is exposed as
    raw.info.name so /v1/tables and /v1/table/state carry it like the leader feed.
    Raises ValueError when no live GameState is available.
    """
    game = (live or {}).get('game') or {}
    gs = game.get('gameState') or {}
    bbv = gs.get('bbv')
    if not isinstance(bbv, (int, float)) or bbv <= 0:
        raise ValueError('Table state is not available')

    sbv = gs.get('sbv')
    moves = gs.get('m') or {}
    ci = moves.get('ci')
    ai = moves.get('ai')
    di = moves.get('di')

    seats = gs.get('s') or []

    def bet_of(seat):
        return (seat or {}).get('b') or 0

    max_bet = max([bet_of(s) for s in seats] + [0])

    players = []
    for i, seat in enumerate(seats):
        if seat is None:
            players.append({'exists': False, 'pos': i})
            continue
        cards = card_tokens(seat.get('d'))
        seat_state = {
            'name': seat.get('dn'),
            'balance': seat.get('c'),
            'bet': bet_of(seat),
            # la == 1 is the fold action code; absent la means not folded.
            'active': seat.get('la') != 1,
            # away (sat out) bit from the seat's player-flag bitmask.
            'away': bool((seat.get('f') or 0) & AWAY_FLAG_BIT),
            # last-action code (1 fold, 2 check, 3 call, 8 bet, 9 raise, 28 allIn);
            # the history recorder diffs this to emit exact actions.
            '_la': seat.get('la'),
        }
        entry = {'exists': True, 'pos': i, 'state': seat_state,
                 'cards': {'cards': [{'card': t, 'open': True} for t in cards]}}
        players.append(entry)

    def hero_seat_index():
        """Resolve the solver's own seat index.

        m.ci (clientIndex) is the authoritative source, but the server omits
        it or sends the 255 sentinel in broadcast frame variants. Fallback:
        the personal summary ss.hcm embeds the hero's best-five card indexes
        (hole cards included), and no opponent's hole card can appear in our
        own combination — so the seat whose open cards all sit inside that
        index set is the hero.
        """
        if isinstance(ci, int) and 0 <= ci < len(seats) and seats[ci] is not None:
            return ci, 'm.ci'
        hcm = ((gs.get('ss') or {}).get('hcm') or '')
        if isinstance(hcm, str):
            for token in hcm.split('.'):
                parts = [p.strip() for p in token.strip().split(';')]
                if len(parts) >= 2 and all(p.isdigit() for p in parts):
                    combo = {int(p) for p in parts}
                    for i, seat in enumerate(seats):
                        if not seat:
                            continue
                        cards = seat.get('d')
                        if not isinstance(cards, str) or ';' not in cards:
                            continue
                        indexes = [int(p) for p in cards.split(';') if p.strip().lstrip('-').isdigit()]
                        if len(indexes) >= 2 and all(value in combo for value in indexes):
                            return i, 'ss.hcm'
                    break
        return None, None

    hero, hero_source = hero_seat_index()
    me_seat = seats[hero] if hero is not None else None
    buttons = {}
    limits = gs.get('f') or {}
    if hero is not None and ai == hero and me_seat is not None:
        mn, mx = limits.get('mn'), limits.get('mx')
        my_bet = bet_of(me_seat)
        my_stack = me_seat.get('c') or 0
        to_call = max(0, max_bet - my_bet)
        buttons['fold'] = True
        buttons['check'] = to_call <= 0
        if to_call > 0:
            buttons['call'] = to_call
        if isinstance(mn, (int, float)) and isinstance(mx, (int, float)) and mx >= mn:
            buttons['bet' if max_bet <= 0 else 'raise'] = [mn, mx]
        if my_stack > 0:
            buttons['allIn'] = my_stack

    board = card_tokens((gs.get('d') or {}).get('c'))
    # The sit-out-next-hand control exists for every occupied seat (the
    # client renders the checkbox whenever the player is seated); the
    # current toggle state is not part of the GameState frames.
    table_buttons = {'sitOutNH': True} if me_seat is not None else {}
    raw = {
        'info': {'tournament': bool(gs.get('tri')), 'max': bbv, 'min': sbv,
                 'gType': {'name': 'Holdem', 'text': 'NL'},
                 'name': table_name},
        'me': {'index': hero, 'idx': hero, 'buttons': buttons,
               '_heroSource': hero_source},
        'players': players,
        'table': {
            'mainPot': (gs.get('d') or {}).get('p') or 0,
            'cards': {'cards': [{'card': t, 'open': True} for t in board]},
        },
        'dealer': di,
        'timeBank': (gs.get('t') or {}).get('tm'),
        'buttons': table_buttons,
    }
    offer = tournament_rebuy_offer(live, gs)
    if offer:
        raw['buyInInfo'] = offer
    return {
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'targetId': target_id,
        'hand': gs.get('gi'),
        'actionRequired': False,
        'availableActions': [],
        'upcomingActions': None,
        'raw': raw,
    }


def tournament_payload(table_state):
    """Build the /v1/tournament payload from the Adjarabet tap cache.

    Mirrors the leader response contract: amounts are play-chip values
    (amountUnit PLAY), names may be currency-scrubbed at the HTTP boundary.
    Data sources: GameState (tournament id, blinds, seat stacks),
    LobbyTournamentInfo (buy-in, guaranteed pool, dates, entrants, rebuy
    fields), PlayerInTournamentStatusNotification (rebuy period flags) and
    TournamentPrizeDistributionResponse (the payout ladder).
    """
    raw = (table_state or {}).get('raw') or {}
    gs = (table_state or {}).get('_adjGameState') or {}
    lobby = (table_state or {}).get('_adjLobby') or {}
    tinfo = (lobby.get('tinfo') or {}).get('info') or {}
    tstatus = lobby.get('tstatus') or {}
    payouts_frame = lobby.get('payouts') or {}
    tri = gs.get('tri')
    if not isinstance(tri, int):
        raise ValueError('The open table is not a tournament table')

    buy_in_info = raw.get('buyInInfo') or {}
    response = {
        'tournamentId': tri,
        'amountUnit': 'PLAY',
        'sources': {'table': True, 'lobby': bool(tinfo), 'lobbyDetail': bool(payouts_frame)},
        'name': tinfo.get('n'),
        'status': {'code': tinfo.get('st')},
        'totalEntries': tinfo.get('np'),
        'prizePool': {'amount': tinfo.get('gp'), 'currency': 'PLAY'},
        'dates': {'start': tinfo.get('sd')},
        # The GameState blinds are the live level values (sbv/bbv).
        'level': {'smallBlind': raw.get('info', {}).get('min'),
                  'bigBlind': raw.get('info', {}).get('max'),
                  'source': 'gameState'},
        'buyIn': {'amount': tinfo.get('b'), 'entryFee': tinfo.get('e'),
                  'startingStackChips': tinfo.get('sf')},
        'rebuy': {
            'available': bool(buy_in_info),
            'type': buy_in_info.get('type'),
            'cost': buy_in_info.get('amount'),
            'chipsPerUnit': buy_in_info.get('chips'),
            'unitsRemaining': buy_in_info.get('count'),
            'stackThresholdChips': tinfo.get('rhthr'),
            'periodSecondsLeft': tstatus.get('secondsToRebuyPeriodEnd'),
            'personal': tstatus.get('rebuyAllowedPersonal'),
        },
        'lateRegistration': {'endsIn': tstatus.get('secondsToLateRegistrationPeriodEnd')},
        'tableSeats': [
            {'name': (p.get('state') or {}).get('name'),
             'stackChips': (p.get('state') or {}).get('balance'),
             'betChips': (p.get('state') or {}).get('bet'), 'away': (p.get('state') or {}).get('away')}
            for p in raw.get('players') or []
            if p.get('exists') and (p.get('state') or {}).get('name') is not None
        ],
    }
    me_index = (raw.get('me') or {}).get('index')
    mine = (raw.get('players') or [])[me_index] if isinstance(me_index, int) \
        and 0 <= me_index < len(raw.get('players') or []) else None
    if mine and mine.get('state'):
        response['myStackChips'] = mine['state'].get('balance')

    table = payouts_frame.get('distributionTable') or []
    if table:
        response['payouts'] = [
            {'placeFrom': entry.get('pf'), 'placeTo': entry.get('pt'),
             'amount': entry.get('mpa'), 'sharePct': entry.get('mpp')}
            for entry in table
        ]
    future = payouts_frame.get('futurePrizeDistributionTable') or []
    if future:
        response['futurePayouts'] = [
            {'placeFrom': entry.get('pfm'), 'placeTo': entry.get('pto'),
             'amountPerPlayer': entry.get('npp')}
            for entry in future
        ]
    return {key: value for key, value in response.items() if value is not None}


# TournamentInfoData wire field map (decoded from the EvenBet client DTO chunk):
# short keys -> meaning. The lobby list response (TournamentsList) carries its
# items in this shape, exactly like LobbyTournamentInfo under 'info'.
TOURNAMENT_INFO_FIELDS = {
    'i': 'id', 'n': 'name', 'tt': 'tournamentType', 'sd': 'startDate',
    'rd': 'registrationDate', 'lrtl': 'lateRegistrationTimeLimit',
    'st': 'seatingTime', 's': 'state', 'b': 'buyIn', 'e': 'entryFee',
    'na': 'numberPlayersActive', 'mx': 'maxPlayers', 'mn': 'minPlayers',
    'np': 'numberPlayers', 'g': 'gameType', 'm': 'moneyType', 'p': 'potType',
    'tm': 'baseTimeout', 'f': 'flags', 'f2': 'flags2', 'gp': 'guaranteedPrize',
    'ts': 'tableSize', 'uc': 'useCoupons', 'tp': 'prizeDistribution',
    'chs': 'changedState', 'npre': 'numPlayersReEntry',
    'npzp': 'numPrizePlaces', 'rds': 'resumeDate', 'nup': 'numUniquePlayers',
    'efm': 'entryFeeMoneyType', 'dpm': 'destPrizeMoneyType',
}


def lobby_entries(tournaments_raw):
    """Map wire TournamentInfoData items onto lobby-list API entries.

    Only the lobby-row fields up to the players-left counts are exported —
    no payout ladders, no rebuy detail. Money values stay raw play-chip
    numbers (the envelope labels them amountUnit PLAY); dates pass through
    as the client supplies them.
    """
    entries = []
    for item in tournaments_raw or []:
        if not isinstance(item, dict):
            continue
        mapped = {name: item[key] for key, name in TOURNAMENT_INFO_FIELDS.items()
                  if key in item}
        entry = {
            'tournamentId': mapped.get('id'),
            'name': mapped.get('name'),
            'state': mapped.get('state'),
            'tournamentType': mapped.get('tournamentType'),
            'gameType': mapped.get('gameType'),
            'startDate': mapped.get('startDate'),
            'registrationDate': mapped.get('registrationDate'),
            'lateRegistrationTimeLimit': mapped.get('lateRegistrationTimeLimit'),
            'buyIn': {'amount': mapped.get('buyIn'), 'entryFee': mapped.get('entryFee')},
            'minPlayers': mapped.get('minPlayers'),
            'maxPlayers': mapped.get('maxPlayers'),
            'totalEntries': mapped.get('numberPlayers'),
            'playersActive': mapped.get('numberPlayersActive'),
            'guaranteedPrize': mapped.get('guaranteedPrize'),
            'tableSize': mapped.get('tableSize'),
        }
        entry = {key: value for key, value in entry.items() if value is not None}
        if entry.get('tournamentId') is not None:
            entries.append(entry)
    return entries


def funds_for(command, state):
    """Amount in tetri for a validated solver command (PlayEx 'funds')."""
    action = command['action']
    if action in ('bet', 'raise'):
        return int(round(command['amount'] * state.get('_bigBlind', 0)))
    if action in ('call', 'allIn'):
        for item in state.get('availableActions') or []:
            if item.get('action') == action:
                return int(round(item.get('amount', 0) * state.get('_bigBlind', 0)))
    return 0
