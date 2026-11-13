import unittest

from scrapers.storeleads.domain_enricher import find_match, flatten, normalize_domain, pick_domain_column

RECORD = {
    'name': 'www.nanit.com', 'tld1': 'nanit.com', 'merchantName': 'Nanit', 'p': 1, 'state': 1,
    'cd': ['www.nanit.com', 'nanit.co.uk'], 'aliases': ['getnanit.com'], 'cat': ['/Baby', '/Baby/Monitors'],
    'erf': 'USD $1,000.00', 'tprs': {'avg_rating': 4.1, 'review_count': 12},
    'identifiers': [{'type': 4, 'full_value': 'hi@nanit.com'}, {'type': 7, 'value': '1-800-000-0000'},
                    {'type': 3, 'full_value': 'https://www.instagram.com/get_nanit'},
                    {'type': 4, 'full_value': 'hi@nanit.com'}],
    'tech': [{'name': 'Klaviyo'}, {'name': 'Shop Pay'}], 'themeName': 'Dawn', 'themeVendor': 'Unknown',
}


class StoreLeadsEnricherTests(unittest.TestCase):
    def test_normalize_domain(self):
        for raw in ['https://www.Nanit.com/products?x=1', 'nanit.com', ' www.nanit.com. ', 'http://nanit.com:443']:
            self.assertEqual(normalize_domain(raw), 'nanit.com')
        self.assertEqual(normalize_domain(''), '')

    def test_pick_domain_column(self):
        self.assertEqual(pick_domain_column(['page', 'Website_URL'], None), 'Website_URL')
        with self.assertRaises(ValueError):
            pick_domain_column(['page'], None)

    def test_match_prefers_exact_then_alias(self):
        other = {'name': 'nanitfan.com', 'tld1': 'nanitfan.com'}
        self.assertEqual(find_match([other, RECORD], 'nanit.com'), (RECORD, 'matched'))
        self.assertEqual(find_match([RECORD], 'nanit.co.uk')[1], 'matched_alias')
        self.assertEqual(find_match([other], 'nanit.com'), (None, 'not_found'))

    def test_flatten(self):
        row = flatten(RECORD, {'1': 'Shopify'})
        self.assertEqual(row['sl_platform'], 'Shopify')
        self.assertEqual(row['sl_state'], 'Active')
        self.assertEqual(row['sl_emails'], 'hi@nanit.com')
        self.assertEqual(row['sl_phones'], '1-800-000-0000')
        self.assertEqual(row['sl_technologies'], 'Klaviyo; Shop Pay')
        self.assertEqual(row['sl_categories'], '/Baby; /Baby/Monitors')
        self.assertEqual(row['sl_theme'], 'Dawn')
        self.assertEqual(row['sl_trustpilot_reviews'], 12)


if __name__ == '__main__':
    unittest.main()
