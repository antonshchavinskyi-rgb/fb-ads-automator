"""Network-free regression tests for Manager's windows and the Hygiene list prefilter."""
import base64
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import fb_config as config
import fb_hygiene as hygiene
import fb_manager as manager
import fb_meta as meta
from fb_api_guard import MetaRateLimitError
from test_fb_rules import group, row


DAY = date(2026, 12, 20)
TODAY = DAY.isoformat()
YESTERDAY = (DAY - timedelta(days=1)).isoformat()
ACCOUNT = next(iter(config.ACCOUNTS))
URL = 'https://graph.facebook.com/v25.0/act_test/'
OLD = '2020-01-01T00:00:00+0000'


def metric(aid, spend, leads=0, since=TODAY):
    return dict(row(aid, spend, leads, 2), date_start=since, date_stop=TODAY)


def page(rows, next_edge=None):
    data = {'data': rows}
    if next_edge:
        data['paging'] = {'next': URL + next_edge + '?after=second'}
    return data


class Offline(unittest.TestCase):
    def setUp(self):
        self.client = meta.MetaClient('offline')
        self.client.account = ACCOUNT
        self.swap(patch.dict(os.environ, {'FB_COMBINE_INSIGHTS': '1', 'FB_HYGIENE_FILTER': '1'}))
        self.swap(patch.object(meta.urllib.request, 'urlopen',
                               side_effect=AssertionError('network forbidden')))

    def swap(self, mock):
        result = mock.start()
        self.addCleanup(mock.stop)
        return result


class WindowTests(Offline):
    def setUp(self):
        super().setUp()
        self.swap(patch.object(manager, 'client', self.client))
        self.daily = metric('a', 3)
        self.total = metric('a', 9, 1, YESTERDAY)

    def test_two_accounts_four_reads_exact_ranges_one_click(self):
        def request(url, context, edge):
            query = parse_qs(urlsplit(url).query)
            if edge == 'adsets':
                self.assertEqual(json.loads(query['filtering'][0])[0]['value'], ['a'])
                return page([group('a')])
            self.assertNotIn('time_range', query)
            self.assertNotIn('date_preset', query)
            self.assertNotIn('time_increment', query)
            self.assertEqual(json.loads(query['time_ranges'][0]), [
                {'since': TODAY, 'until': TODAY}, {'since': YESTERDAY, 'until': TODAY}])
            self.assertEqual(json.loads(query['action_attribution_windows'][0]), ['1d_click'])
            self.assertIn('date_start,date_stop', query['fields'][0])
            return page([self.total, self.daily])
        with patch.object(self.client, '_request', side_effect=request) as http, \
                patch.object(manager, 'datetime') as clock, \
                patch.object(manager, 'change_entity_status') as write:
            clock.now.return_value = datetime(2026, 12, 20, 11, tzinfo=config.POLAND_TZ)
            for acc, currency in config.ACCOUNTS.items():
                manager.process_offers_logic(acc, currency, [])
            write.assert_not_called()
            self.assertEqual(http.call_count, 4)

    def test_same_group_on_distinct_pages_and_yesterday_only(self):
        pages = [page([self.total, metric('b', 10, since=YESTERDAY)], 'insights'),
                 page([self.daily])]
        with patch.object(self.client, '_request', side_effect=pages) as get:
            today, both = manager.manager_stats(URL+'insights', ACCOUNT, DAY)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(today['a']['s'], 3)
        self.assertNotIn('b', today)
        self.assertEqual(both['a']['l'], 1)
        self.assertEqual(both['b']['s'], 10)

    def test_only_one_range_confirm_just_the_absent_one(self):
        for first, other, param in ((self.total, self.daily, 'date_preset'),
                                     (self.daily, self.total, 'time_range')):
            with patch.object(self.client, '_request', side_effect=[page([first]), page([other])]) as get:
                today, both = manager.manager_stats(URL+'insights', ACCOUNT, DAY)
            self.assertEqual(get.call_count, 2)
            self.assertIn(param, parse_qs(urlsplit(get.call_args.args[0]).query))
            self.assertEqual((today['a']['s'], both['a']['s']), (3, 9))

    def test_invalid_or_unsupported_response_falls_back_to_originals(self):
        for invalid in (page([self.daily, self.daily]),
                        page([row('a', 27)]),
                        page([metric('a', 100, since='2026-12-17')]),
                        page([metric('a', 9), metric('a', 4, since=YESTERDAY)]),
                        meta.MetaAPIError('params', 400, 100)):
            with self.subTest(invalid=str(invalid)), patch.object(
                    self.client, '_request', side_effect=[invalid, page([self.daily]), page([self.total])]) as get:
                today, both = manager.manager_stats(URL+'insights', ACCOUNT, DAY)
                self.assertEqual(get.call_count, 3)
                self.assertEqual((today['a']['s'], both['a']['s']), (3, 9))

    def test_failed_page_or_limit_never_falls_back_or_writes(self):
        for error in (MetaRateLimitError('insights', 17, 2446079), RuntimeError('timeout'),
                      meta.MetaAPIError('denied', 403, 200), {'paging': {}}):
            with patch.object(self.client, '_request', side_effect=[
                    page([self.daily], 'insights'), error]) as get, \
                    patch.object(manager, 'change_entity_status') as write:
                with self.assertRaises(RuntimeError):
                    manager.process_offers_logic(ACCOUNT, 'USD', [])
                self.assertEqual(get.call_count, 2)
                write.assert_not_called()

    def test_roll_back_and_unverified_account(self):
        for account, flag in ((ACCOUNT, '0'), ('unknown', '1')):
            with patch.dict(os.environ, {'FB_COMBINE_INSIGHTS': flag}), \
                    patch.object(manager, 'fetch_data', return_value=[]) as get:
                manager.manager_stats(URL+'insights', account, DAY)
            self.assertEqual(get.call_count, 2)
            self.assertEqual(get.call_args_list[0].args[1]['date_preset'], 'today')
            self.assertIn('time_range', get.call_args_list[1].args[1])

    def test_no_activity_one_get_only(self):
        with patch.object(self.client, '_request', return_value=page([])) as get:
            manager.process_offers_logic(ACCOUNT, 'USD', [])
            self.assertEqual(get.call_count, 1)

    def test_same_decisions_on_both_paths_around_ten_and_dst_dates(self):
        for day in (date(2026, 3, 29), date(2026, 10, 25), date(2027, 1, 1)):
            for hour in (9, 10):
                now = datetime(day.year, day.month, day.day, hour, tzinfo=config.POLAND_TZ)
                daily = [row('late', 1, 1), row('bad', 6), row('unknown', 1)]
                both = [row('late', 3, 1), row('bad', 7), row('unknown', 2), row('yday', 6)]
                groups = [group('late', 'PAUSED'), group('bad'), group('unknown', category='?'),
                          group('yday')]
                merged = [dict(r, date_start=(day-timedelta(days=i)).isoformat(),
                               date_stop=day.isoformat())
                          for i, rows in enumerate((daily, both)) for r in rows]
                results = []
                for flag, replies in [('1', [merged[::-1], groups]), ('0', [daily, both, groups])]:
                    events = []
                    with patch.dict(os.environ, {'FB_COMBINE_INSIGHTS': flag}), \
                            patch.object(manager, 'fetch_data', side_effect=replies) as get, \
                            patch.object(manager, 'datetime') as clock, \
                            patch.object(manager, 'change_entity_status', return_value=True) as write:
                        clock.now.return_value = now
                        manager.process_offers_logic(ACCOUNT, 'USD', events)
                        self.assertEqual(get.call_count, len(replies))
                        results.append((write.call_args_list, events))
                self.assertEqual(results[0], results[1])
                self.assertEqual(len(results[0][0]), 2 + int(hour == 10))
                self.assertEqual(sum('UNKNOWN' in event for event in results[0][1]), 1)

    def test_midnight_cancels_writes(self):
        when = datetime(2026, 12, 20, 23, 59, 59, tzinfo=config.POLAND_TZ)
        with patch.object(manager, 'datetime') as clock, \
                patch.object(self.client, '_request', side_effect=[
                    page([metric('a', 50), metric('a', 60, since=YESTERDAY)]), page([group('a')])]), \
                patch.object(manager, 'change_entity_status') as write:
            clock.now.side_effect = [when, when+timedelta(seconds=1)]
            with self.assertRaises(RuntimeError):
                manager.process_offers_logic(ACCOUNT, 'USD', [])
            write.assert_not_called()


class InventoryTests(Offline):
    def setUp(self):
        super().setUp()
        self.swap(patch.object(hygiene, 'client', self.client))
        self.swap(patch.object(hygiene, '_listing_checks', {}))
        self.swap(patch.object(hygiene, '_hygiene_rejections_dirty', False))
        self.swap(patch.object(hygiene, '_hygiene_rejections', {}))
        self.swap(patch.object(hygiene, '_hygiene_started_monotonic', hygiene.time.monotonic()))
        self.active = dict(group('a'), created_time=OLD)
        self.inherited = dict(group('b'), created_time=OLD, effective_status='CAMPAIGN_PAUSED')
        self.paused = group('c', 'PAUSED')
        self.key = f'{config.API_VER}:{ACCOUNT}:adsets:1'
        self.full = [page([self.active, self.paused], 'adsets'), page([self.inherited])]

    def listing(self):
        return hygiene.inventory(ACCOUNT, 'adsets', 'id,status,effective_status', [])

    def test_first_full_then_validated_smaller_list(self):
        compact = page([self.inherited, self.active])
        with patch.object(self.client, '_request', side_effect=self.full+[compact, compact]) as get:
            rows, filtered = self.listing()
            self.assertFalse(filtered)
            self.assertEqual(len(rows), 3)
            self.assertTrue(hygiene._check_result(self.key))
            rows, filtered = self.listing()
            self.assertTrue(filtered)
            self.assertEqual(len(rows), 2)
            self.assertEqual(get.call_count, 4)
            states = json.loads(parse_qs(urlsplit(get.call_args.args[0]).query)['effective_status'][0])
            self.assertIn('CAMPAIGN_PAUSED', states)
            self.assertNotIn('PAUSED', states)
            self.assertIsNone(hygiene._check_result(self.key.replace('adsets', 'ads')))

    def test_missing_inherited_group_disables_unsafe_filter(self):
        with patch.object(self.client, '_request', side_effect=self.full+[page([self.active])]+self.full) as get:
            self.assertFalse(self.listing()[1])
            self.assertFalse(hygiene._check_result(self.key))
            self.assertEqual(len(self.listing()[0]), 3)
            self.assertEqual(get.call_count, 5)

    def test_guard_one_page_high_usage_and_short_deadline(self):
        with patch.object(self.client, '_request', return_value=page([self.active])) as get:
            self.assertFalse(self.listing()[1])
            self.assertEqual(get.call_count, 1)
        for high in (True, False):
            self.client.peaks[ACCOUNT]['app.call_count'] = 76 if high else 0
            self.client.deadline = None if high else hygiene.time.monotonic()+60
            with patch.object(self.client, '_request', side_effect=self.full) as get:
                self.assertFalse(self.listing()[1])
                self.assertEqual(get.call_count, 2)
                self.assertIsNone(hygiene._check_result(self.key))

    def test_probe_defers_when_usage_rises_during_pagination(self):
        replies = iter([page([self.active], 'adsets'), page([self.inherited], 'adsets'),
                        page([self.paused]), page([self.active], 'adsets')])
        def request(url, *_):
            if 'effective_status=' in url:
                self.client.peaks[ACCOUNT]['ads_management.total_time'] = 76
            return next(replies)
        def distinct_cursor(url, *args):
            result = request(url, *args)
            if 'after=second' in url and 'paging' in result:
                result['paging']['next'] = URL + 'adsets?after=third'
            return result
        with patch.object(self.client, '_request', side_effect=distinct_cursor) as get:
            rows, filtered = self.listing()
            self.assertEqual(len(rows), 3)
            self.assertFalse(filtered)
            self.assertEqual(get.call_count, 4)
            self.assertIsNone(hygiene._check_result(self.key))

    def test_unrecognized_effective_state_of_active_group_blocks_filter(self):
        extra = dict(self.inherited, effective_status='NEW_STATE')
        with patch.object(self.client, '_request', side_effect=[
                self.full[0], page([extra])]) as get:
            rows, filtered = self.listing()
            self.assertIn(extra, rows)
            self.assertFalse(filtered)
            self.assertFalse(hygiene._check_result(self.key))
            self.assertEqual(get.call_count, 2)

    def test_probe_cannot_continue_if_no_page_savings(self):
        with patch.object(self.client, '_request', side_effect=self.full+[self.full[0]]) as get:
            self.assertFalse(self.listing()[1])
            self.assertEqual(get.call_count, 3)
            self.assertFalse(hygiene._check_result(self.key))

    def test_ambiguous_or_declined_filter_reverts_to_full(self):
        for response in (page([]), page([self.paused]), meta.MetaAPIError('filter', 400, 100)):
            hygiene._record_check(self.key, True)
            with patch.object(self.client, '_request', side_effect=[response]+self.full) as get:
                self.assertEqual(self.listing(), ([self.active, self.paused, self.inherited], False))
                self.assertEqual(get.call_count, 3)
                self.assertFalse(hygiene._check_result(self.key))

    def test_filter_rate_limit_stops_without_retry(self):
        for verified in (False, True):
            if verified:
                hygiene._record_check(self.key, True)
            replies = ([] if verified else self.full)+[MetaRateLimitError('list', 17, 2446079)]
            with patch.object(self.client, '_request', side_effect=replies) as get:
                with self.assertRaises(MetaRateLimitError):
                    self.listing()
                self.assertEqual(get.call_count, len(replies))

    def test_inherited_ad_and_adset_pause_and_notification_context(self):
        hygiene._record_check(self.key, True)
        hygiene._record_check(self.key.replace('adsets', 'ads'), True)
        ad = dict(id='ad', adset_id='c', created_time=OLD, status='ACTIVE',
                  effective_status='ADSET_PAUSED', adset={'name':'paused parent'},
                  campaign={'id':'3','name':'campaign name'})
        events, errors = [], []
        with patch.object(self.client, '_request', side_effect=[
                page([self.inherited]), page([]), page([ad]), page([])]) as get, \
                patch.object(hygiene, 'change_entity_status', return_value=True) as write:
            hygiene.process_hygiene_logic(ACCOUNT, events, errors)
            self.assertFalse(errors)
            self.assertEqual([c.args[:2] for c in write.call_args_list], [('b','PAUSED'),('ad','PAUSED')])
            self.assertIn('paused parent', events[-1])
            self.assertIn('campaign name', events[-1])
            self.assertIn('ADSET_PAUSED', get.call_args_list[2].args[0])

    def test_disabled_or_expired_filter_uses_full_inventory(self):
        hygiene._record_check(self.key, True)
        with patch.dict(os.environ, {'FB_HYGIENE_FILTER': '0'}), \
                patch.object(self.client, '_request', side_effect=self.full) as get:
            self.assertFalse(self.listing()[1])
            self.assertEqual(get.call_count, 2)
        hygiene._listing_checks[self.key]['expires'] = OLD
        self.assertIsNone(hygiene._check_result(self.key))

    def test_check_persists_without_changing_creative_rejections(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(hygiene, 'HYGIENE_REJECTIONS_FILE', 'cache.json'), \
                patch.dict(os.environ, {'META_GITHUB_TOKEN': 'offline','GITHUB_REPOSITORY':'test/test'}), \
                patch.object(hygiene.urllib.request, 'urlopen', side_effect=[
                    io.BytesIO(b'{"sha":"old"}'), io.BytesIO(b'{}')]) as send:
            hygiene._hygiene_rejections['test'] = {'retry_after': '2026-12-21'}
            hygiene._record_check(self.key, True)
            hygiene.save_rejections()
            body = json.loads(send.call_args.args[0].data)
            path = Path(tmp) / 'cache.json'
            path.write_bytes(base64.b64decode(body['content']))
            with patch.object(hygiene, 'HYGIENE_REJECTIONS_FILE', str(path)):
                hygiene.load_rejections()
            self.assertTrue(hygiene._check_result(self.key))
            self.assertEqual(hygiene._hygiene_rejections, {'test': {'retry_after': '2026-12-21'}})


if __name__ == '__main__':
    unittest.main()
