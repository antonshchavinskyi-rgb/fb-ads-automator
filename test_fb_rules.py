"""Offline contract tests. No external APIs, credentials or live writes."""
import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError

import fb_api_guard as guard
import fb_config as config
import fb_hygiene as hygiene
import fb_manager as manager
import fb_meta as meta
import fb_revive_recent as recent


def row(aid, spend=0, leads=0, impressions=0):
    return {'adset_id': aid, 'impressions': impressions, 'spend': spend,
            'actions': [{'action_type': 'lead', 'value': str(leads)}]}


def group(aid, status='ACTIVE', campaign='ACTIVE', category='зал'):
    return {'id': aid, 'name': 'test', 'status': status, 'effective_status': status,
            'campaign_id': 'c' + aid, 'campaign': {'name': '1234 - ' + category,
                                                   'effective_status': campaign}}


def selected(params):
    return json.loads(params['filtering'])[0]['value']


class RuleTests(unittest.TestCase):
    def test_scope(self):
        self.assertEqual(config.ACCOUNTS, {'746852230541150': 'USD', '1732457457319086': 'PLN'})
        self.assertEqual(set(config.HISTORY_ACCOUNTS) - set(config.ACCOUNTS), {'1271459967771680'})

    def manager_run(self, hour, today, both, groups):
        reads = []
        def fetch(endpoint, params, context):
            reads.append((endpoint.split('/')[-1], params))
            if endpoint.endswith('/insights'):
                self.assertEqual(json.loads(params['action_attribution_windows']), ['1d_click'])
                if 'date_preset' in params:
                    self.assertEqual(params['date_preset'], 'today')
                    return today
                self.assertEqual(json.loads(params['time_range']),
                                 {'since': '2026-12-19', 'until': '2026-12-20'})
                return both
            return [g for g in groups if g['id'] in selected(params)]

        events = []
        with patch.object(manager, 'datetime') as clock, patch.object(
                manager, 'fetch_data', side_effect=fetch), patch.object(
                manager, 'change_entity_status', return_value=True) as change:
            clock.now.return_value = datetime(2026, 12, 20, hour, tzinfo=config.POLAND_TZ)
            manager.process_offers_logic('acc', 'USD', events)
        return reads, {call.args for call in change.call_args_list}, events

    def test_manager_union_stop_reopen_unknown_and_two_day_boundary(self):
        today = [row('today', 5.41), row('reopen', 8, 1), row('bad', impressions=1),
                 row('high', 11.71, 1), row('zero'), row('equal', 9, 1)]
        both = [row('yesterday', 6), row('bad', impressions=1), row('ignored', 10)]
        groups = [group('today'), group('reopen', 'PAUSED'), group('bad', category='?'),
                  group('high'), group('yesterday'), group('equal', 'PAUSED'),
                  dict(group('ignored'), effective_status='CAMPAIGN_PAUSED')]
        for hour in (9, 10):
            reads, changes, events = self.manager_run(hour, today, both, groups)
            self.assertEqual([op for op, _ in reads], ['insights', 'insights', 'adsets'])
            self.assertEqual(set(selected(reads[-1][1])), {g['id'] for g in groups})
            expected = {('today', 'PAUSED'), ('high', 'PAUSED'), ('reopen', 'ACTIVE')}
            if hour == 10:
                expected.add(('yesterday', 'PAUSED'))
            self.assertEqual(changes, expected)
            self.assertEqual(sum('UNKNOWN' in e for e in events), 1)

    def test_manager_no_activity_no_adsets_read(self):
        calls, changes, _ = self.manager_run(2, [row('zero')], [], [])
        self.assertEqual(len(calls), 2)
        self.assertFalse(changes)

    def test_manager_category_only_warns_once_and_checks_every_group(self):
        name = 'бро - всі товари - шаблон - конв - нп - бід'
        # Other scripts that group by offer still require a complete name.
        self.assertFalse(config.parse_campaign_name(name)['valid'])
        groups = [group('empty'), group('costly'), group('late', 'PAUSED'), group('yday')]
        for g in groups:
            g['campaign_id'] = 'common'
            g['campaign']['name'] = name
        today = [row('empty', 10), row('costly', 16, 1), row('late', 7, 1)]
        both = today + [row('yday', 10)]
        for hour in (9, 10):
            reads, changes, events = self.manager_run(hour, today, both, groups)
            expected = {('empty', 'PAUSED'), ('costly', 'PAUSED'), ('late', 'ACTIVE')}
            if hour == 10:
                expected.add(('yday', 'PAUSED'))
            self.assertEqual(changes, expected)
            self.assertEqual(len(reads), 3)
            warnings = [e for e in events if '⚠' in e]
            self.assertEqual(len(warnings), 1)
            for part in ('ID офера', 'ктг', 'каталог', 'БРО', '41.80', 'common'):
                self.assertIn(part, warnings[0])
            self.assertNotIn('пропуст', warnings[0])

    def test_manager_category_only_warning_without_status_change(self):
        groups = [group('a'), group('b')]
        for g in groups:
            g['campaign']['name'] = 'БРО — <шаблон> & товари - бро'
        metrics = [row('a', impressions=1), row('b', impressions=1)]
        _, changes, events = self.manager_run(11, metrics, metrics, groups)
        self.assertFalse(changes)
        self.assertEqual(len(events), 2)  # Same name, different campaign IDs.
        self.assertTrue(all('&lt;шаблон&gt; &amp; товари' in e for e in events))

    def test_manager_missing_or_ambiguous_category_is_still_skipped(self):
        names = ['бр - всі товари', 'брошура - тест', '1234 - ктг', 'бро - сер', '1234 - зал - зол']
        groups = [group(str(i)) for i in range(len(names))]
        for g, name in zip(groups, names):
            g['campaign']['name'] = name
        metrics = [row(g['id'], 50) for g in groups]
        _, changes, events = self.manager_run(11, metrics, metrics, groups)
        self.assertFalse(changes)
        self.assertEqual(len(events), len(names))
        self.assertTrue(all('UNKNOWN' in e and 'пропустив' in e for e in events))

    def test_manager_valid_names_keep_working_without_warnings(self):
        names = ['1234 - бро', 'бро - КТГ - всі товари', 'бро - каталог - всі товари']
        groups = [group(str(i)) for i in range(len(names))]
        for g, name in zip(groups, names):
            g['campaign']['name'] = name
        metrics = [row(g['id'], 10) for g in groups]
        _, changes, events = self.manager_run(11, metrics, metrics, groups)
        self.assertEqual(changes, {(g['id'], 'PAUSED') for g in groups})
        self.assertFalse(any('⚠' in e for e in events))

    def test_failed_second_window_no_changes(self):
        with patch.object(manager, 'fetch_data', side_effect=[[row('a', 20)], RuntimeError()]), \
                patch.object(manager, 'change_entity_status') as change:
            with self.assertRaises(RuntimeError):
                manager.process_offers_logic('acc', 'USD', [])
            change.assert_not_called()

    def test_recent_fetches_ads_only_for_qualified_paused_groups(self):
        def fetch(endpoint, params, context):
            if endpoint.endswith('/insights'):
                return [row('1', 6, 1), row('2', 10, 1), row('3', 1, 2), row('4', 1, 2)]
            if endpoint.endswith('/adsets'):
                return [group('1', 'PAUSED'), group('2', 'PAUSED'),
                        group('3', 'PAUSED', 'PAUSED'), group('4')]
            self.assertEqual(selected(params), ['1'])
            return [{'id': 'a', 'adset_id': '1', 'status': 'PAUSED'}]
        with patch.object(recent, 'fetch_data', side_effect=fetch) as get:
            candidates, ads = recent.get_account_state('acc', 'USD', {'recent': '{}'}, [], [])
            self.assertEqual(get.call_count, 3)
            self.assertEqual(set(candidates), {'1', '2'})
            self.assertEqual(set(ads), {'1'})

    def test_recent_no_qualified_no_ads(self):
        with patch.object(recent, 'fetch_data', side_effect=[
                [row('a', 22)], [group('a', 'PAUSED')]]) as get:
            _, ads = recent.get_account_state('acc', 'USD', {'recent': '{}'}, [], [])
            self.assertFalse(ads)
            self.assertEqual(get.call_count, 2)

    def test_recent_cannot_write_after_global_limit_on_another_account(self):
        data = {'a': {'account_id': 'x', 'adset_id': 'a', 'recent_leads': 1,
                      'recent_spend': 1, 'be': 9}}
        with patch.object(recent, 'ACCESS_TOKEN', 'offline'), \
                patch.object(guard, '_current', return_value=({}, None)), \
                patch.object(guard, 'background_window', return_value=None), \
                patch.object(guard, 'set_cooldown', return_value='main'), \
                patch.object(recent, 'send_telegram_lines'), \
                patch.object(recent, 'activate_candidate') as activate, \
                patch.object(recent, 'get_account_state', side_effect=[
                    (data, {}), guard.MetaRateLimitError('adsets', 17, 2446079, 400)]):
            recent.main()
            activate.assert_not_called()

    def test_recent_post_limit_is_handled(self):
        first = next(iter(config.ACCOUNTS))
        data = {'a': {'account_id': first, 'adset_id': 'a', 'recent_leads': 1,
                      'recent_spend': 1, 'be': 9}}
        with patch.object(recent, 'ACCESS_TOKEN', 'offline'), \
                patch.object(guard, '_current', return_value=({}, None)), \
                patch.object(guard, 'background_window', return_value=None), \
                patch.object(guard, 'set_cooldown', return_value='main') as save, \
                patch.object(recent, 'send_telegram_lines'), \
                patch.object(recent, 'get_account_state', side_effect=[(data, {}), ({}, {})]), \
                patch.object(recent.client, 'set_status', side_effect=guard.MetaRateLimitError('status', 17)):
            recent.main()
            save.assert_called_once()

    def test_hygiene_quarantine_prevents_redundant_insights(self):
        ad = dict(group('x'), created_time='2020-01-01T00:00:00+0000', updated_time='y')
        with patch.dict(hygiene.ACCOUNTS, {'acc': 'USD'}), \
                patch.object(hygiene, 'fetch_data', side_effect=[[], [ad]]) as read, \
                patch.object(hygiene, 'cached_rejection', return_value=True), \
                patch.object(hygiene, 'change_entity_status') as change:
            hygiene.process_hygiene_logic('acc', [], [])
            change.assert_not_called()
            self.assertEqual(read.call_count, 2)

    def test_failed_pause_never_replayed_by_low_delivery(self):
        adset = dict(group('a'), created_time='2020-01-01T00:00:00+0000')
        errors = []
        with patch.dict(hygiene.ACCOUNTS, {'acc': 'USD'}), \
                patch.object(hygiene, 'fetch_data', side_effect=[[adset], [], [], []]), \
                patch.object(hygiene, 'change_entity_status', side_effect=RuntimeError('timeout')) as change:
            hygiene.process_hygiene_logic('acc', [], errors)
            change.assert_called_once()
            self.assertEqual(len(errors), 1)

    def test_hygiene_low_delivery_independent_of_no_impressions(self):
        adset = dict(group('a'), created_time='2020-01-01T00:00:00+0000')
        for spend, leads, pause in [(13.67, 0, True), (13.68, 0, False), (0, 1, False)]:
            with patch.dict(hygiene.ACCOUNTS, {'acc': 'PLN'}), \
                    patch.object(hygiene, 'fetch_data', side_effect=[
                        [adset], [row('a', impressions=5)], [row('a', spend, leads)], []]), \
                    patch.object(hygiene, 'change_entity_status', return_value=True) as change:
                hygiene.process_hygiene_logic('acc', [], [])
                self.assertEqual(change.called, pause)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.client = meta.MetaClient('not-a-token')
        self.client.account = 'acct'
        self.url = 'https://graph.facebook.com/v25.0/act_acct/adsets'
        self.sleep = patch.object(meta.time, 'sleep')
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def page(self, body):
        response = MagicMock(status=200, headers={})
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(body).encode()
        return response

    def manager_client(self):
        return meta.MetaClient('offline', insights_timeout=manager.client.insights_timeout,
                               retry_read_timeouts=manager.client.retry_read_timeouts)

    def test_manager_timeout_retries_only_the_failed_insights_page(self):
        client = self.manager_client()
        acc = next(iter(config.ACCOUNTS))
        second = self.url.replace('adsets', 'insights') + '?after=second'
        now = datetime(2026, 12, 25, 10, tzinfo=config.POLAND_TZ)
        daily = dict(row('a', 20), date_start='2026-12-25', date_stop='2026-12-25')
        total = dict(daily, date_start='2026-12-24')
        interrupted = self.page({})
        interrupted.read.side_effect = TimeoutError()
        replies = [self.page({'data': [daily], 'paging': {'next': second}}), interrupted,
                   self.page({'data': [total]}), self.page({'data': [group('a')]})]
        with patch.object(manager, 'client', client), patch.object(manager, 'datetime') as clock, \
                patch.object(meta.urllib.request, 'urlopen', side_effect=replies) as http, \
                patch.object(manager, 'change_entity_status', return_value=True) as change:
            clock.now.return_value = now
            manager.process_offers_logic(acc, 'USD', [])
            change.assert_called_once_with('a', 'PAUSED')
        calls = http.call_args_list
        self.assertEqual([call.kwargs['timeout'] for call in calls], [60, 60, 60, 25])
        self.assertEqual([call.args[0].full_url for call in calls[1:3]], [second, second])
        self.assertEqual(client.retry_counts[acc], 1)
        self.assertEqual(client.calls[acc]['GET insights'], 3)
        self.assertEqual(client.pages[acc]['insights'], 2)

    def test_manager_two_timeouts_discard_previous_page_and_stop(self):
        client = self.manager_client()
        acc = next(iter(config.ACCOUNTS))
        second = self.url.replace('adsets', 'insights') + '?after=second'
        replies = [self.page({'data': [row('a', 20)], 'paging': {'next': second}}),
                   URLError(TimeoutError()), TimeoutError()]
        with patch.object(manager, 'client', client), \
                patch.object(meta.urllib.request, 'urlopen', side_effect=replies) as http, \
                patch.object(manager, 'change_entity_status') as change:
            with self.assertRaisesRegex(RuntimeError, 'TimeoutError'):
                manager.process_offers_logic(acc, 'USD', [])
            change.assert_not_called()
        self.assertEqual(http.call_count, 3)
        self.assertEqual([call.args[0].full_url for call in http.call_args_list[1:]], [second, second])
        self.assertFalse(client.reads_ok[acc])
        self.assertEqual(client.retry_counts[acc], 1)

    def test_manager_transient_and_timeout_retries_share_budget(self):
        client = self.manager_client()
        unavailable = HTTPError(self.url, 503, 'busy', {}, io.BytesIO(b'{}'))
        replies = [unavailable, self.page({'data': []}),
                   URLError(TimeoutError()), self.page({'data': []}), TimeoutError()]
        with patch.object(meta.urllib.request, 'urlopen', side_effect=replies) as http:
            for account in ('one', 'two'):
                client.account = account
                self.assertEqual(client.read(self.url, {}, 'list'), [])
            with self.assertRaisesRegex(RuntimeError, 'TimeoutError'):
                client.read(self.url, {}, 'list')
        self.assertEqual(http.call_count, 5)
        self.assertEqual(client.retry_counts, {'one': 1, 'two': 1})

    def test_manager_does_not_replay_writes_limits_or_other_errors(self):
        client = self.manager_client()
        limited = HTTPError(self.url, 400, 'limit', {},
                            io.BytesIO(b'{"error":{"code":17,"error_subcode":2446079}}'))
        delayed = self.page({})
        delayed.headers = {'Retry-After': '90'}
        delayed.read.side_effect = TimeoutError()
        with patch.object(meta.urllib.request, 'urlopen', side_effect=[
                TimeoutError(), limited, delayed, URLError(ConnectionRefusedError())]) as http:
            with self.assertRaises(RuntimeError):
                client.set_status('a', 'PAUSED')
            with self.assertRaises(guard.MetaRateLimitError):
                client.read(self.url, {}, 'list')
            with self.assertRaisesRegex(RuntimeError, 'TimeoutError'):
                client.read(self.url, {}, 'list')
            with self.assertRaisesRegex(RuntimeError, 'URLError'):
                client.read(self.url, {}, 'list')
        self.assertEqual(http.call_count, 4)
        self.assertEqual(client.retries, 0)

    def test_other_clients_keep_default_timeout_and_no_timeout_retry(self):
        with patch.object(meta.urllib.request, 'urlopen', side_effect=TimeoutError()) as http:
            with self.assertRaises(RuntimeError):
                self.client.read(self.url.replace('adsets', 'insights'), {}, 'insights')
        self.assertEqual(http.call_count, 1)
        self.assertEqual(http.call_args.kwargs['timeout'], 25)
        self.assertEqual(self.client.retries, 0)

    def test_pagination_and_counts(self):
        pages = [self.page({'data': [{'id': 'a'}], 'paging': {'next': self.url+'?after=1'}}),
                 self.page({'data': [{'id': 'b'}]})]
        with patch.object(meta.urllib.request, 'urlopen', side_effect=pages):
            self.assertEqual(len(self.client.read(self.url, {}, 'list')), 2)
        self.assertEqual(self.client.calls['acct']['GET adsets'], 2)

    def test_bad_second_page_discards_partial_read(self):
        pages = [self.page({'data': [{'id': 'a'}], 'paging': {'next': self.url+'?after=1'}}),
                 self.page({'paging': {}})]
        with patch.object(meta.urllib.request, 'urlopen', side_effect=pages):
            with self.assertRaises(RuntimeError):
                self.client.read(self.url, {}, 'list')
        self.assertFalse(self.client.reads_ok['acct'])

    def test_declined_or_incomplete_filter_one_fallback(self):
        for result in (meta.MetaAPIError('filter', 400, 100), [], [{'id': 'other'}]):
            read = Mock(side_effect=[result, [{'id': 'a'}, {'id': 'other'}]])
            self.assertEqual(meta.by_adsets(read, self.url, 'id', ['a'], 'ads'), [{'id': 'a'}])
            self.assertNotIn('filtering', read.call_args.args[1])
            self.assertEqual(read.call_count, 2)

    def test_filtered_chunks_avoid_per_group_requests(self):
        ids = [str(i) for i in range(240)]
        read = Mock(side_effect=lambda url, params, context: [{'id': i} for i in selected(params)])
        self.assertEqual(len(meta.by_adsets(read, self.url, 'id', ids, 'ads')), 240)
        self.assertEqual(read.call_count, 3)

    def test_rate_limit_not_retried_or_fallen_back(self):
        headers = {'X-Business-Use-Case-Usage': json.dumps({'acct': [
            {'type': 'ads_management', 'total_time': 100, 'estimated_time_to_regain_access': 19}]}),
            'Retry-After': '600'}
        body = io.BytesIO(b'{"error":{"code":17,"error_subcode":2446079}}')
        exc = HTTPError(self.url, 400, 'limit', headers, body)
        with patch.object(meta.urllib.request, 'urlopen', side_effect=exc) as http:
            with self.assertRaises(guard.MetaRateLimitError) as raised:
                meta.by_adsets(self.client.read, self.url, 'id', ['x'], 'test')
            self.assertEqual(raised.exception.retry_seconds, 1140)
            self.assertTrue(guard._account_limit(raised.exception))
            self.assertEqual(http.call_count, 1)

    def test_unknown_post_not_replayed(self):
        with patch.object(meta.urllib.request, 'urlopen', side_effect=TimeoutError()) as http:
            with self.assertRaises(RuntimeError):
                self.client.set_status('x', 'PAUSED')
            self.assertEqual(http.call_count, 1)

    def test_missing_metric_is_not_zero(self):
        page = self.page({'data': [{'ad_id': 'ad'}]})
        with patch.object(meta.urllib.request, 'urlopen', return_value=page):
            with self.assertRaises(RuntimeError):
                self.client.read(self.url.replace('adsets', 'insights'),
                                 {'level': 'ad', 'fields': 'ad_id,impressions'}, 'list')

    def test_filter_superset_reused(self):
        read = Mock(return_value=[{'id': 'a'}, {'id': 'b'}, {'id': 'c'}])
        self.assertEqual(meta.by_adsets(read, self.url, 'id', ['b'], 'adsets'), [{'id': 'b'}])
        self.assertEqual(read.call_count, 1)

    def test_deadline_stops_new_calls(self):
        self.client.deadline = -1
        with patch.object(meta.urllib.request, 'urlopen') as http:
            with self.assertRaises(meta.BackgroundWindowClosed):
                self.client.set_status('x', 'ACTIVE')
            http.assert_not_called()


class GuardTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = datetime(2026, 12, 21, 3, 5, tzinfo=timezone.utc)
        for mock in (patch.object(guard, '_now', side_effect=lambda: self.now),
                     patch.object(guard, '_path', return_value=str(Path(tmp.name) / 'state.json')),
                     patch.object(guard, 'send_telegram'),
                     patch.object(guard, 'GITHUB_TOKEN', ''),
                     patch.dict(guard.os.environ, {'GITHUB_ACTIONS': 'false', 'GITHUB_STEP_SUMMARY': ''})):
            mock.start()
            self.addCleanup(mock.stop)
        self.err = guard.MetaRateLimitError('adsets', 17, 2446079, 400)
        self.err.edge = 'adsets'
        self.client = meta.MetaClient('offline')

    def pause(self):
        return guard.set_cooldown('main', '17', 'test', account='a', exc=self.err)

    def test_ambiguous_limit_blocks_both_then_one_two_four_slots(self):
        for hour, minute in ((3, 15), (3, 45), (4, 45)):
            self.assertEqual(self.pause(), 'main')
            run = guard.RuleRun('fb_manager', self.client, ['a', 'b'])
            self.assertFalse(run.allow('a') or run.allow('b'))
            self.now = self.now.replace(hour=hour, minute=minute)
            self.assertEqual(guard._parse_dt(run.state['until']), self.now)
            self.assertFalse(guard.cooldown_active()[0])

    def test_header_delay_and_account_scope(self):
        self.err.retry_seconds = 4500
        self.err.usage = {'ads_management.call_count': 100}
        self.assertEqual(self.pause(), 'a')
        run = guard.RuleRun('fb_manager', self.client, ['a', 'b'])
        self.assertFalse(run.allow('a'))
        self.assertTrue(run.allow('b'))
        self.assertEqual(guard._parse_dt(run.state['accounts']['a']['until']),
                         self.now + timedelta(seconds=4500))
        self.err.usage['app.total_time'] = 100
        self.assertEqual(self.pause(), 'main')

    def test_recovery_requires_the_affected_resource_and_complete_cycle(self):
        self.pause()
        self.now += timedelta(minutes=15)
        run = guard.RuleRun('fb_manager', self.client, ['a', 'b'])
        run.results['a'] = 'complete'
        run.finish()
        self.assertTrue(guard._load('main')['until'])
        run.results['b'] = 'complete'
        run.finish()
        self.assertTrue(guard._load('main')['until'])
        self.client.reads_ok['a'].add('adsets')
        run.finish()
        self.assertIsNone(guard._load('main')['until'])

    def test_old_success_cannot_clear_a_newer_pause(self):
        self.pause()
        old = guard._load('main')
        self.now += timedelta(minutes=15)
        self.pause()
        self.now += timedelta(hours=1)
        guard.clear_after_success('main', observed=old)
        self.assertNotEqual(old['until'], guard._load('main')['until'])
        self.assertTrue(guard._load('main')['until'])

    def test_conflict_rechecks_latest_record_and_keeps_longer_pause(self):
        newer = {'until': (self.now + timedelta(hours=2)).isoformat()}
        conflict = HTTPError('https://example.invalid', 409, 'conflict', {}, None)
        with patch.object(guard, 'REPOSITORY', 'test/test'), \
                patch.object(guard, 'GITHUB_TOKEN', 'fake'), \
                patch.object(guard, '_current', side_effect=[({}, 'a'), (newer, 'b')]) as get, \
                patch.object(guard, '_github', side_effect=conflict) as put, \
                patch.object(guard.time, 'sleep'):
            self.pause()
            self.assertEqual(put.call_count, 1)
            self.assertEqual(get.call_count, 2)

    def test_background_waits_for_manager(self):
        slot = self.now.replace(minute=0).timestamp()
        running = {'created_at': self.now.replace(minute=0).isoformat(), 'status': 'in_progress'}
        done = dict(running, status='completed', conclusion='success')
        with patch.dict(guard.os.environ, {'GITHUB_ACTIONS': 'true'}), \
                patch.object(guard.time, 'time', side_effect=[slot+10, slot+300, slot+315, slot+315]), \
                patch.object(guard.time, 'monotonic', return_value=1), \
                patch.object(guard.time, 'sleep') as sleep, \
                patch.object(guard, '_github', side_effect=[{'workflow_runs': [running]},
                                                            {'workflow_runs': [done]}]):
            self.assertEqual(guard.background_window(), 356)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [290, 15])

    def test_background_does_not_start_too_late(self):
        late = self.now.replace(minute=12).timestamp()
        with patch.dict(guard.os.environ, {'GITHUB_ACTIONS': 'true'}), \
                patch.object(guard.time, 'time', return_value=late), \
                patch.object(guard, '_github') as api:
            with self.assertRaises(RuntimeError):
                guard.background_window()
            api.assert_not_called()


if __name__ == '__main__':
    unittest.main()
