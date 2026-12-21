import os
import urllib.request
import urllib.parse
import json
import time
import html
import base64
from datetime import datetime, timezone, timedelta

from fb_api_guard import MetaRateLimitError, RuleRun
from fb_meta import BackgroundWindowClosed, MetaClient, PAGE_SIZE, MetaAPIError
from fb_config import (
    ACCOUNTS,
    OFFERS,
    API_VER,
    POLAND_TZ,
    ATTRIBUTION_WINDOW,
    HYGIENE_MIN_AGE_DAYS,
    HYGIENE_NO_IMPRESSIONS_DAYS,
    HYGIENE_LOW_DELIVERY_DAYS,
    HYGIENE_LOW_DELIVERY_FACTOR,
    currency_rate,
    currency_symbol,
    parse_campaign_name,
)

ACCESS_TOKEN = os.environ.get('FB_ACCESS_TOKEN')
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID')

# Оголошення, для яких Meta відхилила PAUSED через недоступний creative.
# Persist між GitHub runners, щоб не надсилати однакові невдалі POST щодня.
HYGIENE_REJECTIONS_FILE = 'hygiene_creative_rejections.json'
HYGIENE_REJECTION_RETRY_DAYS = 30
HYGIENE_TIME_BUDGET_SECONDS = 9 * 60
HYGIENE_MAX_STATUS_CALLS = 120
_hygiene_started_monotonic = time.monotonic()
_hygiene_status_calls = 0
_hygiene_rejections = {}
_hygiene_rejections_dirty = False
_listing_checks = {}

# A parent can suppress delivery without changing the child's own ACTIVE status.
# This is only a prefilter. The existing local status and age checks remain authoritative.
_GROUP_STATES = ('ACTIVE', 'CAMPAIGN_PAUSED', 'IN_PROCESS', 'WITH_ISSUES')
_LIST_STATES = {
    'adsets': _GROUP_STATES,
    'ads': _GROUP_STATES + ('ADSET_PAUSED', 'PENDING_REVIEW', 'DISAPPROVED',
                            'PREAPPROVED', 'PENDING_BILLING_INFO'),
}


class ProbeDeferred(RuntimeError):
    pass


class PageBudgetReached(RuntimeError):
    pass


class HygieneTimeBudgetExceeded(RuntimeError):
    pass


def check_execution_budget():
    if time.monotonic() - _hygiene_started_monotonic > HYGIENE_TIME_BUDGET_SECONDS:
        raise HygieneTimeBudgetExceeded("Досягнуто безпечного 9-хвилинного ліміту Hygiene")


def load_rejections():
    global _hygiene_rejections, _hygiene_rejections_dirty, _listing_checks
    _listing_checks = {}
    try:
        with open(HYGIENE_REJECTIONS_FILE, encoding='utf-8') as f:
            payload = json.load(f)
        _hygiene_rejections = payload.get('failures', {})
        if isinstance(payload.get('listing_checks'), dict):
            _listing_checks = payload['listing_checks']
    except FileNotFoundError:
        _hygiene_rejections = {}
    except Exception as e:
        # Fail-closed: помилка завантаження виключень не повинна породити
        # шторм повторних POST до десятків відомих проблемних оголошень.
        raise RuntimeError(f"Не вдалося завантажити Hygiene rejection cache: {e}") from e
    _hygiene_rejections_dirty = False


def cached_rejection(ad_id, updated_time=None):
    record = _hygiene_rejections.get(str(ad_id))
    if not record:
        return False
    # Нове редагування оголошення може виправити creative: повторний PAUSED дозволений.
    if updated_time and record.get('updated_time') and updated_time != record['updated_time']:
        return False
    retry_at = record.get('retry_after')
    try:
        return bool(retry_at and datetime.now(timezone.utc) < datetime.fromisoformat(retry_at))
    except Exception:
        return False


def record_rejection(ad_id, updated_time, subcode):
    global _hygiene_rejections_dirty
    now = datetime.now(timezone.utc)
    _hygiene_rejections[str(ad_id)] = {
        'error_subcode': subcode,
        'recorded_at': now.isoformat(),
        'retry_after': (now + timedelta(days=HYGIENE_REJECTION_RETRY_DAYS)).isoformat(),
        'updated_time': updated_time or None,
    }
    _hygiene_rejections_dirty = True


def save_rejections():
    global _hygiene_rejections_dirty
    if not _hygiene_rejections_dirty:
        return

    content = json.dumps({'failures': _hygiene_rejections, 'listing_checks': _listing_checks},
                         ensure_ascii=False, indent=2) + '\n'
    repo = os.getenv('GITHUB_REPOSITORY')
    token = os.getenv('META_GITHUB_TOKEN')
    if not repo or not token:
        print("⚠️ Кеш Hygiene не збережено між запусками: немає GitHub token.", flush=True)
        return

    path = HYGIENE_REJECTIONS_FILE
    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/vnd.github+json',
        'Content-Type': 'application/json',
        'User-Agent': 'fb-hygiene-rejections',
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as response:
        current = json.load(response)
    payload = json.dumps({
        'message': 'Update Hygiene cache and list filter validation',
        'branch': 'main',
        'sha': current['sha'],
        'content': base64.b64encode(content.encode('utf-8')).decode('ascii'),
    }).encode('utf-8')
    req = urllib.request.Request(url, data=payload, headers=headers, method='PUT')
    with urllib.request.urlopen(req, timeout=20):
        pass
    _hygiene_rejections_dirty = False


def esc(text):
    return html.escape(str(text), quote=False)


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print(" ⚠️ TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID не задані — сповіщення пропущено.", flush=True)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        'chat_id': TELEGRAM_CHAT_ID,
        'text': message,
        'parse_mode': 'HTML',
        'disable_web_page_preview': 'true',
    }).encode('utf-8')
    try:
        req = urllib.request.Request(url, data=data)
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        print(f" ⚠️ Не вдалося надіслати Telegram-повідомлення: {e}", flush=True)


def send_telegram_lines(header, lines, max_chars=3800):
    """Надсилає звіт частинами, щоб не перевищити ліміт Telegram."""
    if not lines:
        send_telegram(header)
        return

    chunks = []
    current = header
    for line in lines:
        candidate = current + "\n\n" + line
        if len(candidate) > max_chars and current != header:
            chunks.append(current)
            current = header + "\n\n" + line
        else:
            current = candidate
    chunks.append(current)

    for chunk in chunks:
        send_telegram(chunk)


client = MetaClient(ACCESS_TOKEN, before_request=check_execution_budget)


def fetch_data(endpoint, params, errors=None, context=""):
    try:
        return client.read(endpoint, params, context)
    except (MetaRateLimitError, HygieneTimeBudgetExceeded, BackgroundWindowClosed):
        raise
    except RuntimeError as exc:
        if errors is None:
            raise
        errors.append(str(exc))
        print(f" ❌ {exc}", flush=True)
        return []  # no partial page may be interpreted as zero delivery


def change_entity_status(entity_id, new_status, updated_time=None):
    global _hygiene_status_calls
    check_execution_budget()
    if _hygiene_status_calls >= HYGIENE_MAX_STATUS_CALLS:
        raise HygieneTimeBudgetExceeded("Досягнуто обмеження кількості status-запитів за запуск")
    _hygiene_status_calls += 1
    try:
        return client.set_status(entity_id, new_status)
    except MetaAPIError as exc:
        if exc.code == 100 and exc.subcode == 2446289:
            record_rejection(entity_id, updated_time, exc.subcode)
            print(f" ⚠️ Creative недоступний: оголошення {entity_id} у карантині на {HYGIENE_REJECTION_RETRY_DAYS} днів.", flush=True)
            return False
        raise


def parse_iso_time(time_str):
    try:
        return datetime.strptime(time_str, "%Y-%m-%dT%H:%M:%S%z")
    except Exception:
        return None


def get_leads(actions_list):
    for action in actions_list:
        if action.get('action_type') in ['offsite_conversion.fb_pixel_lead', 'lead']:
            return int(float(action.get('value', 0)))
    return 0


def _record_check(key, enabled):
    global _hygiene_rejections_dirty
    _listing_checks[key] = {
        'enabled': enabled,
        'expires': (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
    }
    _hygiene_rejections_dirty = True


def _check_result(key):
    record = _listing_checks.get(key)
    if isinstance(record, dict) and isinstance(record.get('enabled'), bool):
        try:
            if datetime.fromisoformat(record['expires']) > datetime.now(timezone.utc):
                return record['enabled']
        except (KeyError, TypeError, ValueError):
            pass
    return None


def _active_states(rows):
    return {r['id']: r.get('effective_status') for r in rows if r.get('status') == 'ACTIVE'}


def inventory(acc_id, edge, fields, errors):
    """Use a smaller list only after exact per-account validation against the full edge."""
    endpoint = f'https://graph.facebook.com/{API_VER}/act_{acc_id}/{edge}'
    context = f'{edge} account {acc_id}'
    params = {'fields': fields, 'limit': PAGE_SIZE}
    states = _LIST_STATES[edge]
    selection = {'effective_status': json.dumps(states)}
    key = f'{API_VER}:{acc_id}:{edge}:1'
    mode = _check_result(key) if os.getenv('FB_HYGIENE_FILTER') != '0' else False
    if mode:
        try:
            rows = fetch_data(endpoint, {**params, **selection}, None, context)
        except MetaAPIError as exc:
            if exc.code != 100 and exc.status != 414:
                raise
        else:
            if rows and all(r.get('status') and r.get('effective_status') in states for r in rows):
                print(f'HYGIENE_FILTER {context} mode=filtered rows={len(rows)}', flush=True)
                return rows, True
        # Recheck empty, ignored and rejected filters using a fresh full list.
        _record_check(key, False)
        print(f'::warning::HYGIENE_FILTER {context} fallback=full', flush=True)

    before = client.pages[acc_id][edge]
    rows = fetch_data(endpoint, params, errors, context)
    pages = client.pages[acc_id][edge] - before
    print(f'HYGIENE_FILTER {context} mode=full pages={pages} rows={len(rows)}', flush=True)
    if mode is not None or pages < 2 or errors:
        return rows, False
    expected = _active_states(rows)
    possible = [r for r in rows if r.get('effective_status') in states]
    if not expected or len(possible) > (pages - 1) * PAGE_SIZE:
        return rows, False
    if _active_states(possible) != expected:
        _record_check(key, False)
        print(f'::warning::HYGIENE_FILTER {context} excluded active objects', flush=True)
        return rows, False
    # This optional comparison must leave room for the required reports and writes.
    prior = client.calls[acc_id]['GET ' + edge]

    def check_page(done):
        if done >= pages - 1 or client.calls[acc_id]['GET ' + edge] - prior >= pages - 1:
            raise PageBudgetReached()
        now = time.monotonic()
        if (max(client.peaks[acc_id].values(), default=0) >= 75
                or (client.deadline is not None and client.deadline - now < 90)
                or now - _hygiene_started_monotonic > HYGIENE_TIME_BUDGET_SECONDS - 90):
            raise ProbeDeferred()

    probe = {**params, **selection, 'fields': 'id,status,effective_status'}
    try:
        sample = client.read(endpoint, probe, context + ' check', check_page=check_page)
        matched = (client.calls[acc_id]['GET ' + edge] - prior < pages
                   and _active_states(sample) == expected
                   and all(r.get('status') and r.get('effective_status') in states for r in sample))
    except (MetaRateLimitError, BackgroundWindowClosed, HygieneTimeBudgetExceeded):
        raise
    except ProbeDeferred:
        print(f'HYGIENE_FILTER {context} check deferred for Manager', flush=True)
        return rows, False
    except PageBudgetReached:
        matched = False
    except MetaAPIError as exc:
        if exc.code != 100 and exc.status != 414:
            print(f'::warning::HYGIENE_FILTER {context} check deferred', flush=True)
            return rows, False
        matched = False
    except RuntimeError:
        print(f'::warning::HYGIENE_FILTER {context} incomplete check', flush=True)
        return rows, False
    _record_check(key, matched)
    probes = client.calls[acc_id]['GET ' + edge] - prior
    print(f'HYGIENE_FILTER {context} mode=verify active={len(expected)} matched={matched} '
          f'full_pages={pages} probe_gets={probes}', flush=True)
    # On the first run decisions always use the original complete list.
    return rows, False


def process_hygiene_logic(acc_id, events, errors):
    attempted = set()

    def pause(entity_id, *args):
        # A second rule can target the same group. Never replay a timed-out write.
        if entity_id in attempted:
            return False
        attempted.add(entity_id)
        try:
            return change_entity_status(entity_id, 'PAUSED', *args)
        except (MetaRateLimitError, HygieneTimeBudgetExceeded, BackgroundWindowClosed):
            raise
        except RuntimeError as exc:
            errors.append(f'{entity_id}: {exc}')
            print(f' ❌ {entity_id}: {exc}', flush=True)
            return False

    client.account = acc_id
    now_utc = datetime.now(timezone.utc)
    min_age_seconds = HYGIENE_MIN_AGE_DAYS * 24 * 60 * 60
    date_preset = f"last_{HYGIENE_NO_IMPRESSIONS_DAYS}d"
    currency = ACCOUNTS[acc_id]
    rate = currency_rate(currency)
    sym = currency_symbol(currency)

    # LOW DELIVERY: два повні попередні календарні дні за Europe/Warsaw.
    today_poland = datetime.now(POLAND_TZ).date()
    low_since = today_poland - timedelta(days=HYGIENE_LOW_DELIVERY_DAYS)
    low_until = today_poland - timedelta(days=1)
    low_range = json.dumps({
        'since': low_since.isoformat(),
        'until': low_until.isoformat(),
    })

    # 1. Адсети: власний status ACTIVE, старші за 3 дні, 0 показів за last_7d.
    raw_adsets, narrowed = inventory(
        acc_id, 'adsets',
        'id,name,status,effective_status,created_time,start_time,campaign_id,campaign{name}', errors,
    )

    adset_meta = {}
    active_adsets = {}
    for adset in raw_adsets:
        meta = {
            'name': adset.get('name', ''),
            'campaign_id': adset.get('campaign_id', ''),
            'campaign_name': adset.get('campaign', {}).get('name', ''),
        }
        adset_meta[adset['id']] = meta

        if adset.get('status') != 'ACTIVE' or not adset.get('created_time'):
            continue
        created = parse_iso_time(adset['created_time'])
        if created and (now_utc - created).total_seconds() > min_age_seconds:
            active_adsets[adset['id']] = meta

    if active_adsets:
        insight_errors_before = len(errors)
        insights = fetch_data(
            f"https://graph.facebook.com/{API_VER}/act_{acc_id}/insights",
            {
                'level': 'adset',
                'fields': 'adset_id,impressions',
                'date_preset': date_preset,
                'limit': PAGE_SIZE,
            },
            errors,
            f"adset insights {date_preset} account {acc_id}",
        )

        if len(errors) > insight_errors_before:
            print(
                f"   🛡️ Hygiene fail-closed: AdSet-паузи для акаунта {acc_id} пропущено — "
                f"статистику {date_preset} не підтверджено.",
                flush=True,
            )
        else:
            with_impressions = {
                row.get('adset_id') for row in insights if int(row.get('impressions', 0)) > 0
            }

            for adset_id, meta in active_adsets.items():
                if adset_id not in with_impressions and pause(adset_id):
                    print(f"   🧹 Гігієна: Вимкнено неактивну групу [{meta['name']}] | ID: {adset_id}", flush=True)
                    events.append(
                        f"🧹 <b>Групу вимкнено</b>: {esc(meta['name'])}\n"
                        f"   Campaign: {esc(meta['campaign_name'] or '—')}\n"
                        f"   CID: <code>{esc(meta['campaign_id'] or '—')}</code> | AID: <code>{adset_id}</code>"
                    )

    # 1.5. LOW DELIVERY
    # Група мала два повні попередні дні для роботи, але не набрала delivery:
    # 0 лідів і Spend < 0.40 × BE -> PAUSED.
    #
    # Для цього правила вимагаємо effective_status == ACTIVE, щоб PAUSED кампанія
    # не виглядала як low delivery лише через те, що вона вимкнена.
    low_candidates = {}
    for adset in raw_adsets:
        aid = adset.get('id')
        if (
            not aid
            or aid in attempted
            or adset.get('status') != 'ACTIVE'
            or adset.get('effective_status') != 'ACTIVE'
        ):
            continue

        started = parse_iso_time(adset.get('start_time') or adset.get('created_time'))
        if not started:
            continue

        # Група повинна існувати не пізніше початку двохденного вікна.
        if started.astimezone(POLAND_TZ).date() > low_since:
            continue

        parsed = parse_campaign_name(adset.get('campaign', {}).get('name', ''))
        category = parsed.get('category')
        if category not in OFFERS:
            continue

        low_candidates[aid] = {
            'name': adset.get('name', ''),
            'campaign_id': adset.get('campaign_id', ''),
            'campaign_name': adset.get('campaign', {}).get('name', ''),
            'be': OFFERS[category] * rate,
            'spend': 0.0,
            'leads': 0,
        }

    if low_candidates:
        insight_errors_before = len(errors)
        low_insights = fetch_data(
            f"https://graph.facebook.com/{API_VER}/act_{acc_id}/insights",
            {
                'level': 'adset',
                'fields': 'adset_id,spend,actions',
                'time_range': low_range,
                'action_attribution_windows': json.dumps(ATTRIBUTION_WINDOW),
                'limit': PAGE_SIZE,
            },
            errors,
            f"low delivery insights {low_since.isoformat()}–{low_until.isoformat()} account {acc_id}",
        )

        if len(errors) > insight_errors_before:
            print(
                f"   🛡️ Hygiene fail-closed: LOW DELIVERY для акаунта {acc_id} пропущено — статистику не підтверджено.",
                flush=True,
            )
        else:
            for row in low_insights:
                aid = row.get('adset_id')
                if aid in low_candidates:
                    low_candidates[aid]['spend'] = float(row.get('spend', 0))
                    low_candidates[aid]['leads'] = get_leads(row.get('actions', []))

            for aid, meta in low_candidates.items():
                limit = meta['be'] * HYGIENE_LOW_DELIVERY_FACTOR
                if meta['leads'] == 0 and meta['spend'] < limit:
                    if pause(aid):
                        print(
                            f"   🐢 LOW DELIVERY: Вимкнено групу [{meta['name']}] | "
                            f"Spend {meta['spend']:.2f}{sym} < {limit:.2f}{sym} | ID: {aid}",
                            flush=True,
                        )
                        events.append(
                            f"🐢 <b>LOW DELIVERY — групу вимкнено</b>: {esc(meta['name'])}\n"
                            f"   Campaign: {esc(meta['campaign_name'] or '—')}\n"
                            f"   CID: <code>{esc(meta['campaign_id'] or '—')}</code> | AID: <code>{aid}</code>\n"
                            f"   {low_since.isoformat()}–{low_until.isoformat()}: 0 лідів • "
                            f"Spend {meta['spend']:.2f}{sym} < {limit:.2f}{sym} ({HYGIENE_LOW_DELIVERY_FACTOR:.2f}×BE)"
                        )

    # 2. Оголошення: власний status ACTIVE, старші за 3 дні, 0 показів за last_7d.
    fields = 'id,name,status,effective_status,created_time,updated_time,adset_id'
    if narrowed:
        # An active ad may still need the name of a paused group for its notification.
        fields += ',adset{name},campaign{id,name}'
    raw_ads, _ = inventory(acc_id, 'ads', fields, errors)

    active_ads = {}
    skipped_creatives = 0
    for ad in raw_ads:
        if ad.get('status') != 'ACTIVE' or not ad.get('created_time'):
            continue
        created = parse_iso_time(ad['created_time'])
        if created and (now_utc - created).total_seconds() > min_age_seconds:
            if cached_rejection(ad['id'], ad.get('updated_time')):
                skipped_creatives += 1
                continue
            aid = ad.get('adset_id')
            if narrowed and aid and aid not in adset_meta:
                campaign = ad.get('campaign') or {}
                adset_meta[aid] = {
                    'name': (ad.get('adset') or {}).get('name', ''),
                    'campaign_id': campaign.get('id', ''),
                    'campaign_name': campaign.get('name', ''),
                }
            active_ads[ad['id']] = {
                'name': ad.get('name', ''),
                'adset_id': ad.get('adset_id', ''),
                'updated_time': ad.get('updated_time'),
            }

    if skipped_creatives:
        print(f"🛡️ Пропущено {skipped_creatives} оголошень з відомою помилкою creative.", flush=True)
    if active_ads:
        insight_errors_before = len(errors)
        insights = fetch_data(
            f"https://graph.facebook.com/{API_VER}/act_{acc_id}/insights",
            {
                'level': 'ad',
                'fields': 'ad_id,impressions',
                'date_preset': date_preset,
                'limit': PAGE_SIZE,
            },
            errors,
            f"ad insights {date_preset} account {acc_id}",
        )

        if len(errors) > insight_errors_before:
            print(
                f"   🛡️ Hygiene fail-closed: Ad-паузи для акаунта {acc_id} пропущено — "
                f"статистику {date_preset} не підтверджено.",
                flush=True,
            )
        else:
            with_impressions = {
                row.get('ad_id') for row in insights if int(row.get('impressions', 0)) > 0
            }

            for ad_id, meta in active_ads.items():
                check_execution_budget()
                if ad_id in with_impressions:
                    continue
                if pause(ad_id, meta.get('updated_time')):
                    parent = adset_meta.get(meta['adset_id'], {})
                    print(f"   🧹 Гігієна: Вимкнено неактивне оголошення [{meta['name']}] | ID: {ad_id}", flush=True)
                    events.append(
                        f"🧹 <b>Оголошення вимкнено</b>: {esc(meta['name'])}\n"
                        f"   Group: {esc(parent.get('name', '—'))}\n"
                        f"   Campaign: {esc(parent.get('campaign_name', '—'))}\n"
                        f"   CID: <code>{esc(parent.get('campaign_id', '—'))}</code> | AID: <code>{esc(meta['adset_id'] or '—')}</code>"
                    )


def main():
    if not ACCESS_TOKEN:
        raise RuntimeError('FB_ACCESS_TOKEN не знайдено в змінних середовища')

    run = RuleRun('fb_hygiene', client, ACCOUNTS)
    global _hygiene_started_monotonic, _hygiene_status_calls
    _hygiene_started_monotonic = time.monotonic()
    _hygiene_status_calls = 0
    load_rejections()

    now_poland = datetime.now(POLAND_TZ)
    print(f"🧹 [FB Ads Hygiene Start] {now_poland.strftime('%Y-%m-%d %H:%M:%S')} (Poland Time)", flush=True)

    all_events = []
    all_errors = []

    for acc_id, currency in ACCOUNTS.items():
        if not run.allow(acc_id):
            continue
        print(f"\n📊 Акаунт: {acc_id} ({currency})", flush=True)
        acc_events = []
        acc_errors = []
        try:
            process_hygiene_logic(acc_id, acc_events, acc_errors)
            if not acc_errors:
                run.results[acc_id] = 'complete'
        except MetaRateLimitError as e:
            run.limit(acc_id, e)
            all_errors.append(f"Акаунт {acc_id} ({currency}): {esc(e)}")
        except (HygieneTimeBudgetExceeded, BackgroundWindowClosed) as e:
            all_errors.append(f"Акаунт {acc_id} ({currency}): {esc(e)}")
            print(f"⏱️ Hygiene зупинив операції безпечно: {e}", flush=True)
            break
        except Exception as e:
            err_msg = f"Акаунт {acc_id} ({currency}): {esc(e)}"
            print(f" ❌ Помилка під час обробки гігієни акаунта {acc_id}: {e}", flush=True)
            all_errors.append(err_msg)
        finally:
            all_events.extend(f"Акаунт {acc_id} ({currency}): {e}" for e in acc_events)
            all_errors.extend(f"Акаунт {acc_id} ({currency}): {esc(e)}" for e in acc_errors)

    try:
        save_rejections()
    except Exception as e:
        all_errors.append(f"Не вдалося зберегти кеш Hygiene: {esc(e)}")
        print(f"⚠️ Помилка збереження кешу Hygiene: {e}", flush=True)

    run.finish()
    time_str = now_poland.strftime('%Y-%m-%d %H:%M')
    if all_errors:
        header = f"⚠️ <b>FB Hygiene: помилки</b> ({time_str})"
        send_telegram_lines(header, all_errors + all_events)
    elif all_events:
        header = f"🧹 <b>FB Hygiene: очищено</b> ({time_str})"
        send_telegram_lines(header, all_events)
    elif not run.blocked:
        send_telegram(f"✅ FB Hygiene живий, чистити не було чого ({time_str})")


if __name__ == '__main__':
    try:
        main()
    finally:
        client.report()
