# Scrapper_Anything

Browser-based lead scrapers. Each site has its own folder with its script and `output/`.

```
scrapers/
  common.py                      shared helpers (CSV formula-injection guard)
  scrapercity/                   app.scrapercity.com ecommerce database (generic paginated table export)
    table_scraper.py, test_table_scraper.py, output/
  shopiscout/                    shopiscout.com Shopify store listings
    listing_scraper.py, output/
  dtcconnect/                    dtcconnect.in Indian DTC brand listings + profiles
    brand_scraper.py, output/
  storeleads/                    storeleads.app enrichment of an existing CSV of domains
    domain_enricher.py, test_domain_enricher.py, output/
```

## Setup

```
python -m pip install -r requirements.txt
```

Start Chrome with `--remote-debugging-port=9222` and log into the target site in that window.
Run every command from the repository root.

## Usage

```
python -m scrapers.scrapercity.table_scraper --cdp http://127.0.0.1:9222 --url https://app.scrapercity.com/dashboard/ecommerce-database
python -m scrapers.shopiscout.listing_scraper --pages 1000
python -m scrapers.dtcconnect.brand_scraper --url "https://dtcconnect.in/brand?category=...&limit=48"
python -m scrapers.storeleads.domain_enricher --input scrapers/shopiscout/output/shopiscout_us_first_1000_pages_20261029.csv --limit 40
```

The Store Leads enricher uses one dashboard search per domain, which counts against your plan's
search quota (the free plan allows 40 in total). It stops with saved progress when the quota runs out;
continue later with `--resume`.

## Tests

```
python -m unittest scrapers.scrapercity.test_table_scraper scrapers.storeleads.test_domain_enricher
```
