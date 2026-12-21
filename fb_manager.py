import os
import urllib.request
import urllib.parse
import json
import html
from datetime import datetime, timedelta

from fb_api_guard import MetaRateLimitError, RuleRun
from fb_meta import MetaClient, PAGE_SIZE, activity, by_adsets
from fb_config import (
    ACCOUNTS,
    OFFERS,
    API_VER,
    POLAND_TZ,
    ATTRIBUTION_WINDOW,
    MANAGER_NO_LEAD_FACTOR,
    MANAGER_HIGH_SPEND_FACTOR,
    MANAGER_TARGET_CPL_FACTOR,
    MANAGER_TWO_DAY_RULE_START_HOUR,
    MANAGER_HEARTBEAT_HOUR,
    MANAGER_HEARTBEAT_MINUTE_MAX,
    currency_rate,
    currency_symbol,
    parse_campaign_name,
)

ACCESS_TOKEN = os.environ.get('FB_ACCESS_TOKEN')
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID')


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


client = MetaClient(ACCESS_TOKEN)


def fetch_data(endpoint, params, context=""):
    return client.read(endpoint, params, context)


def get_leads(actions_list):
    for action in actions_list:
        if action.get('action_type') in ['offsite_conversion.fb_pixel_lead', 'lead']:
            return int(float(action.get('value', 0)))
    return 0


def change_entity_status(entity_id, new_status):
    return client.set_status(entity_id, new_status)


def process_offers_logic(acc_id, currency, events):
    """
    Manager працює лише з адсетами, у яких є релевантна активність сьогодні/вчора.
    Це прибирає шум від старих кампаній і не генерує UNKNOWN-попередження для архівного сміття.
    """
    rate = currency_rate(currency)
    sym = currency_symbol(currency)

    client.account = acc_id
    now_poland = datetime.now(POLAND_TZ)
    today = now_poland.date()
    base = f"https://graph.facebook.com/{API_VER}/act_{acc_id}"
    common = {
        'level': 'adset',
        'fields': 'adset_id,spend,actions,impressions',
        'action_attribution_windows': json.dumps(ATTRIBUTION_WINDOW),
        'limit': PAGE_SIZE,
    }
    # Keep both original windows, including the activity/UNKNOWN check before 10:00.
    today_stats = activity(fetch_data(
        base + '/insights', {**common, 'date_preset': 'today'},
        f"today insights account {acc_id}"), get_leads)
    period = {'since': (today - timedelta(days=1)).isoformat(), 'until': today.isoformat()}
    two_days = activity(fetch_data(
        base + '/insights', {**common, 'time_range': json.dumps(period)},
        f"today+yesterday insights account {acc_id}"), get_leads)

    adsets = by_adsets(fetch_data, base + '/adsets',
                       'id,name,status,effective_status,campaign_id,campaign{name}',
                       today_stats.keys() | two_days.keys(), f"adsets account {acc_id}")
    if datetime.now(POLAND_TZ).date() != today:
        raise RuntimeError('Змінилася дата під час збору статистики. Зміни скасовано.')
    zero = {'s': 0.0, 'l': 0, 'i': 0}
    raw_candidates = {}
    for adset in adsets:
        if adset.get('effective_status', adset.get('status')) not in ('ACTIVE', 'PAUSED'):
            continue
        aid = adset['id']
        if not adset.get('status'):
            raise RuntimeError(f'Немає статусу групи {aid}')
        raw_candidates[aid] = {
            'name': adset.get('name', ''),
            'status': adset['status'],
            'campaign_id': adset.get('campaign_id', ''),
            'campaign_name': adset.get('campaign', {}).get('name', ''),
            'today': today_stats.get(aid, zero),
            'last_2d': two_days.get(aid, zero),
        }

    unknown_campaigns = set()

    for aid, raw in raw_candidates.items():
        s_today = raw['today']['s']
        l_today = raw['today']['l']
        i_today = raw['today']['i']
        s_2d = raw['last_2d']['s']
        l_2d = raw['last_2d']['l']
        i_2d = raw['last_2d']['i']

        # Якщо за сьогодні+вчора немає ані показів, ані витрат, ані лідів — Manager цю групу не потребує.
        has_relevant_activity = any((i_today > 0, s_today > 0, l_today > 0, i_2d > 0, s_2d > 0, l_2d > 0))
        if not has_relevant_activity:
            continue

        parsed = parse_campaign_name(raw['campaign_name'])
        if not parsed['valid']:
            warning_key = raw['campaign_id'] or raw['campaign_name']
            if warning_key not in unknown_campaigns:
                unknown_campaigns.add(warning_key)
                events.append(
                    f"⚠️ <b>UNKNOWN CAMPAIGN FORMAT</b>\n"
                    f"   Campaign: {esc(raw['campaign_name'] or '—')}\n"
                    f"   CID: <code>{esc(raw['campaign_id'] or '—')}</code>\n"
                    f"   ↳ {esc(parsed['reason'])}; є активність за сьогодні/вчора, але автоматика кампанію пропустила"
                )
            continue

        tag = parsed['category']
        base_cpl = OFFERS[tag]
        target_cpl = base_cpl * rate * MANAGER_TARGET_CPL_FACTOR
        limit_no_leads = base_cpl * rate * MANAGER_NO_LEAD_FACTOR
        limit_high_cpl = base_cpl * rate * MANAGER_HIGH_SPEND_FACTOR
        cpl_today = s_today / l_today if l_today > 0 else 0.0

        action = None
        reason = ''

        if s_today > limit_no_leads and l_today == 0:
            action = 'PAUSED'
            reason = f"Швидкий стоп без лідів (TODAY): Витрати {s_today:.2f}{sym} > {limit_no_leads:.2f}{sym}"
        elif s_today > limit_high_cpl and l_today >= 1 and cpl_today > target_cpl:
            action = 'PAUSED'
            reason = f"Збитковий CPL (TODAY): CPL {cpl_today:.2f}{sym} > {target_cpl:.2f}{sym}"
        elif now_poland.hour >= MANAGER_TWO_DAY_RULE_START_HOUR and s_2d > limit_no_leads and l_2d == 0:
            action = 'PAUSED'
            reason = f"Стоп без лідів (2 DAYS): Витрати {s_2d:.2f}{sym} > {limit_no_leads:.2f}{sym}"

        if not action and l_today >= 1 and cpl_today < target_cpl:
            action = 'ACTIVE'
            reason = f"Доліт ліда (TODAY): CPL {cpl_today:.2f}{sym} < {target_cpl:.2f}{sym}"

        if action and action != raw['status']:
            icon = '🔴' if action == 'PAUSED' else '🟢'
            act_word = 'Вимкнено' if action == 'PAUSED' else 'Увімкнено'
            if change_entity_status(aid, action):
                print(f"   {icon} {act_word} група: [{tag.upper()}] {raw['name']} (ID: {aid})", flush=True)
                print(f"      ↳ Причина: {reason}", flush=True)
                events.append(
                    f"{icon} <b>{act_word}</b>: [{esc(tag.upper())}] {esc(raw['name'])}\n"
                    f"   Campaign: {esc(raw['campaign_name'])}\n"
                    f"   CID: <code>{esc(raw['campaign_id'])}</code> | AID: <code>{aid}</code>\n"
                    f"   ↳ {esc(reason)}"
                )


def main():
    if not ACCESS_TOKEN:
        raise RuntimeError('FB_ACCESS_TOKEN не знайдено в змінних середовища')

    run = RuleRun('fb_manager', client, ACCOUNTS)
    now_poland = datetime.now(POLAND_TZ)
    is_heartbeat_window = (
        now_poland.hour == MANAGER_HEARTBEAT_HOUR
        and now_poland.minute < MANAGER_HEARTBEAT_MINUTE_MAX
    )

    print(f"🚀 [FB Manager Monitoring] {now_poland.strftime('%Y-%m-%d %H:%M:%S')} (Poland Time)", flush=True)

    all_events = []
    all_errors = []

    for acc_id, currency in ACCOUNTS.items():
        if not run.allow(acc_id):
            continue
        print(f"\n📊 Акаунт: {acc_id} ({currency})", flush=True)
        acc_events = []
        try:
            process_offers_logic(acc_id, currency, acc_events)
            run.results[acc_id] = 'complete'
        except MetaRateLimitError as e:
            run.limit(acc_id, e)
            all_errors.append(f"Акаунт {acc_id} ({currency}): {esc(e)}")
        except Exception as e:
            err_msg = f"Акаунт {acc_id} ({currency}): {esc(e)}"
            print(f" ❌ Помилка під час обробки акаунта {acc_id}: {e}", flush=True)
            all_errors.append(err_msg)

        all_events.extend(f"Акаунт {acc_id} ({currency}):\n{e}" for e in acc_events)

    run.finish()
    time_str = now_poland.strftime('%Y-%m-%d %H:%M')
    if all_errors:
        header = f"⚠️ <b>FB Manager: помилки</b> ({time_str})"
        send_telegram_lines(header, all_errors + all_events)
    elif all_events:
        header = f"🔔 <b>FB Manager: зміни</b> ({time_str})"
        send_telegram_lines(header, all_events)
    elif is_heartbeat_window and not run.blocked:
        send_telegram(f"✅ FB Manager живий, змін не було ({time_str})")


if __name__ == '__main__':
    try:
        main()
    finally:
        client.report()
