"""Export rendered, paginated tables from a browser session. No direct API calls.

Run from the repository root. Open Chrome and sign in manually:
  python -m scrapers.scrapercity.table_scraper --url https://app.scrapercity.com/dashboard/ecommerce-database
Attach to Chrome launched with remote debugging and a separate user-data-dir:
  python -m scrapers.scrapercity.table_scraper --cdp http://127.0.0.1:9222 --url https://app.scrapercity.com/dashboard/ecommerce-database
Use --inspect to list visible tables and pagination controls without exporting.
"""

import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Error, sync_playwright

from scrapers.common import spreadsheet_value


SNAPSHOT = """(table, selectors) => {
    const visible = element => element.getClientRects().length > 0 &&
        getComputedStyle(element).visibility !== 'hidden';
    const headers = [...table.querySelectorAll(selectors.headers)]
        .filter(visible).map(element => element.innerText.trim());
    const rows = [...table.querySelectorAll(selectors.rows)].filter(visible)
        .map(row => [...row.querySelectorAll(selectors.cells)].filter(visible))
        .filter(cells => cells.length > 0)
        .map(cells => cells.map(cell => ({
            text: cell.innerText.trim(),
            links: [...cell.querySelectorAll('a[href]')].filter(visible)
                .map(link => ({text: link.innerText.trim(), href: link.href}))
        })));
    return {headers, rows, declaredRows: table.getAttribute('aria-rowcount')};
}"""


def snapshot(table, args):
    return table.evaluate(SNAPSHOT, vars(args))


def signature(data):
    return json.dumps(data['rows'], sort_keys=True, ensure_ascii=False)


def wait_for_rows(table, args, previous=None):
    deadline = time.monotonic() + args.timeout
    candidate = None
    stable_since = time.monotonic()
    while time.monotonic() < deadline:
        data = snapshot(table, args)
        current = signature(data)
        ready = bool(data['rows']) and current != previous
        if ready and current == candidate:
            if time.monotonic() - stable_since >= args.settle:
                return data
        else:
            candidate = current if ready else None
            stable_since = time.monotonic()
        table.page.wait_for_timeout(100)
    raise RuntimeError('Rows did not become stable or change before the timeout. '
                       'Saved results are partial; check login, loading, and selectors.')


def select_table(page, args):
    tables = page.locator(args.table).filter(visible=True)
    tables.first.wait_for(state='visible', timeout=args.timeout * 1000)
    if tables.count() != 1:
        raise RuntimeError('Multiple visible tables found. Choose one with --table CSS_SELECTOR.')
    return tables.first


def next_control(page, args):
    if args.next_selector:
        controls = page.locator(args.next_selector).filter(visible=True)
    else:
        name = re.compile(r'^\s*(?:next(?:\s+page)?|go to next page|[>\u203a\u00bb])\s*[>\u203a\u00bb\u2192]?\s*$', re.I)
        controls = page.get_by_role('button', name=name).or_(
            page.get_by_role('link', name=name)
        ).or_(page.locator('a[rel="next"]')).filter(visible=True)
    if controls.count() > 1:
        raise RuntimeError('Multiple Next controls found. Choose one with --next CSS_SELECTOR.')
    return controls.first if controls.count() else None


def column_names(headers, count):
    names = []
    for index in range(count):
        base = headers[index] if index < len(headers) and headers[index] else f'column_{index + 1}'
        name = base
        suffix = 2
        while name in names:
            name = f'{base}_{suffix}'
            suffix += 1
        names.append(name)
    return names


def save_results(records, output, status):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    fields = list(dict.fromkeys(key for record in records for key in record['values']))
    metadata = ['_source_url', '_page', '_links']
    while any(name in fields for name in metadata):
        metadata = ['_' + name for name in metadata]
    csv_temp = output.with_suffix('.csv.tmp')
    with csv_temp.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields + metadata)
        writer.writeheader()
        for record in records:
            row = {key: spreadsheet_value(value) for key, value in record['values'].items()}
            row.update(dict(zip(metadata, [record['source_url'], record['page'],
                                           json.dumps(record['links'], ensure_ascii=False)])))
            writer.writerow(row)
    csv_temp.replace(output)
    json_path = output.with_suffix('.json')
    json_temp = json_path.with_suffix('.json.tmp')
    json_temp.write_text(json.dumps({'status': status, 'count': len(records), 'records': records},
                                    indent=2, ensure_ascii=False), encoding='utf-8')
    json_temp.replace(json_path)


def scrape(page, args):
    table = select_table(page, args)
    records = []
    seen_rows = set()
    seen_pages = set()
    previous = None
    status = 'partial'
    try:
        for page_number in range(1, args.max_pages + 1):
            data = wait_for_rows(table, args, previous)
            fingerprint = signature(data)
            if fingerprint in seen_pages:
                raise RuntimeError('A previously visited page repeated; stopping pagination loop.')
            seen_pages.add(fingerprint)
            declared = data.get('declaredRows')
            if declared and int(declared) > len(data['rows']) + 1:
                raise RuntimeError('The table advertises more rows than are rendered. It may be '
                                   'virtualized; a site-specific scrolling adapter is required.')
            for cells in data['rows']:
                names = column_names(data['headers'], len(cells))
                values = dict(zip(names, [cell['text'] for cell in cells]))
                links = {name: cell['links'] for name, cell in zip(names, cells) if cell['links']}
                identity = json.dumps([values, links], sort_keys=True, ensure_ascii=False)
                if identity not in seen_rows:
                    seen_rows.add(identity)
                    records.append({'values': values, 'links': links,
                                    'source_url': page.url, 'page': page_number})
            save_results(records, args.out, status)
            print(f'Page {page_number}: {len(data["rows"])} rows, {len(records)} unique saved.', flush=True)
            control = next_control(page, args)
            if control is None:
                status = 'stopped_no_next_control_verify_last_page'
                break
            disabled = control.is_disabled() or control.evaluate(
                "element => !!element.closest('[aria-disabled=\"true\"], [disabled], .disabled')")
            if disabled:
                status = 'complete_next_disabled'
                break
            if page_number == args.max_pages:
                status = 'partial_page_limit'
                break
            previous = fingerprint
            page.wait_for_timeout(args.delay * 1000)
            control.click(timeout=args.timeout * 1000)
    except BaseException:
        if records:
            save_results(records, args.out, 'partial_interrupted_or_error')
        raise
    save_results(records, args.out, status)
    print(f'{status}: {len(records)} unique rows -> {args.out}', flush=True)
    return records, status


def inspect_page(page):
    print(json.dumps(page.locator('table, [role="table"], [role="grid"], button, a[rel="next"], [role="button"]').evaluate_all(
        "elements => elements.filter(element => element.getClientRects().length).map(element => "
        "({tag: element.tagName, id: element.id, role: element.getAttribute('role'), "
        "label: element.getAttribute('aria-label'), text: element.innerText.slice(0, 200)}))"
    ), indent=2, ensure_ascii=False))


def parser():
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument('--url', help='URL to open, or URL prefix identifying an existing tab with --cdp')
    result.add_argument('--cdp', help='Local Chrome debugging endpoint, e.g. http://127.0.0.1:9222')
    result.add_argument('--profile', default='.browser-profile', help='Dedicated persistent login profile')
    result.add_argument('--channel', default='chrome', choices=['chrome', 'msedge', 'chromium'])
    result.add_argument('--table', default='table, [role="table"], [role="grid"]')
    result.add_argument('--rows', default='tbody tr, [role="row"]')
    result.add_argument('--cells', default='td, [role="cell"], [role="gridcell"]')
    result.add_argument('--headers', default='thead th, [role="columnheader"]')
    result.add_argument('--next', dest='next_selector', help='CSS selector for the Next button/link')
    result.add_argument('--max-pages', type=int, default=1000, help='Safety cap, default 1000')
    result.add_argument('--timeout', type=float, default=30, help='Seconds to wait for changed rows')
    result.add_argument('--settle', type=float, default=1, help='Seconds rows must remain stable')
    result.add_argument('--delay', type=float, default=1, help='Seconds between page clicks')
    result.add_argument('--out', default='scrapers/scrapercity/output/ecommerce_leads.csv')
    result.add_argument('--overwrite', action='store_true')
    result.add_argument('--inspect', action='store_true')
    result.add_argument('--ready', action='store_true', help='Skip manual readiness prompt for an already prepared tab')
    return result


def main():
    arguments = parser()
    args = arguments.parse_args()
    if args.max_pages < 1 or args.timeout <= 0 or args.settle <= 0 or args.delay < 0 or args.settle >= args.timeout:
        arguments.error('Use positive limits, 0 < settle < timeout, and delay >= 0.')
    if Path(args.out).suffix.lower() != '.csv':
        arguments.error('--out must end in .csv')
    if not args.inspect and not args.overwrite and any(Path(args.out).with_suffix(suffix).exists() for suffix in ['.csv', '.json']):
        arguments.error('Output already exists. Use another --out or explicitly --overwrite.')
    if args.cdp and urlparse(args.cdp).hostname not in ('localhost', '127.0.0.1', '::1'):
        arguments.error('--cdp must be a local debugging endpoint.')
    if not args.cdp and not args.url:
        arguments.error('Provide --url, or attach using --cdp.')
    with sync_playwright() as playwright:
        context = None
        try:
            if args.cdp:
                browser = playwright.chromium.connect_over_cdp(args.cdp)
                pages = [tab for browser_context in browser.contexts for tab in browser_context.pages
                         if not args.url or tab.url.startswith(args.url)]
                if len(pages) != 1:
                    raise RuntimeError('Expected exactly one matching tab. Use a more specific --url; '
                                       'open the desired page in the debug-enabled browser first.')
                page = pages[0]
            else:
                context = playwright.chromium.launch_persistent_context(
                    str(Path(args.profile).resolve()), headless=False,
                    channel=None if args.channel == 'chromium' else args.channel,
                    no_viewport=True)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(args.url, wait_until='domcontentloaded')
            page.bring_to_front()
            if not args.ready:
                input('In Chrome, sign in yourself, apply filters, and select the FIRST results page. '
                      'Do not enter credentials here. Press Enter here when the table is ready: ')
            if args.inspect:
                inspect_page(page)
            else:
                scrape(page, args)
        finally:
            if context is not None:
                context.close()


if __name__ == '__main__':
    try:
        main()
    except (Error, RuntimeError, OSError, ValueError) as error:
        print(f'Stopped: {error}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('Stopped by user. Previously saved pages are retained.', file=sys.stderr)
        sys.exit(130)
