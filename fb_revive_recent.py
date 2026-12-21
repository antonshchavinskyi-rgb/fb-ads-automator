import os
import urllib.request
import urllib.parse
import json
import html
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from fb_api_guard import MetaRateLimitError, RuleRun
from fb_meta import BackgroundWindowClosed, MetaClient, PAGE_SIZE, activity, by_adsets
from fb_config import (
    ACCOUNTS,
    BE_PLN,
    API_VER,
    POLAND_TZ,
    ATTRIBUTION_WINDOW,
    REVIVE_DRY_RUN,
    REVIVE_RECENT_TWO_PLUS_CPL_FACTOR,
    REVIVE_RECENT_ONE_CPL_FACTOR,
    threshold_pln,
    to_pln,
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
    """Надсилає один або кілька компактних повідомлень без ризику перевищити Telegram limit."""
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


def change_entity_status(entity_id, new_status, errors=None, context=""):
    try:
        return client.set_status(entity_id, new_status)
    except (MetaRateLimitError, BackgroundWindowClosed):
        raise
    except RuntimeError as exc:
        if errors is not None:
            errors.append(f"{context}: {exc}")
        print(f" ❌ {exc}", flush=True)
        return False


def build_time_ranges(now_poland):
    """Два повні попередні календарні дні за Europe/Warsaw."""
    today = now_poland.date()
    since = today - timedelta(days=2)
    until = today - timedelta(days=1)
    return {
        'recent': json.dumps({'since': since.isoformat(), 'until': until.isoformat()}),
        'recent_label': f"{since.isoformat()}–{until.isoformat()}",
    }


def get_account_state(acc_id, currency, time_ranges, errors, warnings):
    """
    RECENT 2D бере лише PAUSED-групи в ACTIVE кампаніях з активністю за два
    повні попередні дні. Старі кампанії без активності не перевіряються,
    тому не створюють UNKNOWN CAMPAIGN FORMAT шум.
    """
    client.account = acc_id
    base = f"https://graph.facebook.com/{API_VER}/act_{acc_id}"
    stats = activity(fetch_data(
        base + '/insights',
        {
            'level': 'adset',
            'fields': 'adset_id,spend,actions,impressions',
            'time_range': time_ranges['recent'],
            'action_attribution_windows': json.dumps(ATTRIBUTION_WINDOW),
            'limit': PAGE_SIZE,
        },
        f"recent insights account {acc_id}"), get_leads)

    adsets = by_adsets(fetch_data, base + '/adsets',
                       'id,name,status,campaign_id,campaign{name,effective_status}',
                       stats.keys(), f"adsets account {acc_id}")
    raw_candidates = {}
    for adset in adsets:
        if adset.get('status') != 'PAUSED':
            continue
        campaign = adset.get('campaign') or {}
        if not campaign.get('effective_status'):
            raise RuntimeError('Немає підтвердженого статусу кампанії.')
        if campaign['effective_status'] != 'ACTIVE':
            continue
        aid = adset['id']
        raw_candidates[aid] = {
            'adset_name': adset.get('name', ''),
            'campaign_id': adset['campaign_id'],
            'campaign_name': campaign.get('name', ''),
            'recent_spend': stats[aid]['s'],
            'recent_leads': stats[aid]['l'],
            'recent_impressions': stats[aid]['i'],
        }

    candidates = {}
    unknown_campaigns = set()

    for aid, raw in raw_candidates.items():
        recent_relevant = any((
            raw['recent_impressions'] > 0,
            raw['recent_spend'] > 0,
            raw['recent_leads'] > 0,
        ))
        if not recent_relevant:
            continue

        parsed = parse_campaign_name(raw['campaign_name'])
        if not parsed['valid']:
            warning_key = raw['campaign_id'] or raw['campaign_name']
            if warning_key not in unknown_campaigns:
                unknown_campaigns.add(warning_key)
                relevant_reason = ['є активність у Recent-вікні']
                warnings.append(
                    f"⚠️ <b>UNKNOWN CAMPAIGN FORMAT</b>\n"
                    f"   Campaign: {esc(raw['campaign_name'] or '—')}\n"
                    f"   CID: <code>{esc(raw['campaign_id'] or '—')}</code>\n"
                    f"   ↳ {esc(parsed['reason'])}; {esc(' / '.join(relevant_reason))}; Revive кампанію пропустив"
                )
            continue

        category = parsed['category']
        candidates[aid] = {
            'account_id': acc_id,
            'account_currency': currency,
            'currency': 'PLN',
            'adset_id': aid,
            'adset_name': raw['adset_name'],
            'campaign_id': raw['campaign_id'],
            'campaign_name': raw['campaign_name'],
            'offer_id': parsed['offer_id'],
            'category': category,
            'is_catalog': parsed['is_catalog'],
            'be': BE_PLN[category],
            'recent_spend': to_pln(raw['recent_spend'], currency),
            'recent_leads': raw['recent_leads'],
            'recent_impressions': raw['recent_impressions'],
        }

    qualified = [aid for aid, row in candidates.items() if qualifies_recent(row)[0]]
    ads_by_adset = defaultdict(list)
    for ad in by_adsets(fetch_data, base + '/ads', 'id,status,adset_id',
                        qualified, f"ads account {acc_id}"):
        if not ad.get('status'):
            raise RuntimeError('Немає підтвердженого статусу оголошення.')
        ads_by_adset[ad['adset_id']].append(ad)

    return candidates, ads_by_adset


def qualifies_recent(candidate):
    leads = candidate['recent_leads']
    spend = candidate['recent_spend']
    be = candidate['be']

    if leads <= 0:
        return False, 0.0

    cpl = Decimal(str(spend)) / leads
    if leads >= 2:
        return cpl <= threshold_pln(be, REVIVE_RECENT_TWO_PLUS_CPL_FACTOR), cpl
    if leads == 1:
        return cpl <= threshold_pln(be, REVIVE_RECENT_ONE_CPL_FACTOR), cpl
    return False, cpl



def activate_candidate(candidate, ads_by_adset, errors, dry_run=False):
    aid = candidate['adset_id']
    paused_ads = [ad for ad in ads_by_adset.get(aid, []) if ad.get('status') == 'PAUSED']

    if dry_run:
        print(
            f"   🧪 DRY RUN: would activate adset {aid} + {len(paused_ads)} paused ad(s)",
            flush=True,
        )
        return True, len(paused_ads)

    if not change_entity_status(aid, 'ACTIVE', errors, f"adset {aid}"):
        return False, 0

    activated_ads = 0
    for ad in paused_ads:
        if change_entity_status(ad['id'], 'ACTIVE', errors, f"ad {ad['id']} / adset {aid}"):
            activated_ads += 1

    return True, activated_ads


def main():
    if not ACCESS_TOKEN:
        raise RuntimeError('FB_ACCESS_TOKEN не знайдено в змінних середовища')

    run = RuleRun('fb_revive_recent', client, ACCOUNTS)
    now_poland = datetime.now(POLAND_TZ)
    time_ranges = build_time_ranges(now_poland)
    mode_label = 'DRY RUN' if REVIVE_DRY_RUN else 'LIVE'
    print(f"🌅 [FB Revive RECENT 2D / {mode_label}] {now_poland.strftime('%Y-%m-%d %H:%M:%S')} (Poland Time)", flush=True)
    print(f"   Recent: {time_ranges['recent_label']}", flush=True)

    errors = []
    warnings = []
    account_states = {}
    ads_maps = {}

    for acc_id, currency in ACCOUNTS.items():
        if not run.allow(acc_id):
            continue
        try:
            candidates, ads_by_adset = get_account_state(acc_id, currency, time_ranges, errors, warnings)
            account_states[acc_id] = candidates
            ads_maps[acc_id] = ads_by_adset
            print(f"📊 Акаунт {acc_id} ({currency}): paused candidates = {len(candidates)}", flush=True)
        except BackgroundWindowClosed as exc:
            errors.append(f"Акаунт {acc_id}: {exc}")
            break
        except MetaRateLimitError as e:
            run.limit(acc_id, e)
            errors.append(f"Акаунт {acc_id} ({currency}): {e}")
        except Exception as e:
            msg = f"Акаунт {acc_id} ({currency}): {e}"
            print(f" ❌ {msg}", flush=True)
            errors.append(msg)

    recent_events = []
    for acc_id, candidates in account_states.items():
        if not run.allow(acc_id):
            continue
        before = len(errors)
        for candidate in candidates.values():
            qualifies, cpl = qualifies_recent(candidate)
            if not qualifies:
                continue
            candidate['recent_cpl'] = cpl
            try:
                ok, activated_ads = activate_candidate(
                    candidate, ads_maps[acc_id], errors, dry_run=REVIVE_DRY_RUN
                )
            except BackgroundWindowClosed as exc:
                errors.append(f"Акаунт {acc_id}: {exc}")
                break
            except MetaRateLimitError as exc:
                run.limit(acc_id, exc)
                errors.append(f"Акаунт {acc_id}: {exc}")
                break
            if not ok:
                continue
            sym = currency_symbol(candidate['currency'])
            recent_events.append(
                f"{'🧪' if REVIVE_DRY_RUN else '🟢'} <b>{'DRY RUN • ' if REVIVE_DRY_RUN else ''}RECENT 2D</b> [{esc(candidate['category'].upper())}] {esc(candidate['adset_name'])}\n"
                f"   Rule: <b>2 повні попередні дні</b> • {esc(time_ranges['recent_label'])}\n"
                f"   Account: <code>{candidate['account_id']}</code>\n"
                f"   Campaign: {esc(candidate['campaign_name'])}\n"
                f"   Campaign ID: <code>{candidate['campaign_id']}</code> | Adset ID: <code>{candidate['adset_id']}</code>\n"
                f"   {candidate['recent_leads']} лідів • CPL {candidate['recent_cpl']:.2f}{sym} • BE {candidate['be']:.2f}{sym}"
                + (f" • ads +{activated_ads}" if activated_ads else "")
            )
        if len(errors) == before:
            run.results[acc_id] = 'complete'

    run.finish()
    if run.blocked and not errors:
        warnings.append('Частину перевірок пропущено через паузу Meta API.')
    time_str = now_poland.strftime('%Y-%m-%d %H:%M')
    summary = (
        f"🌅 <b>FB Revive RECENT 2D — {'DRY RUN' if REVIVE_DRY_RUN else 'LIVE'}</b> ({time_str})\n"
        f"Restarted: <b>{len(recent_events)}</b> ({esc(time_ranges['recent_label'])})\n"
        f"Warnings: <b>{len(warnings)}</b> | Errors: <b>{len(errors)}</b>"
    )
    if REVIVE_DRY_RUN:
        summary += "\n🧪 <b>Жоден статус у Meta не змінено.</b>"

    lines = []
    lines.extend(recent_events)
    lines.extend(warnings)

    if errors:
        lines.append("⚠️ <b>Помилки</b>\n" + "\n".join(esc(e) for e in errors[:10]))

    send_telegram_lines(summary, lines)

    print(f"✅ RECENT 2D завершено ({mode_label}). Restarted={len(recent_events)}, Warnings={len(warnings)}, Errors={len(errors)}", flush=True)


if __name__ == '__main__':
    try:
        main()
    finally:
        client.report()
