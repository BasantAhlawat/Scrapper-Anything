"""Scrape ShopiScout listing rows only; store detail pages are never opened.

Chrome must be running with --remote-debugging-port=9222. The scraper uses its
own temporary tab and closes only that tab. Example (from the repository root):
  python -m scrapers.shopiscout.listing_scraper --pages 1000
Resume an interrupted run with --resume and the same --out path.
"""

import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.sync_api import Error, sync_playwright


DEFAULT_URL = 'https://shopiscout.com/?utm_source=chatgpt.com&country=United+States'
FIELDS = [
    'page', 'rank', 'store_name', 'shopiscout_score', 'domain', 'website_url',
    'domain_rating', 'product_count', 'average_price', 'raw_listing_stats',
    'category', 'country', 'facebook', 'instagram', 'linkedin', 'pinterest',
    'tiktok', 'youtube', 'profile_url', 'listing_url',
]

EXTRACT = r"""() => {
  const records = [];
  const seen = new Set();
  for (const link of document.querySelectorAll('a[href^="/shopify-stores/"]')) {
    const href = link.getAttribute('href');
    const match = href.match(/^\/shopify-stores\/([^/?#]+)$/);
    if (!match || seen.has(match[1])) continue;
    const domain = match[1];
    if (!/^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$/i.test(domain)) continue;
    const row = link.closest('li');
    if (!row) continue;
    seen.add(domain);
    const children = [...row.children];
    const text = row.innerText;
    const stat = [...row.querySelectorAll('p')].map(p => p.innerText.trim())
      .find(value => /\bDR\s+\d+/i.test(value)) || '';
    const scoreNode = row.querySelector('[title^="Shopiscout Score:"]');
    const socials = {};
    for (const a of row.querySelectorAll('a[href]')) {
      const label = (a.getAttribute('aria-label') || a.getAttribute('title') || '').toLowerCase();
      if (['facebook','instagram','linkedin','pinterest','tiktok','youtube'].includes(label)) {
        socials[label] = a.href;
      }
    }
    const countryText = children.length ? children[children.length - 1].innerText.trim() : '';
    const rank = (text.match(/#\s*([\d,]+)/) || [])[1] || '';
    const stats = stat.match(/DR\s+([\d.]+)(?:\s*·\s*([\d,]+)\s+products?)?(?:\s*·\s*(\$[\d,.]+)\s+avg)?/i) || [];
    records.push({
      rank: rank.replace(/,/g, ''),
      store_name: link.getAttribute('aria-label') || '',
      shopiscout_score: scoreNode ? (scoreNode.getAttribute('title').match(/Score:\s*([\d.]+)/) || [])[1] || scoreNode.innerText.trim() : '',
      domain,
      website_url: `https://${domain}`,
      domain_rating: stats[1] || '',
      product_count: stats[2] ? stats[2].replace(/,/g, '') : '',
      average_price: stats[3] || '',
      raw_listing_stats: stat,
      category: children[3] ? children[3].innerText.trim() : '',
      country: countryText.replace(/\s+/g, ' '),
      ...Object.fromEntries(['facebook','instagram','linkedin','pinterest','tiktok','youtube'].map(key => [key, socials[key] || ''])),
      profile_url: new URL(href, location.origin).href,
    });
  }
  const body = document.body.innerText;
  const pageMatch = body.match(/Page\s+([\d,]+)\s+of\s+([\d,]+)/i);
  return {records, page: pageMatch ? Number(pageMatch[1].replace(/,/g, '')) : null,
          totalPages: pageMatch ? Number(pageMatch[2].replace(/,/g, '')) : null,
          title: document.title, bodyStart: body.slice(0, 500)};
}"""


def listing_url(base_url, page_number):
    parts = urlsplit(base_url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != 'page']
    query.append(('page', str(page_number)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def write_state(path, data):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(data, indent=2), encoding='utf-8')
    temp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--url', default=DEFAULT_URL, help='ShopiScout listing URL with filters')
    parser.add_argument('--cdp', default='http://127.0.0.1:9222')
    parser.add_argument('--pages', type=int, default=1000, help='Number of listing pages from page 1')
    parser.add_argument('--delay', type=float, default=2.0, help='Pause between pages, in seconds')
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--out', default='scrapers/shopiscout/output/shopiscout_us_first_1000_pages.csv')
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    parts = urlsplit(args.url)
    if parts.scheme != 'https' or parts.netloc.lower() not in ('shopiscout.com', 'www.shopiscout.com'):
        parser.error('--url must be an https://shopiscout.com listing URL')
    if args.pages < 1 or args.delay < 0 or args.timeout <= 0:
        parser.error('Use pages >= 1, timeout > 0, and delay >= 0')
    output = Path(args.out)
    if output.suffix.lower() != '.csv':
        parser.error('--out must end in .csv')
    state_path = output.with_suffix('.state.json')
    if output.exists() and not args.resume:
        parser.error('Output exists; choose another --out or use --resume')
    if args.resume and (not output.exists() or not state_path.exists()):
        parser.error('--resume requires both the CSV and its .state.json checkpoint')

    completed = set()
    start_page = 1
    if args.resume:
        state = json.loads(state_path.read_text(encoding='utf-8'))
        if state.get('source_url') != args.url or state.get('target_pages') != args.pages:
            parser.error('Checkpoint URL/page count differs; use the original settings or a new output file')
        start_page = int(state['last_page']) + 1
        with output.open('r', newline='', encoding='utf-8-sig') as stream:
            completed = {row['domain'] for row in csv.DictReader(stream) if row.get('domain')}
        print(f'Resuming at page {start_page}; {len(completed)} unique stores already saved.', flush=True)

    output.parent.mkdir(parents=True, exist_ok=True)
    if not output.exists():
        with output.open('w', newline='', encoding='utf-8-sig') as stream:
            csv.DictWriter(stream, fieldnames=FIELDS).writeheader()
    status = 'partial'
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp)
        page = browser.contexts[0].new_page()
        try:
            for page_number in range(start_page, args.pages + 1):
                url = listing_url(args.url, page_number)
                page.goto(url, wait_until='domcontentloaded', timeout=args.timeout * 1000)
                deadline = time.monotonic() + args.timeout
                data = page.evaluate(EXTRACT)
                while data['page'] != page_number and time.monotonic() < deadline:
                    page.wait_for_timeout(200)
                    data = page.evaluate(EXTRACT)
                if data['page'] != page_number:
                    raise RuntimeError(f'Expected page {page_number}, site rendered page {data["page"]}; stopping safely.')
                if not data['records']:
                    raise RuntimeError(f'No store rows on page {page_number}; stopping safely.')
                body_lower = data['bodyStart'].lower()
                if 'checking your browser' in body_lower or 'verify you are human' in body_lower:
                    raise RuntimeError(f'Bot challenge detected on page {page_number}; saved progress is resumable.')
                fresh = []
                for record in data['records']:
                    if record['domain'] in completed:
                        continue
                    record['page'] = page_number
                    record['listing_url'] = url
                    fresh.append(record)
                with output.open('a', newline='', encoding='utf-8-sig') as stream:
                    writer = csv.DictWriter(stream, fieldnames=FIELDS, extrasaction='ignore')
                    writer.writerows(fresh)
                    stream.flush()
                completed.update(record['domain'] for record in fresh)
                write_state(state_path, {'source_url': args.url, 'target_pages': args.pages,
                                         'last_page': page_number, 'unique_stores': len(completed),
                                         'total_pages_on_site': data['totalPages']})
                if page_number == start_page or page_number % 10 == 0 or page_number == args.pages:
                    print(f'Page {page_number}/{args.pages}: {len(fresh)} new rows; {len(completed)} unique saved.', flush=True)
                if page_number < args.pages:
                    time.sleep(args.delay)
            status = 'complete'
        except BaseException:
            if output.exists() and state_path.exists():
                print(f'Partial data safely checkpointed through page {json.loads(state_path.read_text(encoding="utf-8"))["last_page"]}; resume with --resume.', flush=True)
            raise
        finally:
            page.close()
    state = json.loads(state_path.read_text(encoding='utf-8'))
    state['status'] = status
    write_state(state_path, state)
    print(f'{status}: {state["unique_stores"]} unique stores from pages 1-{state["last_page"]} -> {output}', flush=True)


if __name__ == '__main__':
    try:
        main()
    except (Error, RuntimeError, OSError, ValueError) as error:
        print(f'Stopped: {error}', file=sys.stderr)
        sys.exit(1)
