import csv
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from playwright.sync_api import sync_playwright

from scrapers.scrapercity.table_scraper import column_names, parser, scrape

REPO_ROOT = Path(__file__).resolve().parents[2]


FIXTURE = """<table><thead><tr><th>Company</th><th>Email</th></tr></thead>
<tbody></tbody></table><button aria-label="Next page" onclick="advance()">Next</button>
<script>
const batches = [
    [['Alpha', 'alpha@example.test'], ['Beta', 'beta@example.test']],
    [['Beta', 'beta@example.test'], ['Gamma', 'gamma@example.test']],
    [['=FORMULA()', 'delta@example.test']]
];
let current = 0;
function render() {
    document.querySelector('tbody').innerHTML = batches[current].map(row =>
        `<tr><td>${row[0]}</td><td><a href="mailto:${row[1]}">${row[1]}</a></td></tr>`).join('');
    document.querySelector('button').disabled = current === batches.length - 1;
}
function advance() { setTimeout(() => { current++; render(); }, 150); }
render();
</script>"""


class BrowserScraperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            cls.debug_port = listener.getsockname()[1]
        cls.browser = cls.playwright.chromium.launch(
            channel='chrome', headless=True,
            args=[f'--remote-debugging-port={cls.debug_port}', '--remote-debugging-address=127.0.0.1'])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.page = self.browser.new_page()
        self.page.set_content(FIXTURE)
        self.args = parser().parse_args(['--out', str(Path(self.temp.name) / 'leads.csv'),
                                        '--settle', '0.2', '--delay', '0', '--timeout', '2'])

    def tearDown(self):
        self.page.close()
        self.temp.cleanup()

    def test_pagination_deduplication_links_and_csv_safety(self):
        records, status = scrape(self.page, self.args)
        self.assertEqual(status, 'complete_next_disabled')
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0]['links']['Email'][0]['href'], 'mailto:alpha@example.test')
        with Path(self.args.out).open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[-1]['Company'], "'=FORMULA()")
        saved = json.loads(Path(self.args.out).with_suffix('.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['records'][-1]['values']['Company'], '=FORMULA()')

    def test_stalled_pagination_preserves_partial_results(self):
        self.page.evaluate("window.advance = () => {}")
        with self.assertRaisesRegex(RuntimeError, 'did not become stable or change'):
            scrape(self.page, self.args)
        saved = json.loads(Path(self.args.out).with_suffix('.json').read_text())
        self.assertEqual(saved['count'], 2)
        self.assertEqual(saved['status'], 'partial_interrupted_or_error')

    def test_page_limit_is_not_reported_as_complete(self):
        self.args.max_pages = 1
        records, status = scrape(self.page, self.args)
        self.assertEqual(len(records), 2)
        self.assertEqual(status, 'partial_page_limit')

    def test_missing_next_requires_verification(self):
        self.page.locator('button').evaluate('element => element.remove()')
        _, status = scrape(self.page, self.args)
        self.assertEqual(status, 'stopped_no_next_control_verify_last_page')

    def test_multiple_tables_require_selector(self):
        self.page.evaluate("document.body.append(document.querySelector('table').cloneNode(true))")
        with self.assertRaisesRegex(RuntimeError, 'Multiple visible tables'):
            scrape(self.page, self.args)

    def test_repeated_page_stops_loop(self):
        self.page.evaluate("window.advance = () => { current = (current + 1) % 2; render(); }")
        with self.assertRaisesRegex(RuntimeError, 'previously visited page'):
            scrape(self.page, self.args)

    def test_duplicate_headers(self):
        self.assertEqual(column_names(['Name', 'Name', 'Name_2'], 4),
                         ['Name', 'Name_2', 'Name_2_2', 'column_4'])

    def test_cli_attaches_and_leaves_existing_tab_open(self):
        self.page.goto('data:text/html,' + quote(FIXTURE))
        result = subprocess.run(
            [sys.executable, '-m', 'scrapers.scrapercity.table_scraper',
             '--cdp', f'http://127.0.0.1:{self.debug_port}', '--url', 'data:text/html,',
             '--ready', '--out', self.args.out, '--settle', '0.2', '--delay', '0'],
            capture_output=True, text=True, timeout=30, cwd=REPO_ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('complete_next_disabled: 4 unique rows', result.stdout)
        self.assertFalse(self.page.is_closed())
        self.assertEqual(self.page.locator('tbody tr').count(), 1)


if __name__ == '__main__':
    unittest.main()