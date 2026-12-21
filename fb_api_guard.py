import base64
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

DEFAULT_COOLDOWN_MINUTES = int(os.environ.get("META_API_COOLDOWN_MINUTES", "60"))
REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "").strip()
GITHUB_TOKEN = os.environ.get("META_GITHUB_TOKEN", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


class MetaRateLimitError(RuntimeError):
    def __init__(self, context="", code=None, subcode=None, http_status=None):
        self.context = context
        self.code = code
        self.subcode = subcode
        self.http_status = http_status
        self.retry_seconds = 0
        self.edge = ''
        self.usage = {}
        super().__init__(
            f"Meta rate limit — {context}; HTTP {http_status}, "
            f"code={code}, subcode={subcode}"
        )


def _now():
    return datetime.now(timezone.utc)


def _path(channel):
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(channel or "main"))
    return f".meta_api_cooldown_{safe}.json"


def _load(channel):
    try:
        with open(_path(channel), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise RuntimeError("Не вдалося прочитати стан Meta API") from exc


def _parse_dt(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def cooldown_active(channel="main"):
    state = _load(channel)
    until = _parse_dt(state.get("until"))
    return bool(until and _now() < until.astimezone(timezone.utc)), state


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode("utf-8")

    try:
        urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=10)
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            plain = html.unescape(re.sub(r"<[^>]+>", "", message))
            retry = urllib.parse.urlencode({
                "chat_id": TELEGRAM_CHAT_ID,
                "text": plain,
                "disable_web_page_preview": "true",
            }).encode("utf-8")
            try:
                urllib.request.urlopen(
                    urllib.request.Request(url, data=retry),
                    timeout=10,
                )
                return
            except Exception:
                pass
        print(f"⚠️ API guard Telegram HTTP {exc.code}", flush=True)
    except Exception as exc:
        print(f"⚠️ API guard Telegram error: {exc}", flush=True)


def _github(path, body=None):
    request = urllib.request.Request(
        f'https://api.github.com/repos/{REPOSITORY}/{path}',
        headers={'Authorization': f'Bearer {GITHUB_TOKEN}',
                 'Accept': 'application/vnd.github+json',
                 'Content-Type': 'application/json',
                 'User-Agent': 'fb-ads-automator-api-guard'},
        data=json.dumps(body).encode() if body is not None else None,
        method='PUT' if body is not None else 'GET')
    with urllib.request.urlopen(request, timeout=12) as response:
        return json.load(response)


def _current(channel='main'):
    if not (REPOSITORY and GITHUB_TOKEN):
        if os.getenv('GITHUB_ACTIONS') == 'true':
            raise RuntimeError('Не налаштовано доступ до стану паузи GitHub')
        return _load(channel), None
    try:
        obj = _github(f'contents/{_path(channel)}?ref=main')
    except urllib.error.HTTPError as exc:
        if exc.code == 404 and not os.path.exists(_path(channel)):
            return {}, None
        raise
    return json.loads(base64.b64decode(obj['content'])), obj['sha']


def _update(channel, operation, change):
    """Compare-and-swap, including other accounts' newer pauses on conflicts."""
    for attempt in range(3):
        current, sha = _current(channel)
        state = change(current)
        if state is None:
            return False
        content = json.dumps(state, ensure_ascii=False, indent=2) + '\n'
        if REPOSITORY and GITHUB_TOKEN:
            payload = {'message': f'{operation} Meta API cooldown: {channel}',
                       'branch': 'main', 'content': base64.b64encode(content.encode()).decode()}
            if sha:
                payload['sha'] = sha
            try:
                _github('contents/' + _path(channel), payload)
            except urllib.error.HTTPError as exc:
                if exc.code != 409 or attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))
                continue
        with open(_path(channel), 'w', encoding='utf-8') as f:
            f.write(content)
        return True


def _scope(state, key):
    return state if key == 'main' else state.get('accounts', {}).get(key, {})


def _active(record):
    until = _parse_dt(record.get('until'))
    if record.get('until') and (not until or not until.tzinfo):
        raise RuntimeError('Некоректний час завершення паузи Meta API')
    return bool(until and until > _now())


def _with_scope(state, key, record):
    if key == 'main':
        return {**record, 'accounts': state.get('accounts', {})}
    updated = dict(state.get('accounts', {}))
    if record.get('until'):
        updated[key] = record
    else:
        updated.pop(key, None)
    return {**state, 'accounts': updated}


def _account_limit(exc):
    # A lone legacy 17/2446079 is ambiguous. Never infer account isolation from it.
    if exc.code in (4, 32, 613) or any(
            k.startswith('app.') and v >= 100 for k, v in exc.usage.items()):
        return False
    return exc.code in (80000, 80004) or any(
        k.startswith(('ads_management.', 'ads_insights.', 'account.')) and v >= 100
        for k, v in exc.usage.items())


def set_cooldown(channel, reason, triggered_by, minutes=None, *, account=None, exc=None):
    now = _now()
    key = account if account and exc and _account_limit(exc) else 'main'

    def change(state):
        old = _scope(state, key)
        active = _active(old)
        strikes = min(3, int(old.get('strikes', 0)) + int(not active))
        if minutes is not None or exc is None:
            seconds = 60 * (minutes or DEFAULT_COOLDOWN_MINUTES)
        else:
            # One probe by the next Manager slot, then back off by 2 and 4 slots.
            slot = 900
            seconds = slot * 2 ** (max(1, strikes) - 1) - (now.timestamp() % slot)
            if seconds < 180:
                seconds += slot
            seconds = max(seconds, exc.retry_seconds)
        until = now + timedelta(seconds=seconds)
        if active and _parse_dt(old['until']) >= until:
            return None
        return _with_scope(state, key, {
            'channel': channel, 'set_at': now.isoformat(), 'until': until.isoformat(),
            'reason': str(reason), 'triggered_by': triggered_by, 'strikes': strikes,
            'account': account, 'edge': exc.edge if exc else '',
        })

    if _update(channel, 'Set', change):
        until = _scope(_load(channel), key)['until']
        print(f'🚨 Meta API cooldown до {until} ({key})', flush=True)
        send_telegram(
            f'🚨 <b>META API RATE LIMIT</b> • {html.escape(key)}\n'
            f'{html.escape(str(reason))} • {html.escape(triggered_by)}\n'
            f'Пауза запитів до {until}. Реклама продовжує працювати.')
    return key


def clear_after_success(channel, *, key='main', observed=None):
    observed = _scope(_load(channel), key) if observed is None else observed
    if not observed.get('until') or _active(observed):
        return

    def change(current):
        record = _scope(current, key)
        if _active(record) or any(record.get(k) != observed.get(k) for k in ('set_at', 'until')):
            return None
        return _with_scope(current, key, {
            'channel': channel, 'until': None, 'recovered_at': _now().isoformat(),
            'previous_reason': record.get('reason'),
            'previous_triggered_by': record.get('triggered_by'),
        })

    if _update(channel, 'Clear', change):
        print(f'✅ Meta API cooldown очищено ({key})', flush=True)
        send_telegram(f'✅ <b>META API ВІДНОВИЛОСЬ</b> • {html.escape(key)}')


def background_window():
    """Wait inside the externally dispatched job. No extra calls to Meta."""
    if os.getenv('GITHUB_ACTIONS') != 'true':
        return None
    start = time.time()
    slot = start - start % 900
    # Allow Manager to finish first. Leave 3 minutes before its next dispatch.
    deadline = min(slot + 720, start + 660)
    time.sleep(max(0, slot + 300 - start))
    while time.time() < deadline - 35:
        result = _github('actions/workflows/runner.yml/runs?branch=main&per_page=5')
        current = [r for r in result['workflow_runs']
                   if _parse_dt(r['created_at']).timestamp() >= slot]
        if current and all(r['status'] == 'completed' for r in current):
            if any(r['conclusion'] != 'success' for r in current):
                raise RuntimeError('Manager завершився з помилкою. Фоновий запуск зупинено.')
            return time.monotonic() + (deadline - time.time())
        time.sleep(15)
    raise RuntimeError('Не підтверджено вільне вікно після Manager. Запити до Meta пропущено.')


class RuleRun:
    def __init__(self, name, client, accounts):
        self.name, self.client = name, client
        self.results = dict.fromkeys(accounts, 'not_run')
        if name != 'fb_manager':
            client.deadline = background_window()
        self.state, _ = _current()
        self.blocked = set()
        for key in ('main', *accounts):
            record = _scope(self.state, key)
            if _active(record):
                self.blocked.add(key)
                print(f"⏸️ {name} | {key} | Meta API cooldown до {record['until']}", flush=True)

    def allow(self, account):
        if 'main' in self.blocked or account in self.blocked:
            self.results[account] = 'cooldown'
            return False
        self.client.account = account
        self.results[account] = 'partial'
        return True

    def limit(self, account, exc):
        reason = f'Code {exc.code}' + (f'/{exc.subcode}' if exc.subcode else '')
        print(f'🚨 {exc}', flush=True)
        self.results[account] = 'rate_limit'
        key = set_cooldown('main', reason, self.name, account=account, exc=exc)
        self.blocked.add(key)

    def finish(self):
        full = all(result == 'complete' for result in self.results.values())
        result = 'complete' if full else 'incomplete'
        message = f'{self.name} {result} ' + json.dumps(self.results, sort_keys=True)
        print(('' if full else '::warning::') + message, flush=True)
        if os.getenv('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
                out.write(f'**{self.name} — {result}**\n\n')
                for account, status in self.results.items():
                    calls = dict(self.client.calls.get(account, {}))
                    out.write(f'- {account} • {status} • {json.dumps(calls)}\n')
        if self.name != 'fb_manager':
            return
        now = _now()
        next_slot = datetime.fromtimestamp((int(now.timestamp()) // 900 + 1) * 900, timezone.utc)
        print(f'MANAGER_CYCLE completed_at={now.isoformat()} full={full} '
              f'next_slot={next_slot.isoformat()}', flush=True)
        for key in ('main', *self.results):
            record = _scope(self.state, key)
            if not record.get('until') or key in self.blocked:
                continue
            if key == 'main' and not full:
                continue
            account = record.get('account')
            if account and account in self.results:
                if self.results[account] != 'complete':
                    continue
                edge = record.get('edge')
                # No synthetic writes for a probe. Manager reads adsets on the same
                # management quota as ads and writes. Require a successful read.
                probe = 'adsets' if edge in ('ads', 'status') else edge
                if probe and probe not in self.client.reads_ok[account]:
                    continue
            clear_after_success('main', key=key, observed=record)
