"""Quota-aware Meta reads for the rules. No live requests at import time."""
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from email.utils import parsedate_to_datetime

from fb_api_guard import MetaRateLimitError
from fb_config import API_VER

# This is a list-edge filter, not Graph's multi-ID lookup (charged per ID).
ID_CHUNK = 100
PAGE_SIZE = 500
DEFAULT_TIMEOUT = 25
FILTER_BY_ACTIVITY = os.getenv('FB_FILTER_BY_ACTIVITY', '1') != '0'


class BackgroundWindowClosed(RuntimeError):
    pass


class IncompatibleRanges(RuntimeError):
    """The multi-range response cannot be safely assigned to calendar periods."""


class MetaAPIError(RuntimeError):
    def __init__(self, context, status, code=None, subcode=None):
        self.status, self.code, self.subcode = status, code, subcode
        # Do not log request URLs, raw bodies or tokens in public Actions logs.
        super().__init__(f"Meta HTTP {status} {context}: code={code}, subcode={subcode}")


def _number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and n > 0 else 0
    except (TypeError, ValueError):
        return 0


def _retry_seconds(value):
    try:
        return max(0, math.ceil(parsedate_to_datetime(str(value)).timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError):
        return math.ceil(_number(value))


def _usage(headers, account, kind):
    headers = {k.lower(): v for k, v in (headers or {}).items()}

    def read(name):
        try:
            value = json.loads(headers.get(name, '{}'))
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            return {}

    values = {}
    def add(prefix, data, fields=('call_count', 'total_cputime', 'total_time')):
        for field in fields:
            if field in data:
                key = f'{prefix}.{field}'
                values[key] = max(values.get(key, 0), _number(data[field]))

    add('app', read('x-app-usage'))
    add('account', read('x-ad-account-usage'), ('acc_id_util_pct',))
    buc = read('x-business-use-case-usage')
    delay = _retry_seconds(headers.get('retry-after'))
    records = buc.get(account, buc.get('act_' + account, []))
    if isinstance(records, list):
        for row in records:
            if isinstance(row, dict) and row.get('type') == kind:
                add(kind, row)
                delay = max(delay, math.ceil(60 * _number(row.get('estimated_time_to_regain_access'))))
    return values, delay


class MetaClient:
    """One sequential rules process. Counts actual pages, retries and status writes."""
    def __init__(self, token, before_request=None, *, insights_timeout=DEFAULT_TIMEOUT,
                 retry_read_timeouts=False):
        self.token = token
        self.before_request = before_request
        self.insights_timeout = insights_timeout
        self.retry_read_timeouts = retry_read_timeouts
        self.account = ''
        self.calls = defaultdict(Counter)
        self.pages = defaultdict(Counter)
        self.peaks = defaultdict(dict)
        self.reads_ok = defaultdict(set)
        self.retry_counts = Counter()
        self.retries = 0
        self.deadline = None

    def report(self):
        for account, calls in self.calls.items():
            print('META_REQUESTS ' + json.dumps({
                'account': account, 'requests': dict(calls),
                'peak_pct': self.peaks[account], 'retries': self.retry_counts[account],
            }, sort_keys=True), flush=True)

    def _retry_read(self, attempt, data, edge, delay, reason):
        # One retry per GET page, sharing the existing two-retry budget for the run.
        if data is not None or attempt or delay or self.retries >= 2:
            return False
        self.retry_counts[self.account] += 1
        self.retries += 1
        print(f'META_RETRY account={self.account} edge={edge} reason={reason}', flush=True)
        time.sleep(2)
        return True

    def _request(self, url, context, edge, data=None):
        operation = 'POST status' if data is not None else 'GET ' + edge
        kind = 'ads_insights' if edge == 'insights' else 'ads_management'
        timeout = self.insights_timeout if data is None and edge == 'insights' else DEFAULT_TIMEOUT
        for attempt in range(2):
            if self.before_request:
                self.before_request()
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise BackgroundWindowClosed('Резерв часу для Manager. Операції зупинено.')
            time.sleep(0.1)
            req = urllib.request.Request(url, data=data, headers={'Authorization': f'Bearer {self.token}'})
            self.calls[self.account][operation] += 1
            headers = None
            try:
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    status, headers = response.status, response.headers
                    raw = response.read()
            except urllib.error.HTTPError as exc:
                status, headers, raw = exc.code, exc.headers, exc.read()
            except OSError as exc:
                # urlopen wraps connection timeouts, while read() can raise directly.
                cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                if self.retry_read_timeouts and isinstance(cause, TimeoutError):
                    _, delay = _usage(headers, self.account, kind)
                    if self._retry_read(attempt, data, edge, delay, 'timeout'):
                        continue
                    raise RuntimeError(f'Meta {context}: TimeoutError') from None
                raise RuntimeError(f'Meta {context}: {type(exc).__name__}') from None

            usage, delay = _usage(headers, self.account, kind)
            for key, value in usage.items():
                peak = self.peaks[self.account]
                peak[key] = max(value, peak.get(key, 0))
            try:
                result = json.loads(raw)
            except (TypeError, ValueError):
                result = None
            if 200 <= status < 300 and isinstance(result, dict) and 'error' not in result:
                return result

            error = result.get('error') if isinstance(result, dict) else None
            error = error if isinstance(error, dict) else {}
            code, sub = error.get('code'), error.get('error_subcode')
            if (status == 429 or code in (4, 17, 32, 613, 80000, 80004)
                    or sub in (1504022, 2446079)
                    or 'request limit' in str(error.get('message', '')).lower()):
                exc = MetaRateLimitError(context, code, sub, status)
                exc.retry_seconds = delay
                exc.edge = edge
                exc.usage = usage
                raise exc
            if ((status in (502, 503, 504) or code == 2)
                    and self._retry_read(attempt, data, edge, delay, 'transient')):
                continue
            raise MetaAPIError(context, status, code, sub)

    def read(self, endpoint, params, context, *, check_page=None):
        edge = endpoint.rsplit('/', 1)[-1]
        url = endpoint + '?' + urllib.parse.urlencode(params)
        rows, visited, seen_ids = [], set(), set()
        while url:
            if check_page is not None:
                check_page(len(visited))
            target = urllib.parse.urlsplit(url)
            if target.scheme != 'https' or target.netloc != 'graph.facebook.com' or url in visited:
                raise RuntimeError(f'Invalid pagination: {context}')
            visited.add(url)
            page = self._request(url, context, edge)
            data = page.get('data')
            paging = page.get('paging', {})
            if not isinstance(data, list) or not isinstance(paging, dict):
                raise RuntimeError(f'Incomplete Meta response: {context}')
            id_field = params['level'] + '_id' if edge == 'insights' else 'id'
            if any(not isinstance(r, dict) or not r.get(id_field) for r in data):
                raise RuntimeError(f'Missing {id_field}: {context}')
            for row in data:
                key = row[id_field]
                if edge == 'insights' and 'time_ranges' in params:
                    # The same group legitimately occurs in both periods and on different pages.
                    key = (key, row.get('date_start'), row.get('date_stop'))
                    if key in seen_ids:
                        raise IncompatibleRanges('duplicate group and dates')
                if key in seen_ids:
                    raise RuntimeError(f'Duplicate {id_field} in pagination: {context}')
                seen_ids.add(key)
            if edge == 'insights':
                required = {'spend', 'impressions'}.intersection(params['fields'].split(','))
                if any(r.get(field) in (None, '') for r in data for field in required):
                    raise RuntimeError(f'Incomplete metrics: {context}')
            self.pages[self.account][edge] += 1
            rows.extend(data)
            url = paging.get('next')
            if url is not None and not isinstance(url, str):
                raise RuntimeError(f'Invalid next page: {context}')
        self.reads_ok[self.account].add(edge)
        return rows

    def set_status(self, entity_id, status):
        body = urllib.parse.urlencode({'status': status}).encode()
        result = self._request(f'https://graph.facebook.com/{API_VER}/{entity_id}',
                               f'change status {entity_id}', 'status', body)
        if result.get('success') is not True:
            raise RuntimeError(f'Unconfirmed status change: {entity_id}')
        self.reads_ok[self.account].add('status')
        return True


def by_adsets(read, endpoint, fields, ids, context):
    """Use an account edge, validate the result and fall back once on filter incompatibility."""
    wanted = sorted(set(ids))
    if not wanted:
        return []
    params = {'fields': fields, 'limit': PAGE_SIZE}
    key = 'adset_id' if endpoint.endswith('/ads') else 'id'
    if FILTER_BY_ACTIVITY:
        found = {}
        for i in range(0, len(wanted), ID_CHUNK):
            chunk = wanted[i:i + ID_CHUNK]
            selection = json.dumps([{'field': 'adset.id', 'operator': 'IN', 'value': chunk}],
                                   separators=(',', ':'))
            try:
                rows = read(endpoint, {**params, 'filtering': selection}, context=context)
            except MetaAPIError as exc:
                if exc.code != 100 and exc.status != 414:
                    raise
                break
            # Some versions can ignore a filter or omit unavailable/archived IDs.
            # Never treat a doubtful response as proof that a group has no ads.
            returned = {r.get(key) for r in rows}
            if not set(chunk).issubset(returned):
                break
            if returned != set(chunk) and set(wanted).issubset(returned):
                print(f'::warning::META_FILTER ignored: {context}', flush=True)
                allowed = set(wanted)
                return [r for r in rows if r.get(key) in allowed]
            for row in rows:
                if row.get(key) in chunk:
                    found[row['id']] = row
        else:
            print(f'META_FILTER {context} groups={len(wanted)} rows={len(found)}', flush=True)
            return list(found.values())
        print(f'::warning::META_FILTER fallback: {context}', flush=True)

    allowed = set(wanted)
    return [r for r in read(endpoint, params, context=context) if r.get(key) in allowed]


def activity(rows, get_leads):
    """Index only the current response. Do not cache live spend, leads or statuses across jobs."""
    stats = {}
    for row in rows:
        stats[row['adset_id']] = {
            's': float(row.get('spend', 0)),
            'l': get_leads(row.get('actions', [])),
            'i': int(row.get('impressions', 0)),
        }
    return {aid: metrics for aid, metrics in stats.items() if any(v > 0 for v in metrics.values())}
