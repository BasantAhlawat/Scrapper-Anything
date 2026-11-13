"""Scrape DTC Connect brand listings plus each public brand profile through an open Chrome.

Launch Chrome with --remote-debugging-port=9222, then from the repository root:
  python -m scrapers.dtcconnect.brand_scraper --url "https://dtcconnect.in/brand?category=...&limit=48"
Works in its own tab and closes only that tab. Hidden emails ("Show email") are not revealed.
"""

import argparse
import csv
import json
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

from playwright.sync_api import Error, sync_playwright

from scrapers.common import spreadsheet_value


LISTING_JS = r"""() => {
  const seen = new Map();
  for (const a of document.querySelectorAll('a[href]')) {
    const m = a.getAttribute('href').match(/^(?:https?:\/\/dtcconnect\.in)?\/brand\/([^\/?#]+)\/?$/);
    if (!m || m[1] === 'onboarding' || seen.has(m[1]) || !a.getClientRects().length) continue;
    seen.set(m[1], a.innerText.split('\n').map(s => s.trim()).filter(Boolean));
  }
  const next = [...document.querySelectorAll('a')].find(a => /^next/i.test(a.innerText.trim()));
  return {brands: [...seen].map(([slug, lines]) => ({slug, lines})),
          next: next ? next.getAttribute('href') : null};
}"""

DETAIL_JS = r"""() => {
  const root = document.querySelector('main') || document.body;
  return {
    lines: root.innerText.split('\n').map(s => s.trim()).filter(Boolean),
    links: [...root.querySelectorAll('a[href]')].map(a => a.href),
    emailButton: [...root.querySelectorAll('button, a')].some(e => /show email/i.test(e.innerText)),
    jsonld: [...document.querySelectorAll('script[type="application/ld+json"]')].map(s => s.textContent)
  };
}"""

SOCIAL_HOSTS = {'linkedin.com': 'linkedin', 'instagram.com': 'instagram', 'facebook.com': 'facebook',
                'twitter.com': 'twitter', 'x.com': 'twitter', 'youtube.com': 'youtube'}


def clean_url(url):
    parts = urlsplit(url)
    query = '&'.join(q for q in parts.query.split('&') if q and q != 'ref=dtcconnect.in')
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ''))


def section(lines, start, stops):
    if start not in lines:
        return []
    result = []
    for line in lines[lines.index(start) + 1:]:
        if line in stops or line.startswith('Other '):
            break
        result.append(line)
    return result


def pairs(lines):
    return {lines[i]: lines[i + 1] for i in range(0, len(lines) - 1, 2)}


def parse_listing(lines):
    record = {'name': lines[0] if lines else '', 'domain': lines[1] if len(lines) > 1 else '',
              'contact_available': 'Contact' in lines}
    middle = [line for line in lines[2:] if line != 'Contact']
    if len(middle) >= 3:
        record['listing_city'] = middle[0]
    if len(middle) >= 2:
        record['listing_tag'], record['listing_platform'] = middle[-2], middle[-1]
    return record


def parse_detail(data):
    lines = data['lines']
    record = {}
    for raw in data['jsonld']:
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get('@type') == 'Organization':
            address = item.get('address') or {}
            record.update({'website': item.get('url') or '', 'industry': item.get('industry') or '',
                           'description': item.get('description') or '',
                           'city': address.get('addressLocality') or '',
                           'region': address.get('addressRegion') or '',
                           'country': address.get('addressCountry') or ''})
    record.update(pairs(section(lines, 'By the numbers', {'Profile', 'Built on'})))
    record.update(pairs(section(lines, 'Profile', {'Built on'})))
    record['tech_stack'] = '; '.join(section(lines, 'Built on', set()))
    for link in data['links']:
        host = urlparse(link).netloc.lower().removeprefix('www.')
        for domain, name in SOCIAL_HOSTS.items():
            if host == domain or host.endswith('.' + domain):
                record.setdefault(name, clean_url(link))
    for key in [key for key, value in record.items() if value in ('View Profile', 'View')]:
        del record[key]
    record['email_hidden_behind_button'] = data['emailButton']
    return record


def save(records, out, status):
    out = Path(out)
    fields = list(dict.fromkeys(key for record in records for key in record))
    temp = out.with_suffix('.csv.tmp')
    with temp.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for record in records:
            writer.writerow({key: spreadsheet_value(value) for key, value in record.items()})
    try:
        temp.replace(out)
    except PermissionError:
        print(f'Warning: {out} is locked (open in Excel?); CSV not updated, JSON still saved.', flush=True)
    json_temp = out.with_suffix('.json.tmp')
    json_temp.write_text(json.dumps({'status': status, 'count': len(records), 'records': records},
                                    indent=2, ensure_ascii=False), encoding='utf-8')
    json_temp.replace(out.with_suffix('.json'))


def run(args):
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp)
        page = browser.contexts[0].new_page()
        records, status = [], 'partial'
        done = {}
        if args.resume and Path(args.out).with_suffix('.json').exists():
            saved = json.loads(Path(args.out).with_suffix('.json').read_text(encoding='utf-8'))['records']
            done = {record['slug']: record for record in saved if 'detail_error' not in record}
            print(f'Resuming: {len(done)} brands already scraped', flush=True)
        try:
            brands, url, page_number = {}, args.url, 0
            while url and page_number < args.max_pages:
                page_number += 1
                page.goto(url, wait_until='networkidle', timeout=args.timeout * 1000)
                data = page.evaluate(LISTING_JS)
                new = [b for b in data['brands'] if b['slug'] not in brands]
                for brand in new:
                    brands[brand['slug']] = parse_listing(brand['lines'])
                print(f'Listing page {page_number}: {len(new)} new brands, {len(brands)} total', flush=True)
                if not new:
                    break
                url = urljoin(url, data['next']) if data['next'] else None
                time.sleep(args.delay)
            listing_status = 'listing_complete' if not url else 'listing_page_limit'
            for index, (slug, listing) in enumerate(list(brands.items())[:args.max_brands], 1):
                if slug in done:
                    records.append(done[slug])
                    continue
                record = {'slug': slug, **listing, 'profile_url': f'https://dtcconnect.in/brand/{slug}'}
                if not args.no_details:
                    try:
                        page.goto(record['profile_url'], wait_until='networkidle', timeout=args.timeout * 1000)
                        record.update(parse_detail(page.evaluate(DETAIL_JS)))
                    except Error as error:
                        record['detail_error'] = str(error).splitlines()[0]
                    time.sleep(args.delay)
                records.append(record)
                save(records, args.out, 'partial')
                if index % 25 == 0:
                    print(f'Details: {index}/{min(len(brands), args.max_brands)}', flush=True)
            status = listing_status if len(records) == len(brands) else 'partial_brand_limit'
        except BaseException:
            if records:
                save(records, args.out, 'partial_interrupted_or_error')
            raise
        finally:
            page.close()
        save(records, args.out, status)
        print(f'{status}: {len(records)} brands -> {args.out}', flush=True)


def main():
    arguments = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    arguments.add_argument('--url', required=True, help='Filtered https://dtcconnect.in/brand?... listing URL')
    arguments.add_argument('--cdp', default='http://127.0.0.1:9222')
    arguments.add_argument('--out', default='scrapers/dtcconnect/output/dtc_brands.csv')
    arguments.add_argument('--delay', type=float, default=1.5, help='Seconds between page loads')
    arguments.add_argument('--timeout', type=float, default=60)
    arguments.add_argument('--max-pages', type=int, default=1000)
    arguments.add_argument('--max-brands', type=int, default=100000)
    arguments.add_argument('--no-details', action='store_true', help='Only scrape listing cards')
    arguments.add_argument('--overwrite', action='store_true')
    arguments.add_argument('--resume', action='store_true', help='Reuse brands already saved in the --out JSON')
    args = arguments.parse_args()
    if urlparse(args.url).netloc != 'dtcconnect.in' or not urlparse(args.url).path.startswith('/brand'):
        arguments.error('--url must be a https://dtcconnect.in/brand listing URL')
    if urlparse(args.cdp).hostname not in ('localhost', '127.0.0.1', '::1'):
        arguments.error('--cdp must be a local debugging endpoint.')
    if Path(args.out).suffix.lower() != '.csv':
        arguments.error('--out must end in .csv')
    if not args.overwrite and not args.resume and Path(args.out).exists():
        arguments.error('Output already exists. Use another --out or --overwrite.')
    run(args)


if __name__ == '__main__':
    try:
        main()
    except (Error, RuntimeError, OSError, ValueError) as error:
        print(f'Stopped: {error}', file=sys.stderr)
        sys.exit(1)
