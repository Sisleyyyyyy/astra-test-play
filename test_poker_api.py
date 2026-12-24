import asyncio
import json
import os
import random
import shutil
import unittest

import poker_api
import adjarabet_state
from poker_api import (anonymize_state, anonymize_tournament, ApiError, available_actions,
                       outgoing_state, play_chip_name, read_state_with_retry, scrub_currency,
                       validate_action, validate_rebuy, validate_sit_out)


class PokerApiTests(unittest.TestCase):
    def state(self):
        return {
            'hand': 123,
            'raw': {
                'me': {'buttons': {
                    'fold': True, 'check': False, 'call': 0.6,
                    'bet': None, 'raise': [0.6, 1.9], 'allIn': 3.5,
                    'advance': {'bet': ['call'], 'raise': []}
                }}
            }
        }

    def sit_out_state(self):
        state = self.state()
        state['raw']['buttons'] = {'autoMuck': True, 'sitOutNH': False, 'amountSuffixBB': True, 'standUp': False}
        state['raw']['me']['index'] = 2
        return state

    def rebuy_state(self):
        state = self.sit_out_state()
        state['raw']['info'] = {'tournament': False}
        state['raw']['buyInInfo'] = {'type': 0}
        state['raw']['me']['buttons']['buyInMin'] = 1.0
        state['raw']['me']['buttons']['buyIn'] = 50.0
        return state

    def test_available_actions_include_amounts_and_upcoming_actions(self):
        actions = available_actions(self.state())
        by_name = {a['action']: a for a in actions}
        self.assertEqual(by_name['call']['amount'], 0.6)
        self.assertEqual(by_name['raise']['min'], 0.6)
        self.assertEqual(by_name['raise']['max'], 1.9)
        self.assertEqual(by_name['allIn']['amount'], 3.5)
        self.assertNotIn('check', by_name)

    def test_bind_server_retries_transient_port_conflicts(self):
        calls = []

        class FakeServer:
            def __init__(self, address, handler):
                calls.append(address)
                if len(calls) < 3:
                    raise OSError(98, 'Address already in use')

        original = poker_api.ThreadingHTTPServer
        poker_api.ThreadingHTTPServer = FakeServer
        try:
            server = poker_api.bind_server('127.0.0.1', 8765, attempts=5, delay=0)
        finally:
            poker_api.ThreadingHTTPServer = original
        self.assertIsInstance(server, FakeServer)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], ('127.0.0.1', 8765))

    def test_bind_server_raises_after_exhausting_retries(self):
        class FakeServer:
            def __init__(self, address, handler):
                raise OSError(98, 'Address already in use')

        original = poker_api.ThreadingHTTPServer
        poker_api.ThreadingHTTPServer = FakeServer
        try:
            with self.assertRaises(OSError):
                poker_api.bind_server('127.0.0.1', 8765, attempts=2, delay=0)
        finally:
            poker_api.ThreadingHTTPServer = original

    def test_validate_action_rejects_stale_hand(self):
        with self.assertRaisesRegex(ValueError, 'Stale hand'):
            validate_action(self.state(), 'call', None, 122)

    def test_validate_action_rejects_unavailable_check(self):
        with self.assertRaisesRegex(ValueError, 'not currently available'):
            validate_action(self.state(), 'check', None, 123)

    def test_validate_raise_checks_bounds(self):
        with self.assertRaisesRegex(ValueError, 'between'):
            validate_action(self.state(), 'raise', 2.0, 123)
        action = validate_action(self.state(), 'raise', 1.0, 123)
        self.assertEqual(action, {'action': 'raise', 'amount': 1.0})

    def test_available_actions_shift_raise_bounds_by_posted_bet(self):
        # The table's raise bounds are amounts added to the seat's current bet;
        # the API exposes them as resulting totals, so a 0.5 BB posted blind
        # moves [2.5, 129.2] to [3.0, 129.7].
        state = self.state()
        state['raw']['me']['idx'] = 1
        state['raw']['me']['buttons']['raise'] = [2.5, 129.2]
        state['raw']['players'] = [
            {'state': {'bet': 2}}, {'state': {'bet': 0.5}},
            {'state': {'bet': 1}}, {'state': {'bet': 0}}]
        actions = {a['action']: a for a in available_actions(state)}
        self.assertEqual(actions['raise']['min'], 3.0)
        self.assertEqual(actions['raise']['max'], 129.7)
        self.assertEqual(validate_action(state, 'raise', 3.0, 123)['amount'], 3.0)
        with self.assertRaisesRegex(ValueError, 'between'):
            validate_action(state, 'raise', 2.5, 123)

    def test_solver_command_to_client_accounts_for_posted_bet(self):
        from poker_api import solver_command_to_client
        state = {'raw': {
            'me': {'idx': 1},
            'players': [{'state': {'bet': 2}}, {'state': {'bet': 0.5}}],
            'raise': {'currentBet': 0},
        }}
        # Total 9 BB with 0.5 BB already posted: the client adds its argument
        # to the posted bet, so pass 8.5 (its currentBet is 0 on this snapshot).
        cmd = solver_command_to_client({'action': 'raise', 'amount': 9.0}, 1, state)
        self.assertEqual(cmd, {'action': 'raise', 'amount': 8.5})
        # When the client's currentBet already tracks the posted blind, its
        # own subtraction is compensated and the argument is the total.
        state['raw']['raise']['currentBet'] = 0.5
        cmd = solver_command_to_client({'action': 'raise', 'amount': 9.0}, 1, state)
        self.assertEqual(cmd, {'action': 'raise', 'amount': 9.0})
        # No posted bet: the total is passed through unchanged.
        state['raw']['players'][1]['state']['bet'] = 0
        state['raw']['raise']['currentBet'] = 0
        cmd = solver_command_to_client({'action': 'raise', 'amount': 9.0}, 1, state)
        self.assertEqual(cmd, {'action': 'raise', 'amount': 9.0})

    def test_validate_sit_out_defaults_to_true(self):
        command = validate_sit_out(self.sit_out_state(), None, 123)
        self.assertEqual(command, {'action': 'sitOutNH', 'value': True})

    def test_validate_sit_out_accepts_explicit_false(self):
        command = validate_sit_out(self.sit_out_state(), False, 123)
        self.assertEqual(command, {'action': 'sitOutNH', 'value': False})

    def test_validate_sit_out_rejects_stale_hand(self):
        with self.assertRaisesRegex(ValueError, 'Stale hand'):
            validate_sit_out(self.sit_out_state(), True, 122)

    def test_validate_sit_out_rejects_missing_control(self):
        state = self.sit_out_state()
        del state['raw']['buttons']['sitOutNH']
        with self.assertRaisesRegex(ValueError, 'not currently available'):
            validate_sit_out(state, True, 123)

    def test_validate_sit_out_rejects_unoccupied_seat(self):
        state = self.sit_out_state()
        state['raw']['me']['index'] = None
        with self.assertRaisesRegex(ValueError, 'not occupied'):
            validate_sit_out(state, True, 123)

    def test_validate_sit_out_rejects_non_boolean_value(self):
        with self.assertRaisesRegex(ValueError, 'boolean'):
            validate_sit_out(self.sit_out_state(), 'yes', 123)

    def test_validate_rebuy_happy_path_within_limits(self):
        command = validate_rebuy(self.rebuy_state(), 25.0, 123)
        self.assertEqual(command, {'action': 'rebuy', 'mode': 'play', 'amount': 25.0, 'min': 1.0, 'max': 50.0})

    def test_validate_rebuy_defaults_to_maximum_top_up(self):
        command = validate_rebuy(self.rebuy_state(), None, 123)
        self.assertEqual(command['amount'], 50.0)

    def test_validate_rebuy_rejects_stale_hand(self):
        with self.assertRaisesRegex(ValueError, 'Stale hand'):
            validate_rebuy(self.rebuy_state(), 25.0, 122)

    def tournament_state(self):
        """MTT state shaped like the live client: buyInInfo carries the rebuy offer."""
        state = self.sit_out_state()
        state['raw']['info'] = {'tournament': True, 'name': '2 000 GEL Freeroll 10 Fixed'}
        state['raw']['buyInInfo'] = {'type': 1, 'amount': 2.0, 'chips': 100000, 'level': 1, 'count': 998}
        return state

    def test_validate_tournament_rebuy_defaults_to_one_unit(self):
        command = validate_rebuy(self.tournament_state(), None, 123)
        self.assertEqual(command, {
            'action': 'rebuy', 'mode': 'tournament', 'tournamentMode': 'rebuy',
            'count': 1, 'cost': 2.0, 'chips': 100000, 'remaining': 998})

    def test_validate_tournament_rebuy_accepts_double_rebuy(self):
        command = validate_rebuy(self.tournament_state(), None, 123, count=2)
        self.assertEqual(command['count'], 2)

    def test_validate_tournament_rebuy_accepts_add_on_mode(self):
        state = self.tournament_state()
        state['raw']['buyInInfo']['type'] = 2
        command = validate_rebuy(state, None, 123)
        self.assertEqual(command['tournamentMode'], 'addOn')

    def test_validate_tournament_rebuy_rejects_stale_hand(self):
        with self.assertRaisesRegex(ValueError, 'Stale hand'):
            validate_rebuy(self.tournament_state(), None, 122, count=1)

    def test_validate_tournament_rebuy_rejects_unoccupied_seat(self):
        state = self.tournament_state()
        state['raw']['me']['index'] = None
        with self.assertRaisesRegex(ValueError, 'not occupied'):
            validate_rebuy(state, None, 123)

    def test_validate_tournament_rebuy_rejects_missing_offer(self):
        state = self.tournament_state()
        state['raw']['buyInInfo'] = {}
        with self.assertRaisesRegex(ValueError, 'not currently available'):
            validate_rebuy(state, None, 123)

    def test_validate_tournament_rebuy_rejects_play_chip_mode(self):
        state = self.tournament_state()
        state['raw']['buyInInfo'] = {'type': 0}
        with self.assertRaisesRegex(ValueError, 'not currently available'):
            validate_rebuy(state, None, 123)

    def test_validate_tournament_rebuy_rejects_no_units_remaining(self):
        state = self.tournament_state()
        state['raw']['buyInInfo']['count'] = 0
        with self.assertRaisesRegex(ValueError, 'No tournament rebuy units remain'):
            validate_rebuy(state, None, 123)

    def test_validate_tournament_rebuy_rejects_invalid_counts(self):
        for bad in (0, 3, 1.5, '1', True):
            with self.assertRaisesRegex(ValueError, 'count must be 1'):
                validate_rebuy(self.tournament_state(), None, 123, count=bad)

    def test_validate_tournament_rebuy_rejects_play_style_amount(self):
        with self.assertRaisesRegex(ValueError, 'does not take an amount'):
            validate_rebuy(self.tournament_state(), 25.0, 123)

    def test_validate_tournament_rebuy_rejects_more_units_than_remain(self):
        state = self.tournament_state()
        state['raw']['buyInInfo']['count'] = 1
        with self.assertRaisesRegex(ValueError, 'only 1 remain'):
            validate_rebuy(state, None, 123, count=2)

    def test_validate_rebuy_rejects_unoccupied_seat(self):
        state = self.rebuy_state()
        state['raw']['me']['index'] = None
        with self.assertRaisesRegex(ValueError, 'not occupied'):
            validate_rebuy(state, 25.0, 123)

    def test_validate_rebuy_rejects_non_play_buy_in_mode(self):
        state = self.rebuy_state()
        state['raw']['buyInInfo'] = {'type': 2}
        with self.assertRaisesRegex(ValueError, 'play-chip mode'):
            validate_rebuy(state, 25.0, 123)

    def test_validate_rebuy_rejects_missing_limits(self):
        state = self.rebuy_state()
        state['raw']['me']['buttons']['buyIn'] = None
        with self.assertRaisesRegex(ValueError, 'not currently exposed'):
            validate_rebuy(state, 25.0, 123)

    def test_validate_rebuy_rejects_exhausted_top_up_allowance(self):
        state = self.rebuy_state()
        state['raw']['me']['buttons']['buyIn'] = -43
        with self.assertRaisesRegex(ValueError, 'cannot add play chips'):
            validate_rebuy(state, None, 123)

    def test_validate_rebuy_rejects_out_of_bounds_amount(self):
        with self.assertRaisesRegex(ValueError, 'between'):
            validate_rebuy(self.rebuy_state(), 0.5, 123)
        with self.assertRaisesRegex(ValueError, 'between'):
            validate_rebuy(self.rebuy_state(), 50.5, 123)

    def test_validate_rebuy_rejects_non_numeric_amount(self):
        with self.assertRaisesRegex(ValueError, 'positive number'):
            validate_rebuy(self.rebuy_state(), '25', 123)
        with self.assertRaisesRegex(ValueError, 'positive number'):
            validate_rebuy(self.rebuy_state(), True, 123)

    def test_currency_state_is_converted_to_big_blinds(self):
        from poker_api import convert_state_amounts_to_bb
        state = self.state()
        state['raw']['info'] = {'min': 0.1, 'max': 0.2}
        state['raw']['table'] = {'mainPot': 1.3}
        state['raw']['players'] = [{'balance': 3.4, 'state': {'balance': 3.4, 'bet': 0.2}}]
        converted = convert_state_amounts_to_bb(state)
        self.assertEqual(converted['raw']['info'], {'min': 0.5, 'max': 1.0})
        self.assertEqual(converted['raw']['table']['mainPot'], 6.5)
        self.assertEqual(converted['raw']['players'][0]['balance'], 17.0)
        self.assertEqual(converted['raw']['me']['buttons']['call'], 3.0)
        self.assertEqual(converted['raw']['me']['buttons']['raise'], [3.0, 9.5])

    def test_rebuy_limits_are_converted_to_big_blinds(self):
        from poker_api import convert_state_amounts_to_bb
        state = self.rebuy_state()
        state['raw']['info'] = {'tournament': False, 'min': 0.1, 'max': 0.2}
        converted = convert_state_amounts_to_bb(state)
        self.assertEqual(converted['raw']['me']['buttons']['buyInMin'], 5.0)
        self.assertEqual(converted['raw']['me']['buttons']['buyIn'], 250.0)
        self.assertEqual(validate_rebuy(converted, 100.0, 123)['amount'], 100.0)

    def test_solver_bb_raise_is_converted_back_to_currency(self):
        from poker_api import solver_command_to_client
        command = solver_command_to_client({'action': 'raise', 'amount': 5.0}, 0.2)
        self.assertEqual(command, {'action': 'raise', 'amount': 1.0})

    def test_table_selection_supports_multiple_tables(self):
        from poker_api import select_table_target
        targets = [
            {'id': 'table-a', 'type': 'page', 'url': 'https://poker.example.com/room.jsp'},
            {'id': 'table-b', 'type': 'page', 'url': 'https://poker.example.com/room.jsp'}
        ]
        self.assertEqual(select_table_target(targets, 'table-b')['id'], 'table-b')
        self.assertEqual(select_table_target(targets, None)['id'], 'table-a')
        with self.assertRaisesRegex(ValueError, 'not found'):
            select_table_target(targets, 'missing')

    def test_state_read_retries_transient_failures(self):
        calls = []

        async def flaky_read(table_id=None, convert=True):
            calls.append(table_id)
            if len(calls) < 3:
                raise ApiError(409, 'GameController scope not found')
            return {'hand': 123}

        original = poker_api.read_state
        poker_api.read_state = flaky_read
        try:
            state = asyncio.run(read_state_with_retry('table-a', attempts=3, delay=0))
        finally:
            poker_api.read_state = original
        self.assertEqual(state, {'hand': 123})
        self.assertEqual(calls, ['table-a', 'table-a', 'table-a'])

    def test_state_read_retry_gives_up_after_attempts(self):
        async def failing_read(table_id=None, convert=True):
            raise ApiError(502, 'CDP request failed: boom')

        original = poker_api.read_state
        poker_api.read_state = failing_read
        try:
            with self.assertRaisesRegex(ApiError, 'boom'):
                asyncio.run(read_state_with_retry('table-a', attempts=3, delay=0))
        finally:
            poker_api.read_state = original

    def test_state_read_retry_does_not_retry_other_statuses(self):
        calls = []

        async def missing_read(table_id=None, convert=True):
            calls.append(table_id)
            raise ApiError(404, 'Table target table-a not found')

        original = poker_api.read_state
        poker_api.read_state = missing_read
        try:
            with self.assertRaises(ApiError):
                asyncio.run(read_state_with_retry('table-a', attempts=3, delay=0))
        finally:
            poker_api.read_state = original
        self.assertEqual(len(calls), 1)

    def test_rebuy_bb_amount_is_converted_back_to_currency(self):
        from poker_api import solver_command_to_client
        command = solver_command_to_client({'action': 'rebuy', 'amount': 25.0}, 0.2)
        self.assertEqual(command, {'action': 'rebuy', 'amount': 5.0})


class TournamentEndpointTests(unittest.TestCase):
    def table_state(self):
        return {
            'hand': 4340,
            'raw': {
                'info': {'name': '2 000 GEL Freeroll 10 Fixed', 'tournament': True,
                         'players': 144, 'tables': 27, 'bank': 2000,
                         'level': 13, 'ante': 120, 'min': 600, 'max': 1200},
                'tt': {'id': 243292, 'status': 5, 'statusText': 'მიმდინარე',
                       'buyInAmount': 0, 'buyInStake': 3000,
                       'reBuy': {'buyIn': 2, 'chips': 100000, 'cond': 120000},
                       'reEntry': {'buyIn': 2, 'chips': 100000, 'count': 10},
                       'reEntryCount': 1,
                       'levels': [{'id': 12, 'ante': 100, 'blind1': 500, 'blind2': 1000},
                                  {'id': 13, 'ante': 120, 'blind1': 600, 'blind2': 1200}],
                       'dates': {'start': '2026-12-22T14:00:00.000Z', 'regEnd': '2026-12-22T17:05:00.000Z'}},
                'buyInInfo': {'type': 1, 'amount': 2, 'chips': 100000, 'count': 996},
                'players': [
                    {'exists': True, 'state': {'name': 'shadymoney', 'balance': 160253, 'bet': 0}},
                    {'exists': True, 'state': {'name': 'Gelich', 'balance': 278617, 'bet': 400}},
                    {'exists': False, 'state': {'name': None, 'balance': 0, 'bet': 0}},
                ],
            },
        }

    def lobby(self):
        return {
            'ok': True,
            'cur': {'id': 243292, 'name': '2 000 GEL Freeroll 10 Fixed', 'status': 5,
                    'playersLeft': 144, 'totalEntries': 1000, 'bank': 2000,
                    'buyIn': 0, 'buyInText': 'უფასო', 'reEntryAllowed': False,
                    'registered': True, 'room': 'Tournament 243292 #187',
                    'startDate': '22/12 18:00'},
            'info': {'id': 243292, 'name': '2 000 GEL Freeroll 10 Fixed', 'bank': 2000,
                     'members': 1000, 'reEntryCount': 1,
                     'reEntry': {'buyIn': 2, 'chips': 100000, 'count': 10},
                     'winners': [{'id': 1, 'amount': '200.00', 'prizeText': '200.00 ₾'},
                                 {'id': 2, 'amount': '200.00', 'prizeText': '200.00 ₾'}],
                     'lateRegistrationAllowed': True,
                     'lateRegistrationTimerText': '00:55:46',
                     'datesFixed': {'regEnd': '2026-12-22T17:05:03.000Z'},
                     'serverTime': '2026-12-22T15:50:43.000Z'},
            'listed': None,
        }

    def test_merge_includes_players_prizes_and_rebuy(self):
        from poker_api import merge_tournament_response
        response = merge_tournament_response(243292, self.table_state(), self.lobby())
        self.assertEqual(response['tournamentId'], 243292)
        self.assertEqual(response['sources'], {'table': True, 'lobby': True, 'lobbyDetail': True})
        self.assertEqual(response['playersLeft'], 144)
        self.assertEqual(response['tablesLeft'], 27)
        self.assertEqual(response['totalEntries'], 1000)
        self.assertEqual(response['prizePool'], {'amount': 2000, 'currency': 'PLAY'})
        self.assertEqual(response['level'], {'current': 13, 'ante': 120, 'smallBlind': 600,
                                             'bigBlind': 1200, 'source': 'tt.levels'})
        self.assertEqual(response['rebuy'], {'available': True, 'type': 1, 'cost': 2, 'chipsPerUnit': 100000,
                                             'unitsRemaining': 996, 'stackThresholdChips': 120000})
        self.assertEqual(response['reEntry']['used'], 1)
        self.assertEqual(response['reEntry']['allowedNow'], False)
        self.assertEqual(response['payouts'],
                         [{'place': 1, 'amount': '200.00', 'text': '200.00 ₾'},
                          {'place': 2, 'amount': '200.00', 'text': '200.00 ₾'}])
        self.assertEqual(response['lateRegistration'], {'allowed': True, 'endsIn': '00:55:46',
                                                        'endsAt': '2026-12-22T17:05:03.000Z'})
        self.assertEqual(response['mySeatRoom'], 'Tournament 243292 #187')
        self.assertEqual(response['tableSeats'][0], {'name': 'shadymoney', 'stackChips': 160253, 'betChips': 0})
        self.assertEqual(response['tableSeats'][1]['betChips'], 400)
        self.assertEqual(len(response['tableSeats']), 2)

    def test_merge_serves_table_only_when_lobby_closed(self):
        from poker_api import merge_tournament_response
        response = merge_tournament_response(243292, self.table_state(), None)
        self.assertEqual(response['sources'], {'table': True, 'lobby': False, 'lobbyDetail': False})
        self.assertNotIn('payouts', response)
        self.assertEqual(response['playersLeft'], 144)

    def test_merge_serves_lobby_only_when_no_table_open(self):
        from poker_api import merge_tournament_response
        response = merge_tournament_response(243292, None, self.lobby())
        self.assertEqual(response['sources'], {'table': False, 'lobby': True, 'lobbyDetail': True})
        self.assertEqual(response['playersLeft'], 144)
        self.assertEqual(response['totalEntries'], 1000)
        self.assertEqual(response['payouts'][0]['place'], 1)

    def test_merge_ignores_lobby_entry_for_a_different_tournament(self):
        from poker_api import merge_tournament_response
        lobby = self.lobby()
        lobby['cur']['id'] = 999
        lobby['listed'] = None
        response = merge_tournament_response(243292, self.table_state(), lobby)
        self.assertEqual(response['sources']['lobby'], False)
        self.assertTrue(response['sources']['lobbyDetail'])
        # Table-side data is still served; totals fall back to the detail payload.
        self.assertEqual(response['playersLeft'], 144)
        self.assertEqual(response['totalEntries'], 1000)

    def test_tournament_id_must_be_numeric(self):
        original_read = poker_api.read_state_with_retry

        async def cash_table(table_id=None, **kwargs):
            return {'hand': 1, 'raw': {'tt': {'id': None}}}

        poker_api.read_state_with_retry = cash_table
        try:
            with self.assertRaisesRegex(poker_api.ApiError, 'numeric tournamentId'):
                asyncio.run(poker_api.tournament_response(None, None))
        finally:
            poker_api.read_state_with_retry = original_read

    def test_tournament_response_requires_tournament_id_without_table(self):
        original_read = poker_api.read_state_with_retry

        async def missing_table(table_id=None, **kwargs):
            raise poker_api.ApiError(404, 'No open poker table target found')

        poker_api.read_state_with_retry = missing_table
        try:
            with self.assertRaisesRegex(poker_api.ApiError, 'No table is open and no tournamentId'):
                asyncio.run(poker_api.tournament_response(None, None))
        finally:
            poker_api.read_state_with_retry = original_read


def history_seat(pos, name, balance, bet, cards_count=2, cards_open=False,
                 open_cards=(), bubble_text=None, bubble_type=None, bubble_show=False):
    """Build one seat entry shaped like the raw players[] items (amounts already in BB)."""
    return {
        'exists': True,
        'pos': pos,
        'action': {'show': bubble_show, 'text': {'text1': bubble_text}, 'type': bubble_type},
        'state': {'name': name, 'balance': balance, 'bet': bet, 'cardsCount': cards_count},
        'balance': balance,
        'cards': {'cardsOpen': cards_open, 'cards': [{'card': c, 'open': True} for c in open_cards]},
    }


def history_state(hand, seats, board=(), pot=0.0, dealer=0, ts='2026-12-19T08:00:00.000000+00:00'):
    """Build a state snapshot shaped like read_state() output (amounts already in BB)."""
    return {
        'timestamp': ts,
        'hand': hand,
        'raw': {
            'info': {'name': 'Holdem Ukraine #1', 'min': 0.5, 'max': 1.0},
            'table': {'mainPot': pot, 'cards': {'cards': [{'card': c, 'open': True} for c in board]}},
            'dealer': dealer,
            'players': seats,
        },
    }


class HistoryRecorderTests(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile
        self.history_dir = tempfile.mkdtemp()
        self._original_dir = poker_api.HISTORY_DIR
        poker_api.HISTORY_DIR = self.history_dir
        self._shutil = shutil

    def tearDown(self):
        poker_api.HISTORY_DIR = self._original_dir
        self._shutil.rmtree(self.history_dir, ignore_errors=True)

    def recorder(self):
        return poker_api.TableHistory('table-h')

    def events(self, recorder, etype=None):
        return [e for e in recorder.events if etype is None or e['type'] == etype]

    def test_first_snapshot_starts_a_partial_hand_without_blinds(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 100.0, 1.0),
            history_seat(2, 'B', 100.0, 0.5),
        ]))
        starts = self.events(recorder, 'hand_start')
        self.assertEqual(len(starts), 1)
        self.assertTrue(starts[0]['partial'])
        self.assertEqual(self.events(recorder, 'blinds'), [])

    def test_every_recorded_event_carries_its_table_id(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 100.0, 1.0),
            history_seat(2, 'B', 100.0, 0.5),
        ]))
        self.assertTrue(recorder.events)
        for event in recorder.events:
            self.assertEqual(event['tableId'], 'table-h')

    def test_reloaded_events_are_backfilled_with_table_id(self):
        import json as _json
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 100.0, 1.0),
            history_seat(2, 'B', 100.0, 0.5),
        ]))
        path = recorder.persist_path
        persisted = [_json.loads(line) for line in open(path, encoding='utf-8') if line.strip()]
        with open(path, 'w', encoding='utf-8') as handle:
            for event in persisted:
                event.pop('tableId', None)
                handle.write(_json.dumps(event, ensure_ascii=False, separators=(',', ':')) + '\n')
        reloaded = self.recorder()
        self.assertTrue(reloaded.events)
        for event in reloaded.events:
            self.assertEqual(event['tableId'], 'table-h')

    def test_blinds_are_classified_on_a_genuine_hand_start(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 100.0, 1.0), history_seat(2, 'B', 100.0, 0.5)], ts='2026-12-19T08:00:00+00:00'))
        recorder.process(history_state(101, [
            history_seat(0, 'A', 100.0, 0.5), history_seat(2, 'B', 99.0, 1.0)], ts='2026-12-19T08:01:00+00:00'))
        blinds = self.events(recorder, 'blinds')
        self.assertEqual(len(blinds), 1)
        posts = {(p['pos'], p['blind']): p['amount'] for p in blinds[0]['posts']}
        self.assertEqual(posts[(0, 'sb')], 0.5)
        self.assertEqual(posts[(2, 'bb')], 1.0)

    def test_bet_call_raise_and_allin_classification(self):
        recorder = self.recorder()
        # Hand 100: A posted the BB (1.0), B posted the SB (0.5).
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.5, 0.5)]))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.0, 1.0)]))   # B calls 0.5 more
        recorder.process(history_state(100, [
            history_seat(0, 'A', 97.0, 3.0), history_seat(2, 'B', 99.0, 1.0)]))   # A raises to 3
        recorder.process(history_state(100, [
            history_seat(0, 'A', 97.0, 3.0), history_seat(2, 'B', 95.5, 3.0)]))   # B calls 3 more
        recorder.process(history_state(100, [
            history_seat(0, 'A', 94.0, 6.0), history_seat(2, 'B', 95.5, 3.0)]))   # A raises to 6
        recorder.process(history_state(100, [
            history_seat(0, 'A', 0.0, 100.0), history_seat(2, 'B', 95.5, 3.0)]))  # A all-in to 100
        kinds = [(e['pos'], e['action'], e['bet'], e['added']) for e in self.events(recorder, 'action')]
        self.assertIn((2, 'call', 1.0, 0.5), kinds)
        self.assertIn((0, 'raise', 3.0, 2.0), kinds)
        self.assertIn((2, 'call', 3.0, 2.0), kinds)
        self.assertIn((0, 'raise', 6.0, 3.0), kinds)
        self.assertIn((0, 'allIn', 100.0, 94.0), kinds)
        # Contributions accumulate every positive delta.
        self.assertEqual(recorder.last['players'][0]['contributions'], 100.0)

    def test_action_events_carry_total_and_allin_flag(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.5, 0.5)]))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.0, 1.0)]))   # B calls
        recorder.process(history_state(100, [
            history_seat(0, 'A', 0.0, 100.0), history_seat(2, 'B', 99.0, 1.0)]))  # A all-in
        actions = self.events(recorder, 'action')
        call = [e for e in actions if e['action'] == 'call'][0]
        self.assertFalse(call['allIn'])
        self.assertEqual(call['total'], 1.0)
        allin = [e for e in actions if e['action'] == 'allIn'][-1]
        self.assertTrue(allin['allIn'])
        self.assertEqual(allin['total'], 100.0)

    def test_fold_check_and_bet_after_street_reset(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0, bubble_type=3, bubble_text='BB'),
            history_seat(2, 'B', 99.5, 0.5)], pot=1.5))
        # A checks (green bubble appears, no bet change).
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0, bubble_type=3, bubble_text='ჩეკი', bubble_show=True),
            history_seat(2, 'B', 99.5, 0.5)], pot=1.5, ts='2026-12-19T08:00:01+00:00'))
        # Flop arrives: street event with the public cards.
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 0.0), history_seat(2, 'B', 99.5, 0.0)],
            board=('card-4-2', 'card-k-2', 'card-k-4'), pot=1.5, ts='2026-12-19T08:00:02+00:00'))
        # First postflop bet with an empty street is classified as 'bet'.
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 0.0), history_seat(2, 'B', 97.5, 2.0)],
            board=('card-4-2', 'card-k-2', 'card-k-4'), pot=1.5, ts='2026-12-19T08:00:03+00:00'))
        # A folds: cards removed without a bubble change.
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 0.0, cards_count=0), history_seat(2, 'B', 97.5, 2.0)],
            board=('card-4-2', 'card-k-2', 'card-k-4'), pot=3.5, ts='2026-12-19T08:00:04+00:00'))
        streets = self.events(recorder, 'street')
        self.assertEqual(len(streets), 1)
        self.assertEqual(streets[0]['street'], 'flop')
        self.assertEqual(streets[0]['cards'], ['card-4-2', 'card-k-2', 'card-k-4'])
        kinds = [(e['pos'], e['action'], e['street']) for e in self.events(recorder, 'action')]
        self.assertIn((0, 'check', 'preflop'), kinds)
        self.assertIn((2, 'bet', 'flop'), kinds)
        self.assertIn((0, 'fold', 'flop'), kinds)

    def test_hand_end_computes_awards_rake_and_showdown(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0, open_cards=('card-q-1', 'card-9-1'), cards_open=True),
            history_seat(2, 'B', 99.5, 0.5)], ts='2026-12-19T08:00:00+00:00'))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 96.0, 4.0, open_cards=('card-q-1', 'card-9-1'), cards_open=True),
            history_seat(2, 'B', 99.5, 0.5)], pot=4.5, ts='2026-12-19T08:00:05+00:00'))
        # Pot 4.5 collected; rake 0.5 taken; B wins 4.0. Next hand blinds are already posted.
        recorder.process(history_state(101, [
            history_seat(0, 'A', 95.0, 1.0), history_seat(2, 'B', 103.0, 0.5)], ts='2026-12-19T08:00:10+00:00'))
        ends = self.events(recorder, 'hand_end')
        self.assertEqual(len(ends), 1)
        awards = {(a['pos']): a['amount'] for a in ends[0]['awards']}
        self.assertEqual(awards[0], 0.0)
        self.assertEqual(awards[2], 4.0)
        self.assertEqual(ends[0]['rake'], 0.5)
        self.assertEqual(ends[0]['pot'], 4.5)
        showdown = {(s['pos']): s['cards'] for s in ends[0]['showdown']}
        self.assertEqual(showdown[0], ['card-q-1', 'card-9-1'])
        summary = recorder.hands[100]['summary']
        self.assertEqual(summary['rake'], 0.5)
        self.assertEqual(summary['durationMs'], 10000)

    def test_no_private_cards_leak_into_the_feed(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0),
            history_seat(2, 'B', 99.5, 0.5, open_cards=('card-q-1',), cards_open=False)]))
        recorder.process(history_state(101, [
            history_seat(0, 'A', 99.0, 0.5), history_seat(2, 'B', 100.0, 1.0)]))
        blob = repr(list(recorder.events))
        # B's cards were never turned open (cardsOpen false), so they must not appear.
        self.assertNotIn('card-q-1', blob)
        self.assertNotIn('holeCards', blob)

    def test_events_since_and_limit_paging(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [history_seat(0, 'A', 100.0, 1.0)]))
        recorder.process(history_state(101, [history_seat(0, 'A', 100.0, 1.0)]))
        page = recorder.events_since(since=0, limit=2)
        self.assertEqual([e['seq'] for e in page['events']], [1, 2])
        self.assertEqual(page['nextSince'], 2)
        self.assertTrue(page['hasMore'])
        second = recorder.events_since(since=page['nextSince'], limit=10)
        self.assertEqual([e['type'] for e in second['events']], ['hand_start', 'blinds'])
        self.assertFalse(second['hasMore'])
        self.assertEqual(recorder.events_since(since=second['lastSeq'])['events'], [])

    def test_history_survives_restart_via_disk_persistence(self):
        first = self.recorder()
        first.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.5, 0.5)]))
        first.process(history_state(101, [
            history_seat(0, 'A', 95.0, 1.0), history_seat(2, 'B', 103.0, 0.5)]))
        seq_after_first = first.seq
        second = self.recorder()
        self.assertEqual(second.seq, seq_after_first)
        self.assertEqual([e['seq'] for e in second.events], [e['seq'] for e in first.events])
        detail = second.hand_detail(100)
        self.assertIsNotNone(detail)
        self.assertEqual(detail['summary']['rake'], 0.5)
        self.assertIsNone(second.hand_detail(999999))

    def test_hand_detail_contains_full_event_sequence(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.5, 0.5)]))
        recorder.process(history_state(101, [
            history_seat(0, 'A', 99.0, 0.5), history_seat(2, 'B', 100.0, 1.0)]))
        detail = recorder.hand_detail(100)
        types = [e['type'] for e in detail['events']]
        self.assertEqual(types[0], 'hand_start')
        self.assertEqual(types[-1], 'hand_end')
        self.assertEqual({e['hand'] for e in detail['events']}, {100})

    def test_blinds_posted_after_hand_start_are_not_bets(self):
        # Live tables often post the blinds one poll tick after the hand id flips.
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 100.0, 0.0), history_seat(2, 'B', 100.0, 0.0)]))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.5, 0.5, bubble_text='ფოლდი'),
            history_seat(2, 'B', 99.0, 1.0, bubble_text='მაქი')], pot=1.5))
        kinds = [(e['type'], e['posts'][0]['blind']) for e in self.events(recorder, 'blinds')]
        self.assertIn(('blinds', 'sb'), kinds)
        self.assertIn(('blinds', 'bb'), kinds)
        # No misclassified 'bet' actions for the blind posts.
        self.assertEqual([e for e in self.events(recorder, 'action')], [])

    def test_call_merged_with_sweep_is_recovered_from_the_bubble(self):
        # River: the opponent bet 3, the player calls 3 and the pot is swept
        # inside one observation gap — the bet never observed above 0.
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.5, 0.5)], pot=1.5))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 0.0), history_seat(2, 'B', 99.5, 0.0)],
            board=('card-2-1', 'card-3-1', 'card-4-1'), pot=1.5))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 0.0), history_seat(2, 'B', 96.5, 3.0)],
            board=('card-2-1', 'card-3-1', 'card-4-1'), pot=1.5))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 96.0, 0.0, bubble_type=3, bubble_text='ქოლი 3 BB', bubble_show=True),
            history_seat(2, 'B', 96.5, 0.0)],
            board=('card-2-1', 'card-3-1', 'card-4-1', 'card-5-1'), pot=4.5))
        recorder.process(history_state(101, [
            history_seat(0, 'A', 95.0, 1.0), history_seat(2, 'B', 100.5, 0.5)]))
        end = self.events(recorder, 'hand_end')[0]
        contributed = {c['pos']: c['amount'] for c in end['contributed']}
        self.assertEqual(contributed[0], 4.0)  # blind 1 + recovered river call 3
        awards = {a['pos']: a['amount'] for a in end['awards']}
        # Awards are chips collected back from the pot (final - start + contributed),
        # the same semantics as test_hand_end_computes_awards_rake_and_showdown:
        # A lost the river call and collected 0; the fixture's stack deltas give
        # B 101 - 100 + 3.5 = 4.5 collected.
        self.assertEqual(awards[0], 0.0)
        self.assertEqual(awards[2], 4.5)
        self.assertEqual(end['pot'], 4.5)

    def test_phantom_actions_after_award_are_suppressed(self):
        # Muck/bubble noise right after the pot is awarded must not become folds.
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0, bubble_text='ბეთი 1 BB'), history_seat(2, 'B', 99.5, 0.5)], pot=1.5))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 0.0, bubble_type=1, bubble_text='ფოლდი', bubble_show=True, cards_count=0),
            history_seat(2, 'B', 99.5, 0.0, bubble_type=3, bubble_text='ჩექი', bubble_show=True)], pot=0.0))
        self.assertEqual([e for e in self.events(recorder, 'action')], [])

    def test_hand_end_reports_the_highest_observed_pot(self):
        recorder = self.recorder()
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.5, 0.5)], pot=1.5))
        recorder.process(history_state(100, [
            history_seat(0, 'A', 96.0, 4.0), history_seat(2, 'B', 99.5, 0.5)], pot=4.5))
        # Pot swept to the winner (mainPot null) before the next hand id appears.
        recorder.process(history_state(100, [
            history_seat(0, 'A', 95.0, 0.0), history_seat(2, 'B', 103.0, 0.0)], pot=None))
        recorder.process(history_state(101, [
            history_seat(0, 'A', 95.0, 0.5), history_seat(2, 'B', 103.0, 1.0)], pot=1.5))
        end = self.events(recorder, 'hand_end')[0]
        self.assertEqual(end['pot'], 4.5)

    def test_partial_reconstruction_is_marked_in_summary(self):
        recorder = self.recorder()
        # First observation is already mid-hand, so hand 100 is a partial record.
        recorder.process(history_state(100, [
            history_seat(0, 'A', 99.0, 1.0), history_seat(2, 'B', 99.5, 0.5)], pot=1.5))
        recorder.process(history_state(101, [
            history_seat(0, 'A', 95.0, 0.5), history_seat(2, 'B', 103.0, 1.0)], pot=1.5))
        end = self.events(recorder, 'hand_end')[0]
        self.assertTrue(end['partial'])
        self.assertTrue(recorder.hands[100]['summary']['partial'])


class ApiKeyStoreTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self._env = dict(os.environ)
        os.environ.pop('POKER_API_KEY', None)
        self._token_path = poker_api.TOKEN_PATH
        self._legacy_path = poker_api.TOKEN_LEGACY_PATH
        poker_api.TOKEN_PATH = os.path.join(self.tmp, 'poker-api-token.txt')
        poker_api.TOKEN_LEGACY_PATH = os.path.join(self.tmp, 'scratch', 'poker-api-token.txt')

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        poker_api.TOKEN_PATH = self._token_path
        poker_api.TOKEN_LEGACY_PATH = self._legacy_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_token_file_migrates_legacy_credential_instead_of_rotating(self):
        os.makedirs(os.path.dirname(poker_api.TOKEN_LEGACY_PATH), mode=0o700, exist_ok=True)
        with open(poker_api.TOKEN_LEGACY_PATH, 'w', encoding='utf-8') as handle:
            handle.write('legacy-shared-key\n')
        self.assertEqual(poker_api.api_key(), 'legacy-shared-key')
        self.assertTrue(os.path.exists(poker_api.TOKEN_PATH))
        self.assertEqual(poker_api.api_key(), 'legacy-shared-key')

    def test_absent_legacy_file_generates_a_stable_key(self):
        first = poker_api.api_key()
        self.assertTrue(first)
        self.assertEqual(poker_api.api_key(), first)

    def test_key_file_is_written_with_owner_only_permissions(self):
        poker_api.api_key()
        mode = os.stat(poker_api.TOKEN_PATH).st_mode & 0o777
        self.assertEqual(mode, 0o600)


class FakeCdpResponse:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._payload


class MultiCdpTests(unittest.TestCase):
    def setUp(self):
        self._orig_urls = poker_api.DEBUG_URLS
        self._orig_markers = poker_api.ROOM_TARGET_MARKERS
        self._orig_urlopen = poker_api.urllib.request.urlopen
        poker_api.ROOM_TARGET_MARKERS = ['/room.jsp']

    def tearDown(self):
        poker_api.DEBUG_URLS = self._orig_urls
        poker_api.ROOM_TARGET_MARKERS = self._orig_markers
        poker_api.urllib.request.urlopen = self._orig_urlopen

    def fake_urlopen(self, mapping, dead=frozenset()):
        def handler(url, timeout=None):
            if url in dead:
                raise poker_api.urllib.error.URLError(f'{url} down')
            return FakeCdpResponse(mapping[url])
        return handler

    def test_table_targets_merge_across_endpoints(self):
        poker_api.DEBUG_URLS = ['http://127.0.0.1:9333/json/list',
                                'http://127.0.0.1:9334/json/list']
        poker_api.urllib.request.urlopen = self.fake_urlopen({
            'http://127.0.0.1:9333/json/list':
                [{'type': 'page', 'id': 'a', 'url': 'https://poker.example.com/room.jsp'},
                 {'type': 'page', 'id': 'lobby', 'url': 'https://www.example.com/ka/play/poker'}],
            'http://127.0.0.1:9334/json/list':
                [{'type': 'page', 'id': 'b', 'url': 'https://poker.example2.com/room.jsp'}],
        })
        targets = poker_api.table_targets()
        self.assertEqual(sorted(t['id'] for t in targets), ['a', 'b'])
        # page_targets merges too.
        self.assertEqual([t['id'] for t in poker_api.page_targets('/play/poker')], ['lobby'])

    def test_table_targets_tolerate_a_dead_endpoint(self):
        poker_api.DEBUG_URLS = ['http://127.0.0.1:9333/json/list',
                                'http://127.0.0.1:9334/json/list']
        poker_api.urllib.request.urlopen = self.fake_urlopen({
            'http://127.0.0.1:9333/json/list':
                [{'type': 'page', 'id': 'a', 'url': 'https://poker.example.com/room.jsp'}],
        }, dead={'http://127.0.0.1:9334/json/list'})
        targets = poker_api.table_targets()
        self.assertEqual([t['id'] for t in targets], ['a'])

    def test_table_targets_raise_when_every_endpoint_is_dead(self):
        poker_api.DEBUG_URLS = ['http://127.0.0.1:9333/json/list',
                                'http://127.0.0.1:9334/json/list']
        poker_api.urllib.request.urlopen = self.fake_urlopen({}, dead=set(poker_api.DEBUG_URLS))
        with self.assertRaises(poker_api.ApiError) as ctx:
            poker_api.table_targets()
        self.assertEqual(ctx.exception.status, 503)


class AdjarabetAdapterTests(unittest.TestCase):
    def live(self):
        return {'game': {'gameState': {
            'ti': 701002, 'gi': 67493351, 'sbv': 15, 'bbv': 30,
            'd': {'c': '28;12;20', 'p': 1830},
            'm': {'r': 2, 'ai': 3, 'ci': 1, 'di': 2},
            'f': {'mn': 30, 'mx': 2732, 's': 30},
            't': {'tm': 14},
            's': [
                {'dn': 'Bziki1982', 'c': 461, 'la': 3, 'd': '-1;-1'},
                {'dn': 'Slimy', 'c': 2851, 'd': '39;42'},
                {'dn': 'gogalooo', 'c': 2292, 'la': 1, 'd': '-1;-1'},
                None,
                {'dn': 'Giga9999', 'c': 11146, 'la': 3, 'd': '-1;-1'},
            ],
        }}}

    def test_card_index_decoding(self):
        self.assertEqual(adjarabet_state.card_token(42), 'card-q-3')
        self.assertEqual(adjarabet_state.card_token(32), 'card-10-1')  # ten spells '10', not 't'
        self.assertEqual(adjarabet_state.card_tokens('32;51'), ['card-10-1', 'card-a-4'])
        self.assertEqual(adjarabet_state.card_token(0), 'card-2-1')
        self.assertEqual(adjarabet_state.card_tokens('39;42'), ['card-j-4', 'card-q-3'])
        self.assertEqual(adjarabet_state.card_tokens('-1;-1'), [])
        self.assertIsNone(adjarabet_state.card_token(-1))

    def test_build_state_maps_live_game_onto_leader_envelope(self):
        state = adjarabet_state.build_state(self.live(), 'TARGET')
        raw = state['raw']
        self.assertEqual(state['hand'], 67493351)
        self.assertEqual(raw['info']['max'], 30)          # big blind (tetri)
        self.assertEqual(raw['info']['min'], 15)          # small blind (tetri)
        self.assertEqual(raw['info']['tournament'], False)
        self.assertEqual(raw['dealer'], 2)
        self.assertEqual(raw['table']['mainPot'], 1830)
        self.assertEqual([c['card'] for c in raw['table']['cards']['cards']],
                         ['card-9-1', 'card-5-1', 'card-7-1'])
        self.assertEqual(raw['me']['idx'], 1)
        me = raw['players'][1]
        self.assertEqual(me['state']['name'], 'Slimy')
        self.assertEqual([c['card'] for c in me['cards']['cards']], ['card-j-4', 'card-q-3'])
        self.assertFalse(raw['players'][2]['state']['active'])  # la=1 -> folded
        self.assertFalse(raw['players'][3]['exists'])
        # Not our turn (ai=3 != ci=1): no actions offered.
        self.assertEqual(poker_api.available_actions(state), [])

    def test_hero_fallback_when_client_index_missing(self):
        # Broadcast frame variant: no m.ci at all; the personal summary
        # ss.hcm carries our hole-card indexes instead.
        live = self.live()
        gs = live['game']['gameState']
        del gs['m']['ci']
        gs['ss'] = {'hc': 'J', 'hcm': 'J.39;42.H.H'}
        state = adjarabet_state.build_state(live, 'TARGET')
        self.assertEqual(state['raw']['me']['idx'], 1)
        self.assertEqual(state['raw']['me']['_heroSource'], 'ss.hcm')
        me = state['raw']['players'][1]
        self.assertEqual([c['card'] for c in me['cards']['cards']], ['card-j-4', 'card-q-3'])

    def test_hero_fallback_when_client_index_is_sentinel(self):
        # 255 is the server's "no client index" sentinel and must not leak.
        live = self.live()
        gs = live['game']['gameState']
        gs['m']['ci'] = 255
        gs['ss'] = {'hcm': 'J.39;42.H.H'}
        state = adjarabet_state.build_state(live, 'TARGET')
        self.assertEqual(state['raw']['me']['idx'], 1)
        self.assertNotIn('me', state['raw']['players'], None)

    def test_hero_unknown_when_no_summary_and_no_client_index(self):
        live = self.live()
        gs = live['game']['gameState']
        del gs['m']['ci']
        state = adjarabet_state.build_state(live, 'TARGET')
        self.assertIsNone(state['raw']['me']['idx'])
        self.assertEqual(poker_api.available_actions(state), [])

    def test_our_turn_builds_buttons_and_bb_conversion(self):
        live = self.live()
        live['game']['gameState']['m']['ai'] = 1     # our turn
        live['game']['gameState']['s'][0]['b'] = 120  # someone bet 120 tetri
        live['game']['gameState']['s'][1]['c'] = 2732  # our stack = f.mx (all-in)
        state = adjarabet_state.build_state(live, 'TARGET')
        state = poker_api._finalize_state(state, convert=True)
        actions = {a['action']: a for a in state['availableActions']}
        self.assertIn('fold', actions)
        self.assertIn('call', actions)
        self.assertEqual(actions['call']['amount'], 4)       # 120 tetri = 4 BB
        self.assertIn('raise', actions)                     # facing a bet -> raise
        self.assertEqual(actions['raise']['min'], 1)        # 30 tetri = 1 BB
        self.assertEqual(actions['raise']['max'], 91.066667)  # 2732 tetri
        self.assertEqual(actions['allIn']['amount'], 91.066667)
        self.assertTrue(state['actionRequired'])
        # funds for a raise are the total amount in minor currency units
        cmd = {'action': 'raise', 'amount': 4.5}
        self.assertEqual(adjarabet_state.funds_for(cmd, state), 135)

    def tournament_live(self):
        live = self.live()
        live['game']['gameState']['tri'] = 1331485
        # Real LobbyTournamentInfo wire shape: entry nested under 'info',
        # tournament id keyed as 'i', short field names.
        live['tinfo'] = {'t': 'LobbyTournamentInfo', 'id': 76920970, 'srcMsgId': 1069,
                         'info': {'i': 1331485, 'n': '50,000 Welcome Back Tournament',
                                  'st': 10, 'sd': '2026-12-24 17:00:00', 'np': 960,
                                  'gp': 5000000, 'b': 2200, 'e': 300, 'sf': 50000,
                                  'rcha': 50000, 'rchc': 2200, 'rfee': 300,
                                  'nrmade': 520, 'rhthr': 120000}}
        live['tstatus'] = {'t': 'PlayerInTournamentStatusNotification',
                           'isRebuyPeriodActive': True, 'rebuyAllowedPersonal': True}
        return live

    def test_tournament_flag_and_rebuy_offer(self):
        state = adjarabet_state.build_state(self.tournament_live(), 'TARGET')
        raw = state['raw']
        self.assertTrue(raw['info']['tournament'])
        # No nra cap in the frame -> unlimited remaining (99 sentinel).
        self.assertEqual(raw['buyInInfo'],
                         {'type': 1, 'count': 99, 'chips': 50000, 'amount': 2500})
        self.assertTrue(raw['buttons']['sitOutNH'])  # control offered while seated
        # Tournament table without cached lobby data: flagged, but no offer.
        no_info = {'game': {'gameState': dict(self.live()['game']['gameState'], tri=99)}}
        bare = adjarabet_state.build_state(no_info, 'T')
        self.assertTrue(bare['raw']['info']['tournament'])
        self.assertNotIn('buyInInfo', bare['raw'])
        # Non-tournament table: no offer either.
        self.assertNotIn('buyInInfo', adjarabet_state.build_state(self.live(), 'T')['raw'])

    def test_rebuy_offer_survives_bb_conversion(self):
        state = poker_api._finalize_state(
            adjarabet_state.build_state(self.tournament_live(), 'T'), convert=True)
        offer = state['raw']['buyInInfo']
        self.assertAlmostEqual(offer['amount'], 83.333333)  # 2500 minor units / 30
        self.assertEqual(offer['chips'], 50000)             # chips stay chips
        cmd = poker_api.validate_rebuy(state, None, state['hand'], count=1)
        self.assertEqual(cmd['mode'], 'tournament')
        self.assertEqual(cmd['chips'], 50000)
        self.assertEqual(cmd['count'], 1)
        cmd2 = poker_api.validate_rebuy(state, None, state['hand'], count=2)
        self.assertEqual(cmd2['count'], 2)
        # Explicit cap nearly exhausted (nra 3 - nrmade 2): only 1 unit remains.
        one_left = adjarabet_state.build_state(
            {**self.tournament_live(),
             'tinfo': {'info': {'i': 1331485, 'rcha': 50000, 'nra': 3, 'nrmade': 2}}},
            'T')
        with self.assertRaises(ValueError):
            poker_api.validate_rebuy(one_left, None, one_left['hand'], count=2)
        # Exhausted cap: no offer at all.
        exhausted = adjarabet_state.build_state(
            {**self.tournament_live(),
             'tinfo': {'info': {'i': 1331485, 'rcha': 50000, 'nra': 3, 'nrmade': 3}}},
            'T')
        self.assertNotIn('buyInInfo', exhausted['raw'])

    def test_seat_away_flag(self):
        live = self.live()
        live['game']['gameState']['s'][1]['f'] = 1  # away bit set
        state = adjarabet_state.build_state(live, 'TARGET')
        self.assertTrue(state['raw']['players'][1]['state']['away'])
        self.assertFalse(state['raw']['players'][0]['state']['away'])

    def test_tournament_payload_from_tap_cache(self):
        live = self.tournament_live()
        state = adjarabet_state.build_state(live, 'T')
        state['_adjGameState'] = live['game']['gameState']
        state['_adjLobby'] = {key: live.get(key) for key in ('tinfo', 'tstatus', 'payouts')}
        state['_adjLobby']['payouts'] = {
            'distributionTable': [{'mpa': 1250000, 'mpp': 0.25, 'pf': 1, 'pt': 1},
                                  {'mpa': 725000, 'mpp': 0.145, 'pf': 2, 'pt': 2},
                                  {'mpa': 47500, 'mpp': 0.0095, 'pf': 10, 'pt': 14}],
            'futurePrizeDistributionTable': [{'pfm': 4, 'pto': 7, 'npp': 2}],
        }
        payload = adjarabet_state.tournament_payload(state)
        self.assertEqual(payload['tournamentId'], 1331485)
        self.assertEqual(payload['amountUnit'], 'PLAY')
        self.assertEqual(payload['name'], '50,000 Welcome Back Tournament')
        self.assertEqual(payload['prizePool'], {'amount': 5000000, 'currency': 'PLAY'})
        self.assertEqual(payload['totalEntries'], 960)
        self.assertEqual(payload['buyIn'], {'amount': 2200, 'entryFee': 300,
                                            'startingStackChips': 50000})
        self.assertTrue(payload['rebuy']['available'])
        self.assertEqual(payload['rebuy']['chipsPerUnit'], 50000)
        self.assertEqual(payload['rebuy']['stackThresholdChips'], 120000)
        self.assertEqual(payload['payouts'][0],
                         {'placeFrom': 1, 'placeTo': 1, 'amount': 1250000, 'sharePct': 0.25})
        self.assertEqual(payload['payouts'][2]['placeTo'], 14)
        self.assertEqual(payload['futurePayouts'], [{'placeFrom': 4, 'placeTo': 7,
                                                     'amountPerPlayer': 2}])
        self.assertEqual(payload['level'], {'smallBlind': 15, 'bigBlind': 30,
                                            'source': 'gameState'})
        self.assertEqual(payload['myStackChips'], 2851)  # seat ci=1 (Slimy)
        self.assertEqual([s['name'] for s in payload['tableSeats']],
                         ['Bziki1982', 'Slimy', 'gogalooo', 'Giga9999'])
        # Non-tournament GameState: refused.
        with self.assertRaises(ValueError):
            adjarabet_state.tournament_payload(adjarabet_state.build_state(self.live(), 'T'))

    def test_anonymized_tournament_keeps_numeric_payout_ladder(self):
        payload = {
            'tournamentId': 1331485, 'amountUnit': 'PLAY', 'sources': {'table': True},
            'name': '50,000 Welcome Back Tournament', 'status': {'code': 10},
            'dates': {'start': '2026-12-24 17:00:00'},
            'payouts': [{'placeFrom': None, 'placeTo': None, 'amount': 1250000, 'sharePct': 0.25},
                        {'placeFrom': 2, 'placeTo': 2, 'amount': 425000, 'sharePct': 0.085}],
            'tableSeats': [{'name': 'Zdshha', 'stackChips': 193968, 'betChips': 0, 'away': False}],
        }
        clean = poker_api.anonymize_tournament(payload)
        self.assertNotIn('name', clean)
        self.assertNotIn('dates', clean)
        self.assertEqual(clean['payouts'][0], {'amount': 1250000, 'sharePct': 0.25})
        self.assertEqual(clean['payouts'][1], {'placeFrom': 2, 'placeTo': 2,
                                               'amount': 425000, 'sharePct': 0.085})
        self.assertEqual(clean['tableSeats'][0]['name'], 'Zdshha')
        # Leader-shaped entries still pass through unchanged.
        leader = poker_api.anonymize_tournament({'payouts': [{'place': 1, 'amount': 100}]})
        self.assertEqual(leader['payouts'], [{'place': 1, 'amount': 100}])

    def test_missing_game_state_is_an_error(self):
        with self.assertRaises(ValueError):
            adjarabet_state.build_state({'game': None}, 'T')


class AdjarabetLobbyListTests(unittest.TestCase):
    SAMPLE = [
        {'i': 1331601, 'n': '12,000 chips GTD Turbo', 'tt': 1, 's': 1,
         'sd': '2026-12-25 19:00:00', 'rd': '2026-12-25 18:00:00', 'lrtl': 3600,
         'b': 550, 'e': 50, 'mn': 2, 'mx': 10000, 'np': 87, 'na': 84,
         'g': 1, 'm': 1, 'p': 1, 'gp': 12000000, 'ts': 9},
        'garbage', {'n': 'no id item'},
    ]

    def test_lobby_entries_decode_wire_fields(self):
        entries = adjarabet_state.lobby_entries(self.SAMPLE)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry['tournamentId'], 1331601)
        self.assertEqual(entry['name'], '12,000 chips GTD Turbo')
        self.assertEqual(entry['buyIn'], {'amount': 550, 'entryFee': 50})
        self.assertEqual(entry['totalEntries'], 87)
        self.assertEqual(entry['playersActive'], 84)
        self.assertEqual(entry['guaranteedPrize'], 12000000)
        self.assertEqual(entry['startDate'], '2026-12-25 19:00:00')

    def test_lobby_entries_stop_at_players_left(self):
        entries = adjarabet_state.lobby_entries(self.SAMPLE)
        self.assertNotIn('payouts', entries[0])
        self.assertNotIn('rebuy', entries[0])
        self.assertNotIn('tableSeats', entries[0])
        self.assertEqual(
            sorted(entries[0].keys()),
            sorted(['tournamentId', 'name', 'state', 'tournamentType', 'gameType',
                    'startDate', 'registrationDate', 'lateRegistrationTimeLimit',
                    'buyIn', 'minPlayers', 'maxPlayers', 'totalEntries',
                    'playersActive', 'guaranteedPrize', 'tableSize']))

    def test_empty_and_malformed_lists(self):
        self.assertEqual(adjarabet_state.lobby_entries([]), [])
        self.assertEqual(adjarabet_state.lobby_entries(None), [])

    def test_anonymize_lobby_strips_real_mtt_names(self):
        response = {
            'amountUnit': 'PLAY', 'tournamentCount': 1,
            'tournaments': adjarabet_state.lobby_entries(self.SAMPLE),
        }
        clean = poker_api.anonymize_lobby(response)
        self.assertNotIn('name', clean['tournaments'][0])
        self.assertEqual(clean['tournamentCount'], 1)
        self.assertEqual(clean['tournaments'][0]['tournamentId'], 1331601)
        self.assertEqual(clean['tournaments'][0]['totalEntries'], 87)
        # Non-anonymized keeps the (currency-scrubbed) name.
        self.assertIn('name', response['tournaments'][0])


class AdjarabetRecorderTests(unittest.TestCase):
    def _state(self, gi, board, stacks, bets, las, pot=0):
        players = []
        for pos in range(2):
            players.append({
                'exists': True, 'pos': pos,
                'state': {'name': f'P{pos}', 'balance': stacks[pos], 'bet': bets.get(pos, 0),
                          '_la': las.get(pos)},
                'cards': {'cards': []},
            })
        return {
            'timestamp': '2026-12-23T07:14:00+00:00',
            'hand': gi,
            '_adjGameState': {'m': {'r': 1}},
            'raw': {
                'info': {'name': 'Turin', 'min': 0.5, 'max': 1.0, 'tournament': False},
                'table': {'mainPot': pot,
                          'cards': {'cards': [{'card': c, 'open': True} for c in board]}},
                'players': players,
                'dealer': 0,
            },
        }

    def test_recorder_tracks_exact_actions_and_rake(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        original = poker_api.HISTORY_DIR
        poker_api.HISTORY_DIR = tmp
        try:
            rec = poker_api.AdjarabetHistory('T')
            board3 = ['card-2-1', 'card-7-2', 'card-9-4']
            # warm up on a previous hand so the test hand is not marked partial
            rec.process(self._state(99, [], {0: 9.5, 1: 9.0}, {}, {}))
            # hand start: blinds posted (0.5/1 BB), stacks 9.5/9.0 behind them
            rec.process(self._state(100, [], {0: 9.5, 1: 9.0}, {0: 0.5, 1: 1.0}, {0: 6, 1: 7}))
            rec.process(self._state(100, board3, {0: 9.5, 1: 9.0}, {0: 0.5, 1: 1.0}, {0: 6, 1: 7}))
            # seat 1 raises to 2.5 BB (street bet 1.0 -> 2.5)
            rec.process(self._state(100, board3, {0: 9.5, 1: 9.0}, {0: 0.5, 1: 2.5}, {0: 6, 1: 9}))
            # next hand: seat0 lost 0.5, seat1 won the 3.0 pot (final 10.5)
            rec.process(self._state(101, board3, {0: 9.5, 1: 10.5}, {}, {}, pot=3.0))
            events = list(rec.events)
            kinds = [(e['type'], e.get('action')) for e in events]
            self.assertIn(('hand_start', None), kinds)
            self.assertIn(('blinds', None), kinds)
            self.assertIn(('street', None), kinds)
            self.assertIn(('action', 'raise'), kinds)
            self.assertIn(('hand_end', None), kinds)
            raise_event = [e for e in events if e.get('action') == 'raise'][0]
            self.assertEqual(raise_event['pos'], 1)
            self.assertEqual(raise_event['amount'], 2.5)
            end = [e for e in events if e['type'] == 'hand_end' and e.get('hand') == 100][0]
            self.assertEqual(end['pot'], 3.0)
            self.assertEqual(end['rake'], 0.0)
            award_by_pos = {a['pos']: a['amount'] for a in end['awards']}
            self.assertEqual(award_by_pos, {0: 0.0, 1: 3.0})
        finally:
            poker_api.HISTORY_DIR = original
            shutil.rmtree(tmp, ignore_errors=True)


class AnonymizeStateTests(unittest.TestCase):
    def full_state(self):
        return {
            'timestamp': '2026-12-23T10:00:00+00:00',
            'targetId': 'TARGET-UUID',
            'hand': 123,
            'actionRequired': True,
            'availableActions': [{'action': 'call', 'amount': 0.6},
                                 {'action': 'raise', 'min': 1.8, 'max': 18.0}],
            'upcomingActions': None,
            'raw': {
                'info': {'name': 'Tbilisi Monday Special', 'tournament': True, 'min': 0.5, 'max': 1.0,
                         'gType': {'name': 'Holdem', 'text': 'NL', 'style': 'x'},
                         'players': 47, 'tables': 5, 'level': 3},
                'me': {'index': 2, 'idx': 2, 'buttons': {'fold': True, 'call': 0.6, 'raise': [1.8, 18.0]}},
                'players': [
                    {'exists': True, 'pos': 0,
                     'state': {'name': 'Opponent_Real_Name', 'balance': 20.0, 'bet': 0.5,
                               'cardsCount': 2, 'active': True},
                     'cards': {'cards': []}},
                    {'exists': False, 'pos': 5, 'state': {'name': 'ghost'}},
                    {'exists': True, 'pos': 2,
                     'state': {'name': 'me_account_name', 'balance': 18.0, 'bet': 0.0,
                               'cardsCount': 2, 'active': True},
                     'cards': {'cards': [{'card': 'card-a-3', 'open': True},
                                         {'card': 'card-k-1', 'open': True}]}},
                ],
                'table': {'mainPot': 1.5,
                          'cards': {'cards': [{'card': 'card-2-1', 'open': True},
                                              {'card': 'card-7-2', 'open': True},
                                              {'card': 'card-9-4', 'open': True}]}},
                'dealer': 1,
                'timeBank': 15.0,
                'buttons': {'sitOutNH': False},
            },
            'amountUnit': 'BB',
        }

    def anonymized(self):
        return anonymize_state(poker_api.public_state(self.full_state()))

    def test_strips_site_fields_but_keeps_player_names(self):
        result = self.anonymized()
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn('raw', result)
        self.assertNotIn('timestamp', result)
        # Player display names are kept; the table name too (latin label).
        self.assertIn('Opponent_Real_Name', dumped)
        self.assertIn('me_account_name', dumped)
        self.assertEqual(result['table'], 'Tbilisi Monday Special')
        for leak in ('ghost',):
            self.assertNotIn(leak, dumped)
        # The source state must not have been mutated by the projection.
        source = self.full_state()
        anonymize_state(poker_api.public_state(source))
        self.assertEqual(source['raw']['players'][0]['state']['name'], 'Opponent_Real_Name')
        self.assertIn('timestamp', source)

    def test_keeps_decision_critical_fields(self):
        result = self.anonymized()
        self.assertEqual(result['amountUnit'], 'BB')
        self.assertTrue(result['anonymized'])
        self.assertEqual(result['hand'], 123)
        self.assertTrue(result['tournament'])
        self.assertEqual(result['variant'], 'Holdem')
        self.assertEqual(result['limit'], 'NL')
        self.assertEqual(result['blinds'], {'sb': 0.5, 'bb': 1})
        self.assertEqual(result['pot'], 1.5)
        self.assertEqual(result['board'], ['card-2-1', 'card-7-2', 'card-9-4'])
        self.assertEqual(result['dealer'], 1)
        self.assertEqual(result['playersLeft'], 47)
        self.assertEqual(result['tablesLeft'], 5)
        self.assertEqual(result['me']['holeCards'], ['card-a-3', 'card-k-1'])
        self.assertEqual(result['me']['name'], 'me_account_name')
        self.assertEqual(result['me']['stack'], 18.0)
        self.assertEqual(result['me']['bet'], 0.0)
        self.assertEqual(result['me']['timeBank'], 15.0)
        self.assertEqual(len(result['seats']), 2)  # unoccupied seat is dropped
        self.assertEqual(result['seats'][0], {'pos': 0, 'name': 'Opponent_Real_Name',
                                              'stack': 20.0, 'bet': 0.5, 'inHand': True})
        self.assertEqual(result['availableActions'],
                         [{'action': 'call', 'amount': 0.6},
                          {'action': 'raise', 'min': 1.8, 'max': 18.0}])
        self.assertTrue(result['actionRequired'])

    def test_rebuy_offer_and_sit_out_pass_through_without_names(self):
        state = self.full_state()
        state['raw']['buyInInfo'] = {'type': 1, 'count': 1, 'chips': 3000, 'amount': 2.0, 'level': 3}
        result = anonymize_state(poker_api.public_state(state))
        self.assertEqual(result['rebuyOffer'], {'type': 1, 'unitsRemaining': 1,
                                                'cost': 2.0, 'chipsPerUnit': 3000})
        self.assertFalse(result['sitOutNextHand'])

    def test_lobby_origin_marker_derives_from_open_room_pages(self):
        original = poker_api.table_targets
        poker_api.table_targets = lambda: [{'url': 'https://poker.example.com/room.jsp?id=7'}]
        try:
            self.assertEqual(poker_api.lobby_origin_marker(), 'https://poker.example.com')
        finally:
            poker_api.table_targets = original
        # No room pages open: the caller falls back to the subframe heuristic.
        poker_api.table_targets = lambda: []
        try:
            self.assertIsNone(poker_api.lobby_origin_marker())
        finally:
            poker_api.table_targets = original

    def test_site_name_is_absent_from_source_modules(self):
        import re
        with open(os.path.join(os.path.dirname(poker_api.__file__), 'poker_api.py'),
                  encoding='utf-8') as handle:
            source = handle.read()
        urls = re.findall(r'https?://[^\s\'"]+', source)
        external = [u for u in urls if '{' not in u
                    and '127.0.0.1' not in u and 'localhost' not in u]
        self.assertEqual(external, [])
        self.assertIsNone(re.search(r'(?i)leader\s*bet', source))

    def test_action_still_available_detects_sent_action(self):
        state = {'availableActions': [{'action': 'call', 'amount': 0.6},
                                      {'action': 'raise', 'min': 1.8, 'max': 18.0}]}
        self.assertTrue(poker_api.action_still_available(state, 'raise'))
        self.assertFalse(poker_api.action_still_available(state, 'fold'))
        self.assertFalse(poker_api.action_still_available({'availableActions': []}, 'check'))

    def test_decision_log_appends_monotonic_ids(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        original_dir = poker_api.HISTORY_DIR
        poker_api.HISTORY_DIR = tmp
        try:
            first = poker_api.log_decision('T1', 5, {'action': 'fold'}, True, True)
            second = poker_api.log_decision('T1', 5, {'action': 'fold'}, True, True)
            self.assertEqual(second, first + 1)
            with open(os.path.join(tmp, 'decisions.jsonl'), encoding='utf-8') as handle:
                lines = [json.loads(line) for line in handle if line.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0]['decisionId'], first)
            self.assertEqual(lines[1]['decisionId'], second)
            self.assertEqual(lines[0]['command'], {'action': 'fold'})
            self.assertTrue(lines[0]['confirmed'])
            self.assertEqual(lines[0]['tableId'], 'T1')
        finally:
            poker_api.HISTORY_DIR = original_dir
            shutil.rmtree(tmp, ignore_errors=True)

    def test_humanized_delay_pacing_rules(self):
        random.seed(7)
        # Fold on a small pot: no delay.
        self.assertEqual(poker_api.humanized_delay('fold', 10.0), 0.0)
        # Non-fold on a small pot: uniform 0-2s.
        small = poker_api.humanized_delay('call', 10.0)
        self.assertGreaterEqual(small, 0.0)
        self.assertLessEqual(small, poker_api.HUMANIZED_DELAY_MAX_SECONDS)
        # Pot at the threshold is not "above" it.
        self.assertEqual(poker_api.humanized_delay('fold', 30.0), 0.0)
        # Big pot adds roughly 5s (4-6s) to every action, fold included.
        lo, hi = poker_api.POT_HUMANIZED_DELAY_SECONDS
        fold_big = poker_api.humanized_delay('fold', 31.0)
        self.assertGreaterEqual(fold_big, lo)
        self.assertLessEqual(fold_big, hi)
        call_big = poker_api.humanized_delay('raise', 45.0)
        self.assertGreaterEqual(call_big, lo)
        self.assertLessEqual(call_big, hi + poker_api.HUMANIZED_DELAY_MAX_SECONDS)
        # Missing pot is treated as no bonus; non-fold still gets base pacing.
        unknown = poker_api.humanized_delay('check', None)
        self.assertGreaterEqual(unknown, 0.0)
        self.assertLessEqual(unknown, poker_api.HUMANIZED_DELAY_MAX_SECONDS)

    def test_non_numeric_timebank_artifact_is_dropped(self):
        state = self.full_state()
        state['raw']['timeBank'] = {'serializationError': 'SyntaxError: "undefined" is not valid JSON'}
        result = anonymize_state(poker_api.public_state(state))
        self.assertIsNone(result['me']['timeBank'])

    def test_cash_table_has_no_tournament_fields(self):
        state = self.full_state()
        state['raw']['info']['tournament'] = False
        state['raw']['info'].pop('players')
        state['raw']['info'].pop('tables')
        result = anonymize_state(poker_api.public_state(state))
        self.assertFalse(result['tournament'])
        self.assertNotIn('playersLeft', result)
        self.assertNotIn('tablesLeft', result)

    def test_outgoing_state_passthrough_when_not_anonymized(self):
        state = self.full_state()
        self.assertEqual(outgoing_state(state, False), poker_api.public_state(state))
        self.assertNotIn('raw', outgoing_state(state, True))

    def test_anonymize_tournament_strips_names_texts_and_dates(self):
        response = {
            'tournamentId': 7, 'amountUnit': 'PLAY',
            'name': 'Monday Special', 'dates': {'start': 'x', 'regEnd': 'y'},
            'serverTime': '2026-12-23T10:00:00Z', 'mySeatRoom': 3,
            'status': {'code': 2, 'text': 'running'},
            'buyIn': {'amount': 2.0, 'text': '2 GEL'},
            'playersLeft': 47, 'totalEntries': 200,
            'prizePool': {'amount': 360.0, 'currency': 'PLAY'},
            'payouts': [{'place': 1, 'amount': 80.0, 'text': '80 GEL'}],
            'tableSeats': [{'name': 'seat_name_a', 'stackChips': 3000, 'betChips': 100},
                           {'name': 'seat_name_b', 'stackChips': 1500, 'betChips': 0}],
            'lateRegistration': {'allowed': True, 'endsIn': '12 min', 'endsAt': 'z'},
            'sources': {'table': True, 'lobby': True},
        }
        result = anonymize_tournament(response)
        dumped = json.dumps(result, ensure_ascii=False)
        for leak in ('Monday Special', 'GEL', '2026-12-23', 'mySeatRoom',
                     'running', '12 min'):
            self.assertNotIn(leak, dumped)
        self.assertEqual(result['status'], {'code': 2})
        self.assertEqual(result['buyIn'], {'amount': 2.0})
        self.assertEqual(result['payouts'], [{'place': 1, 'amount': 80.0}])
        # Player display names are kept in tableSeats.
        self.assertEqual(result['tableSeats'],
                         [{'name': 'seat_name_a', 'stackChips': 3000, 'betChips': 100},
                          {'name': 'seat_name_b', 'stackChips': 1500, 'betChips': 0}])
        self.assertEqual(result['lateRegistration'], {'allowed': True})
        self.assertTrue(result['anonymized'])
        self.assertEqual(result['prizePool'], {'amount': 360.0, 'currency': 'PLAY'})

    def test_table_names_never_carry_a_currency(self):
        self.assertEqual(play_chip_name('8 000 Gel GTD Twin Turbo Winter Series'),
                         '8 000 chips GTD Twin Turbo Winter Series')
        self.assertEqual(play_chip_name('2 000 GEL Freeroll 10 Fixed'),
                         '2 000 chips Freeroll 10 Fixed')
        self.assertEqual(play_chip_name("Turin' #2"), "Turin' #2")
        self.assertEqual(play_chip_name('5 000 ₾ Deep Stack'), '5 000 chips Deep Stack')
        # Substrings inside a word are not currency tokens.
        self.assertEqual(play_chip_name('Gelich Open'), 'Gelich Open')
        self.assertIsNone(play_chip_name(None))
        state = self.full_state()
        state['raw']['info']['name'] = '8 000 Gel GTD Twin Turbo Winter Series'
        projected = anonymize_state(state)
        self.assertEqual(projected['table'], '8 000 chips GTD Twin Turbo Winter Series')
        self.assertNotIn('Gel', json.dumps(projected, ensure_ascii=False))

    def test_scrub_currency_covers_whole_payload(self):
        payload = {'raw': {'info': {'name': '2 000 GEL Freeroll'},
                           'tt': {'winners': [{'prizeText': '200.00 ₾'}]},
                           'me': {'buttons': {'fold': [{'text': 'რეიზი 0.12 ₾'}]}}},
                   'payouts': [{'place': 1, 'amount': 80.0, 'text': '80 GEL'}],
                   'seats': [{'name': 'Gelich', 'stack': 12}],
                   'n': 3, 'ok': True}
        cleaned = scrub_currency(payload)
        dumped = json.dumps(cleaned, ensure_ascii=False)
        self.assertNotIn('₾', dumped)
        self.assertEqual(cleaned['payouts'][0]['text'], '80 chips')
        self.assertEqual(cleaned['raw']['tt']['winners'][0]['prizeText'], '200.00 chips')
        self.assertEqual(cleaned['raw']['me']['buttons']['fold'][0]['text'],
                         'რეიზი 0.12 chips')
        self.assertEqual(cleaned['seats'][0]['name'], 'Gelich')  # names untouched
        self.assertEqual(cleaned['n'], 3)  # non-strings pass through


class ActionReceiptTests(unittest.TestCase):
    """stateVersion, expectedStateVersion staleness and requestId idempotency."""

    def base_state(self):
        return {
            'hand': 123,
            'stateVersion': 'v-abc',
            'actionRequired': True,
            'availableActions': [{'action': 'call', 'amount': 0.6}, {'action': 'fold'}],
            'upcomingActions': None,
            'raw': {
                'me': {'idx': 0, 'index': 2, 'buttons': {
                    'fold': True, 'check': False, 'call': 0.6,
                    'bet': None, 'raise': [0.6, 1.9], 'allIn': 3.5,
                    'advance': {'bet': ['call'], 'raise': []}}},
                'players': [{'pos': 2, 'exists': True, 'state': {'balance': 40.0, 'bet': 0.5},
                             'cards': {'cards': [{'card': 'card-a-1', 'open': True}]}}],
                'table': {'cards': {'cards': []}, 'mainPot': 1.5},
                'dealer': 0,
            },
        }

    def test_state_version_is_stable_and_tracks_decision_content(self):
        state = self.base_state()
        version = poker_api.state_version(state)
        same = json.loads(json.dumps(state))
        same['timestamp'] = 'later'
        self.assertEqual(poker_api.state_version(same), version)
        changed = json.loads(json.dumps(state))
        changed['raw']['table']['mainPot'] = 2.5
        self.assertNotEqual(poker_api.state_version(changed), version)
        raised = json.loads(json.dumps(state))
        raised['availableActions'] = [{'action': 'call', 'amount': 0.6}]
        self.assertNotEqual(poker_api.state_version(raised), version)

    def test_validate_action_rejects_stale_state_version(self):
        state = self.base_state()
        with self.assertRaisesRegex(ValueError, 'Stale state'):
            validate_action(state, 'call', None, 123, expected_state_version='v-old')
        command = validate_action(state, 'call', None, 123, expected_state_version='v-abc')
        self.assertEqual(command, {'action': 'call'})

    def test_sit_out_and_rebuy_reject_stale_state_version(self):
        sit_state = self.base_state()
        sit_state['raw']['buttons'] = {'sitOutNH': False}
        with self.assertRaisesRegex(ValueError, 'Stale state'):
            validate_sit_out(sit_state, True, 123, expected_state_version='v-old')
        rebuy_state = self.base_state()
        rebuy_state['raw']['info'] = {'tournament': False}
        rebuy_state['raw']['buyInInfo'] = {'type': 0}
        rebuy_state['raw']['me']['buttons']['buyInMin'] = 1.0
        rebuy_state['raw']['me']['buttons']['buyIn'] = 50.0
        with self.assertRaisesRegex(ValueError, 'Stale state'):
            validate_rebuy(rebuy_state, 10.0, 123, expected_state_version='v-old')

    def test_anonymized_state_exposes_state_version(self):
        state = self.base_state()
        projection = anonymize_state(poker_api.public_state(state))
        self.assertEqual(projection['stateVersion'], 'v-abc')

    def test_idempotency_cache_replays_then_expires(self):
        import time
        key = ('T1', 'req-1')
        poker_api._IDEMPOTENCY_CACHE.pop(key, None)
        poker_api._idempotency_store(key, {'sent': True, 'decisionId': 9})
        self.assertEqual(poker_api._idempotency_lookup(key), {'sent': True, 'decisionId': 9})
        poker_api._IDEMPOTENCY_CACHE[key] = (time.monotonic() - 999, {'sent': True})
        self.assertIsNone(poker_api._idempotency_lookup(key))


if __name__ == '__main__':
    unittest.main()
