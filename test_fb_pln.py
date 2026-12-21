"""Offline checks of the currency boundary in each rule."""
import json
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

import fb_config as cfg
import fb_history_export as history
import fb_hygiene as hygiene
import fb_manager as manager
import fb_revive_deep as deep
import fb_revive_recent as recent
from test_fb_rules import group, row


class FixedPLNTests(unittest.TestCase):
    def test_pln_is_fixed_for_every_category(self):
        expected = {'зал': '34.20', 'бро': '41.80', 'сер': '49.40',
                    'зол': '53.20', 'пла': '60.80'}
        self.assertEqual(cfg.BE_PLN, {k: Decimal(v) for k, v in expected.items()})
        for fx in (3.80, 4.15, 5):
            with patch.object(cfg, 'USD_PLN_RATE', fx):
                for category, value in expected.items():
                    amount = Decimal(value)
                    self.assertEqual(cfg.to_pln(value, 'PLN'), amount)
                    self.assertEqual(cfg.threshold_pln(cfg.BE_PLN[category], 0.6),
                                     amount * Decimal('0.60'))
                self.assertEqual(cfg.to_pln('9', 'USD'), Decimal(str(fx)) * 9)

    def test_category_values_reproduce_legacy_380_reference(self):
        reference = {'зал': 9, 'бро': 11, 'сер': 13, 'зол': 14, 'пла': 16}
        with patch.object(cfg, 'USD_PLN_RATE', 3.8):
            for category, old_usd in reference.items():
                self.assertEqual(cfg.to_pln(old_usd, 'USD'), cfg.BE_PLN[category])

    def test_invalid_input_cannot_be_treated_as_zero(self):
        with self.assertRaises(ValueError):
            cfg.to_pln(1, 'EUR')
        for bad in (0, -1, 'NaN', 'Infinity'):
            with patch.object(cfg, 'USD_PLN_RATE', bad), self.assertRaises(ValueError):
                cfg.to_pln(1, 'USD')
        with self.assertRaises(ValueError):
            cfg.to_pln('NaN', 'PLN')

    def manager_actions(self, currency, values):
        rows = [row(aid, spend, leads) for aid, spend, leads, _ in values]
        groups = [group(aid, status) for aid, _, _, status in values]
        events = []
        with patch.object(manager, 'datetime') as clock, \
                patch.object(manager, 'fetch_data', side_effect=[rows, rows, groups]), \
                patch.object(manager, 'change_entity_status', return_value=True) as change:
            clock.now.return_value = datetime(2026, 12, 21, 11, tzinfo=cfg.POLAND_TZ)
            manager.process_offers_logic('acc', currency, events)
        self.assertTrue(all('zł' in event for event in events))
        return {call.args for call in change.call_args_list}

    def test_manager_strict_boundaries_and_pln_independence(self):
        examples = [('zero', '20.52', 0, 'ACTIVE'), ('stop', '20.53', 0, 'ACTIVE'),
                    ('high', '44.46', 1, 'ACTIVE'), ('loss', '44.47', 1, 'ACTIVE'),
                    ('even', '68.40', 2, 'ACTIVE'), ('over', '68.41', 2, 'ACTIVE'),
                    ('equal', '34.20', 1, 'PAUSED'), ('resume', '34.19', 1, 'PAUSED')]
        for fx in (3.80, 4.15, 5):
            with patch.object(cfg, 'USD_PLN_RATE', fx):
                self.assertEqual(self.manager_actions('PLN', examples), {
                    ('stop', 'PAUSED'), ('loss', 'PAUSED'), ('over', 'PAUSED'),
                    ('resume', 'ACTIVE')})

    @patch('fb_config.USD_PLN_RATE', 4.15)
    def test_manager_usd_spend_converted_once(self):
        cases = [('below', '4.94', 0, 'ACTIVE'), ('above', '4.95', 0, 'ACTIVE'),
                 ('restore', '8.24', 1, 'PAUSED'), ('stay', '8.25', 1, 'PAUSED')]
        self.assertEqual(self.manager_actions('USD', cases),
                         {('above', 'PAUSED'), ('restore', 'ACTIVE')})

    @patch('fb_config.USD_PLN_RATE', 4.15)
    def test_hygiene_usd_low_delivery(self):
        for spend, pause in [('3.29', True), ('3.30', False)]:
            adset = dict(group('a'), created_time='2020-01-01T00:00:00+0000')
            with patch.dict(hygiene.ACCOUNTS, {'acc': 'USD'}), \
                    patch.object(hygiene, 'fetch_data', side_effect=[
                        [adset], [row('a', impressions=2)], [row('a', spend)], []]), \
                    patch.object(hygiene, 'change_entity_status', return_value=True) as change:
                hygiene.process_hygiene_logic('acc', [], [])
                self.assertEqual(change.called, pause)

    def test_revive_inclusive_limits(self):
        for rule, field, one, two in [(recent.qualifies_recent, 'recent', '29.07', '64.98'),
                                      (deep.qualifies_deep, 'hist', '20.52', '54.72')]:
            for leads, total in [(1, one), (2, two)]:
                for extra in ('0', '0.01'):
                    item = {'be': cfg.BE_PLN['зал'], 'idle_impressions': 0,
                            field + '_spend': Decimal(total) + Decimal(extra),
                            field + '_leads': leads}
                    self.assertEqual(rule(item)[0], extra == '0')
                    item[field + '_spend'] = float(item[field + '_spend'])
                    self.assertEqual(rule(item)[0], extra == '0')

    @patch('fb_config.USD_PLN_RATE', 4.15)
    def test_revive_account_state_uses_same_units(self):
        paused = group('a', 'PAUSED')
        campaign = dict(paused['campaign'], id=paused['campaign_id'])
        metrics = [row('a', '5.01', 1, 10)]
        for module, field, reads in [
                (recent, 'recent', [metrics, [paused], [{'id': 'ad', 'adset_id': 'a', 'status': 'PAUSED'}]]),
                (deep, 'hist', [[campaign], [paused], metrics, [], []])]:
            ranges = module.build_time_ranges(datetime.now(cfg.POLAND_TZ))
            with patch.object(module, 'fetch_data', side_effect=reads):
                candidates, _ = module.get_account_state('acc', 'USD', ranges, [], [])
            candidate = candidates['a']
            self.assertEqual(candidate['account_currency'], 'USD')
            self.assertEqual(candidate['currency'], 'PLN')
            self.assertEqual(candidate['be'], Decimal('34.20'))
            self.assertEqual(candidate[field + '_spend'], Decimal('20.7915'))
            self.assertEqual(candidate[field + '_leads'], 1)

    @patch('fb_config.USD_PLN_RATE', 4.15)
    def test_history_reports_pln_and_original_units(self):
        metrics = dict(row('a', '9', 1, 100), campaign_name='1234 - зал')
        daily = history.enrich_row(metrics, 'USD', {}, {}, {})
        self.assertEqual(daily['spend'], 9)
        self.assertAlmostEqual(daily['be_account_currency'], 34.20 / 4.15)
        totals = history.aggregate_adsets([daily, daily])
        self.assertEqual(totals[0]['spend_pln'], 74.70)
        for item in (daily, totals[0]):
            self.assertEqual(item['be_pln'], 34.20)
            self.assertEqual(item['cpl_pln'], 37.35)
            self.assertAlmostEqual(item['cpl_be'], 37.35 / 34.20)
            json.dumps(item)
