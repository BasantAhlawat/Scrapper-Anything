"""Enrich a CSV of websites with Store Leads data, one dashboard search per domain.

Uses your own logged-in Chrome (started with --remote-debugging-port=9222). For each
row it types the domain into the Store Leads dashboard search box and reads the JSON
the dashboard itself loads for that search; it never calls the API directly.
From the repository root:
  python -m scrapers.storeleads.domain_enricher --input scrapers/shopiscout/output/shopiscout_us_first_1000_pages_20261029.csv
Each search counts against your Store Leads plan's search quota. When the quota is
exhausted the run stops with all finished rows saved; continue later with --resume.
"""

import argparse
import csv
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, urlsplit

from playwright.sync_api import Error, sync_playwright

from scrapers.common import spreadsheet_value


DASHBOARD_URL = 'https://storeleads.app/dashboard/domains/fl=p%2Cds'
DOMAIN_COLUMNS = ['domain', 'website', 'website_url', 'url', 'site', 'store_url', 'homepage']
# Store Leads "identifiers" type codes, verified against live dashboard responses.
CONTACT_TYPES = {1: 'twitter', 2: 'facebook', 3: 'instagram', 4: 'emails', 5: 'snapchat',
                 6: 'pinterest', 7: 'phones', 8: 'youtube', 9: 'linkedin', 10: 'tiktok'}
SL_FIELDS = [
    'sl_status', 'sl_domain', 'sl_merchant_name', 'sl_platform', 'sl_state', 'sl_rank',
    'sl_platform_rank', 'sl_country_code', 'sl_country', 'sl_city', 'sl_state_province',
    'sl_location', 'sl_region', 'sl_street_address', 'sl_postal_code', 'sl_language',
    'sl_currency', 'sl_created_at', 'sl_categories', 'sl_product_count',
    'sl_est_monthly_sales', 'sl_est_yearly_sales', 'sl_employees', 'sl_monthly_visits',
    'sl_monthly_page_views', 'sl_emails', 'sl_phones', 'sl_facebook', 'sl_instagram',
    'sl_twitter', 'sl_tiktok', 'sl_youtube', 'sl_pinterest', 'sl_linkedin', 'sl_snapchat',
    'sl_technologies', 'sl_technology_count', 'sl_features', 'sl_tags', 'sl_theme',
    'sl_shipping_carriers', 'sl_trustpilot_rating', 'sl_trustpilot_reviews',
    'sl_contact_page', 'sl_careers_page', 'sl_ios_app', 'sl_android_app', 'sl_ticker',
    'sl_title', 'sl_description', 'sl_keywords', 'sl_cluster_domains', 'sl_storeleads_id',
]


class QuotaExceeded(RuntimeError):
    pass


def normalize_domain(value):
    text = (value or '').strip().lower()
    if not text:
        return ''
    host = urlsplit(text if '://' in text else '//' + text).hostname or ''
    return host.removeprefix('www.').rstrip('.')


def pick_domain_column(fieldnames, requested):
    if requested:
        if requested not in fieldnames:
            raise ValueError(f'Column {requested!r} not in input. Columns: {", ".join(fieldnames)}')
        return requested
    lowered = {name.strip().lower(): name for name in fieldnames}
    for candidate in DOMAIN_COLUMNS:
        if candidate in lowered:
            return lowered[candidate]
    raise ValueError(f'Could not find a domain column; pass --domain-column. Columns: {", ".join(fieldnames)}')


def find_match(records, domain):
    for record in records:
        if domain in (normalize_domain(record.get('name')), normalize_domain(record.get('tld1'))):
            return record, 'matched'
    for record in records:
        others = (record.get('aliases') or []) + (record.get('cd') or [])
        if domain in {normalize_domain(name) for name in others}:
            return record, 'matched_alias'
    return None, 'not_found'


def joined(values):
    return '; '.join(str(value) for value in values if value not in (None, ''))


def flatten(record, platforms):
    contacts = {name: [] for name in CONTACT_TYPES.values()}
    for item in record.get('identifiers') or []:
        name = CONTACT_TYPES.get(item.get('type'))
        value = item.get('full_value') or item.get('value')
        if name and value and value not in contacts[name]:
            contacts[name].append(value)
    trustpilot = record.get('tprs') or {}
    theme = ' / '.join(value for value in (record.get('themeName'), record.get('themeVendor'))
                       if value and value != 'Unknown')
    platform = record.get('p')
    return {
        'sl_domain': record.get('name', ''),
        'sl_merchant_name': record.get('merchantName', ''),
        'sl_platform': platforms.get(str(platform), platform if platform is not None else ''),
        'sl_state': {1: 'Active'}.get(record.get('state'), record.get('state', '')),
        'sl_rank': record.get('rank', ''),
        'sl_platform_rank': record.get('prank', ''),
        'sl_country_code': record.get('countryCode', ''),
        'sl_country': record.get('cn', ''),
        'sl_city': record.get('city', ''),
        'sl_state_province': record.get('aal1', ''),
        'sl_location': record.get('loc', ''),
        'sl_region': record.get('sreg') or record.get('reg', ''),
        'sl_street_address': record.get('addr', ''),
        'sl_postal_code': record.get('zip', ''),
        'sl_language': record.get('langn') or record.get('lang', ''),
        'sl_currency': record.get('curr', ''),
        'sl_created_at': (record.get('createdAt') or '')[:10],
        'sl_categories': joined(record.get('cat') or []),
        'sl_product_count': record.get('pc', ''),
        'sl_est_monthly_sales': record.get('erf', ''),
        'sl_est_yearly_sales': record.get('eryf', ''),
        'sl_employees': record.get('emp', ''),
        'sl_monthly_visits': record.get('mvis', ''),
        'sl_monthly_page_views': record.get('mpv', ''),
        **{f'sl_{name}': joined(values) for name, values in contacts.items()},
        'sl_technologies': joined(tech.get('name') for tech in record.get('tech') or []),
        'sl_technology_count': record.get('techc', ''),
        'sl_features': joined(record.get('feat') or []),
        'sl_tags': joined(record.get('tags') or []),
        'sl_theme': theme,
        'sl_shipping_carriers': joined(record.get('shcs') or []),
        'sl_trustpilot_rating': trustpilot.get('avg_rating', ''),
        'sl_trustpilot_reviews': trustpilot.get('review_count', ''),
        'sl_contact_page': record.get('cpurl', ''),
        'sl_careers_page': record.get('curl', ''),
        'sl_ios_app': record.get('ios', ''),
        'sl_android_app': record.get('and', ''),
        'sl_ticker': record.get('tick', ''),
        'sl_title': record.get('t', ''),
        'sl_description': record.get('md', ''),
        'sl_keywords': record.get('mk', ''),
        'sl_cluster_domains': joined(record.get('cd') or []),
        'sl_storeleads_id': record.get('id', ''),
    }


def is_search_response(response, domain):
    if response.request.method != 'POST' or urlparse(response.url).path != '/json/auth/domains':
        return False
    try:
        return json.loads(response.request.post_data or '{}').get('q') == domain
    except ValueError:
        return False


def search(page, box, domain, timeout):
    with page.expect_response(lambda response: is_search_response(response, domain), timeout=timeout * 1000) as info:
        box.fill(domain)
        box.press('Enter')
    response = info.value
    if response.status == 402:
        raise QuotaExceeded('Store Leads reports the account search quota is exhausted (HTTP 402).')
    if response.status != 200:
        raise RuntimeError(f'Store Leads search for {domain} returned HTTP {response.status}; stopping safely.')
    return response.json().get('domains') or []


def load_platforms(response, platforms):
    if urlparse(response.url).path == '/json/auth/domains/platforms' and response.status == 200:
        try:
            terms = response.json()['facets']['p']['terms']
        except (Error, ValueError, KeyError, TypeError):
            return
        platforms.update({str(term['term']): term['label'] for term in terms})


def run(args):
    with open(args.input, newline='', encoding='utf-8-sig') as stream:
        reader = csv.DictReader(stream)
        input_fields = reader.fieldnames or []
        rows = list(reader)
    column = pick_domain_column(input_fields, args.domain_column)
    fields = input_fields + [name for name in SL_FIELDS if name not in input_fields]
    output = Path(args.out)
    done = set()
    if args.resume:
        with output.open(newline='', encoding='utf-8-sig') as stream:
            done = {normalize_domain(row.get(column)) for row in csv.DictReader(stream)}
        print(f'Resuming: {len(done)} domains already in {output}', flush=True)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('w', newline='', encoding='utf-8-sig') as stream:
            csv.DictWriter(stream, fieldnames=fields).writeheader()

    pending = [row for row in rows if normalize_domain(row.get(column)) not in done]
    platforms, cache, searches, written = {}, {}, 0, 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp)
        page = browser.contexts[0].new_page()
        page.on('response', lambda response: load_platforms(response, platforms))
        try:
            page.goto(DASHBOARD_URL, wait_until='domcontentloaded', timeout=args.timeout * 1000)
            if '/login' in page.url:
                raise RuntimeError('Not logged in. Log into storeleads.app in the debug Chrome first.')
            box = page.get_by_role('textbox').first
            box.wait_for(state='visible', timeout=args.timeout * 1000)
            with output.open('a', newline='', encoding='utf-8-sig') as stream:
                writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
                for row in pending:
                    domain = normalize_domain(row.get(column))
                    if not domain:
                        enriched = {'sl_status': 'no_domain'}
                    elif domain in cache:
                        enriched = cache[domain]
                    else:
                        if searches >= args.limit:
                            print(f'Reached --limit {args.limit} searches.', flush=True)
                            break
                        if searches:
                            time.sleep(args.delay)
                        record, status = find_match(search(page, box, domain, args.timeout), domain)
                        searches += 1
                        enriched = {'sl_status': status, **(flatten(record, platforms) if record else {})}
                        cache[domain] = enriched
                    writer.writerow({key: spreadsheet_value(value) for key, value in {**row, **enriched}.items()})
                    stream.flush()
                    written += 1
                    if written % 25 == 0:
                        print(f'{written}/{len(pending)} rows written, {searches} searches used.', flush=True)
        finally:
            page.close()
    print(f'Done: {written} rows written ({searches} searches) -> {output}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--input', required=True, help='CSV containing a domain/website column')
    parser.add_argument('--domain-column', help='Column holding the domain or URL (auto-detected if omitted)')
    parser.add_argument('--out', help='Output CSV (default: scrapers/storeleads/output/<input>_storeleads.csv)')
    parser.add_argument('--cdp', default='http://127.0.0.1:9222')
    parser.add_argument('--limit', type=int, default=1_000_000, help='Max searches this run (protects your quota)')
    parser.add_argument('--delay', type=float, default=3.0, help='Seconds between searches')
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--resume', action='store_true', help='Skip domains already present in --out')
    args = parser.parse_args()
    if args.out is None:
        args.out = str(Path('scrapers/storeleads/output') / f'{Path(args.input).stem}_storeleads.csv')
    if Path(args.out).suffix.lower() != '.csv':
        parser.error('--out must end in .csv')
    if args.limit < 1 or args.delay < 0 or args.timeout <= 0:
        parser.error('Use limit >= 1, delay >= 0 and timeout > 0')
    if urlparse(args.cdp).hostname not in ('localhost', '127.0.0.1', '::1'):
        parser.error('--cdp must be a local debugging endpoint.')
    if Path(args.out).exists() and not args.resume:
        parser.error('Output exists; use --resume to continue it or choose another --out')
    if args.resume and not Path(args.out).exists():
        parser.error('--resume requires an existing --out file')
    run(args)


if __name__ == '__main__':
    try:
        main()
    except QuotaExceeded as error:
        print(f'Stopped: {error} Finished rows are saved; upgrade or wait for the quota to reset, then rerun with --resume.',
              file=sys.stderr)
        sys.exit(2)
    except (Error, RuntimeError, OSError, ValueError) as error:
        print(f'Stopped: {error}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('Stopped by user. Finished rows are saved; rerun with --resume.', file=sys.stderr)
        sys.exit(130)
