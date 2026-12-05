#!/usr/bin/env python3
"""
Updates the "median sale price" stat on each DFW city landing page from
Redfin's public city-level housing market data.

Redfin retired the old static bulk-download file this script used to read
(city_market_tracker.tsv000.gz on S3 — it now 403s for everyone) and
replaced it with an interactive "Data Center" download tool at
https://www.redfin.com/news/data-center/downloads/ that generates a
filtered CSV client-side when you pick a geography type and date range and
click "Download Data". There's no plain file URL or documented API behind
it (confirmed by watching the network traffic a real click produces), so
this script drives a real (headless) browser with Playwright to click
through that tool exactly like a person would, and reads whatever CSV
comes out the other end.

How it works:
  1. Launches headless Chromium via Playwright and opens the Redfin Data
     Center Downloads page.
  2. On the "Housing Market Tracker" card: selects "Cities" as the
     geography type and "All Cities" as coverage, leaves the end of the
     date range at whatever the page itself already defaults it to (the
     latest period Redfin has actually published — trying to compute that
     date ourselves is exactly the kind of guess that breaks when their
     publishing lag shifts), and only pulls the start of the range in a
     few months to keep the download smaller/faster.
  3. Clicks "Download Data" (confirming the one-time "Tips for using this
     data" modal if it appears) and captures the resulting CSV download.
  4. For each city listed in cities.json, finds the most recent row where
     REGION TYPE == "City" and REGION NAME matches that city's
     redfin_region (e.g. "Southlake, TX").
  5. Rewrites the content between the "AUTO:PRICE:START" / "AUTO:PRICE:END"
     HTML comments in that city's page with the new price and the month
     it's as of.

This script only edits text between those two markers — nothing else on the
page is touched. If a city can't be found in the data (name mismatch, schema
change upstream, etc.) it's skipped and reported, not guessed at.

Requires: pip install playwright && playwright install --with-deps chromium

Run manually to test:
    python3 update_city_stats.py --cities-dir ../../..
"""

import argparse
import csv
import json
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

DOWNLOADS_URL = "https://www.redfin.com/news/data-center/downloads/#card-housing_market"

MARKER_START = "<!-- AUTO:PRICE:START -->"
MARKER_END = "<!-- AUTO:PRICE:END -->"

MONTH_ABBR = ["Jan.", "Feb.", "Mar.", "Apr.", "May", "June", "July",
              "Aug.", "Sept.", "Oct.", "Nov.", "Dec."]


def _months_back(year, month, back):
    """Returns (year, month) for `back` months before year/month."""
    total = year * 12 + (month - 1) - back
    return total // 12, total % 12 + 1


def _download_csv(dest_path):
    """
    Drives Redfin's Data Center download tool in a headless browser and
    saves the resulting "Housing Market Tracker" CSV (geography: Cities,
    coverage: All Cities) to dest_path. Raises on failure — there's no
    sensible fallback if the site's UI has changed shape.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch()
        # A realistic desktop UA + viewport: some sites serve a stripped-down
        # or blocked experience to the default Playwright/headless signature.
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1366, "height": 2200},
        )
        page = context.new_page()
        try:
            page.goto(DOWNLOADS_URL, wait_until="load", timeout=60000)

            # Best-effort cookie-banner dismissal; don't fail the run if the
            # banner isn't there or its markup has changed.
            try:
                page.get_by_role("button", name=re.compile("close", re.I)).first.click(timeout=5000)
            except Exception:
                pass

            card = page.locator("#card-housing_market")
            # Make sure the card's controls have actually mounted (the page
            # hydrates its download cards client-side) before touching them.
            card.locator("select").first.wait_for(state="visible", timeout=45000)

            card.locator("select").nth(0).select_option("city")  # geography type
            card.locator("select").nth(1).select_option("all")  # coverage

            # Leave the end-of-range selects (nth(4)/nth(5)) untouched — the
            # page already defaults them to the latest period Redfin has
            # actually published, which is exactly what we want and isn't
            # something worth re-deriving (and risking getting wrong) here.
            # Only pull the start of the range back a few months from that
            # same default, so the file stays small without ever picking an
            # end date the UI considers invalid.
            end_month = int(card.locator("select").nth(4).input_value())
            end_year = int(card.locator("select").nth(5).input_value())
            start_year, start_month = _months_back(end_year, end_month, 3)
            card.locator("select").nth(2).select_option(f"{start_month:02d}")  # start month
            card.locator("select").nth(3).select_option(str(start_year))  # start year

            with page.expect_download(timeout=180000) as download_info:
                card.locator("button.btn-download").click()
                # A one-time "Tips for using this data" modal can appear first;
                # confirm it if so, otherwise this is a no-op.
                try:
                    page.locator("button.tips-download-btn").click(timeout=8000)
                except Exception:
                    pass
            download = download_info.value
            download.save_as(str(dest_path))
        except Exception:
            # Leave a screenshot + the page's HTML behind so a failure here
            # (Redfin changed their UI, is blocking this request, etc.) can
            # actually be diagnosed from the workflow's uploaded artifact
            # instead of guessed at. Written next to the cwd (not under
            # dest_path's tempdir, which gets wiped as soon as this
            # exception unwinds past its `with` block).
            try:
                page.screenshot(path="redfin_debug.png", full_page=True)
                Path("redfin_debug.html").write_text(page.content(), encoding="utf-8")
            except Exception:
                pass
            raise
        finally:
            browser.close()


def fetch_latest_prices(target_regions):
    """
    Downloads the current Redfin "Housing Market Tracker" CSV (via the
    headless-browser flow above) and returns, for each requested
    "City, ST" region, the most recent (period_end, median_sale_price)
    found for REGION TYPE == "City".
    """
    wanted = set(target_regions)

    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / "redfin_city_market_tracker.csv"
        print("Downloading Redfin's city market tracker CSV via headless browser ...", file=sys.stderr)
        _download_csv(csv_path)
        size = csv_path.stat().st_size
        print(f"Downloaded {size:,} bytes, scanning ...", file=sys.stderr)

        best = {}  # region -> (period_end date, median_sale_price, homes_sold)
        with csv_path.open(newline="", encoding="utf-8", errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if (row.get("REGION TYPE") or "").strip() != "City":
                    continue
                region = (row.get("REGION NAME") or "").strip()
                if region not in wanted:
                    continue

                period_end_raw = row.get("PERIOD END")
                price_raw = row.get("MEDIAN SALE PRICE NSA ($)")
                if not period_end_raw or not price_raw or price_raw == "NA":
                    continue
                try:
                    period_end = datetime.strptime(period_end_raw[:10], "%Y-%m-%d")
                    price = float(price_raw)
                except ValueError:
                    continue

                try:
                    homes_sold = float(row.get("HOMES SOLD") or 0)
                except ValueError:
                    homes_sold = 0

                prev = best.get(region)
                # Redfin's data can carry more than one region row with the
                # same "City, ST" name (distinct REGION IDs for same-named
                # places). Prefer the most recent period; break ties on
                # whichever row reflects more actual sales.
                if prev is None or period_end > prev[0] or (
                    period_end == prev[0] and homes_sold > prev[2]
                ):
                    best[region] = (period_end, price, homes_sold)

    return {region: (period_end, price) for region, (period_end, price, _) in best.items()}


def format_stat_block(period_end, price, indent):
    month_label = f"{MONTH_ABBR[period_end.month - 1]} {period_end.year}"
    price_label = f"${price:,.0f}"
    return (
        f"{indent}{MARKER_START}\n"
        f"{indent}<div class=\"val\">{price_label}</div>\n"
        f"{indent}<div class=\"sub\">Redfin, {month_label}</div>\n"
        f"{indent}{MARKER_END}"
    )


def update_file(path, period_end, price):
    original = path.read_text(encoding="utf-8")
    pattern = re.compile(
        r"([ \t]*)" + re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END),
        re.DOTALL,
    )
    match = pattern.search(original)
    if not match:
        print(f"  [skip] {path.name}: no AUTO:PRICE markers found", file=sys.stderr)
        return False

    indent = match.group(1)
    replacement = format_stat_block(period_end, price, indent)
    updated = pattern.sub(replacement, original, count=1)

    if updated == original:
        print(f"  [no change] {path.name}: already up to date", file=sys.stderr)
        return False

    path.write_text(updated, encoding="utf-8")
    print(f"  [updated] {path.name}: ${price:,.0f} as of "
          f"{MONTH_ABBR[period_end.month - 1]} {period_end.year}", file=sys.stderr)
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cities-dir", default=".",
                         help="Directory containing the city HTML pages (default: current dir)")
    parser.add_argument("--config", default=str(Path(__file__).with_name("cities.json")),
                         help="Path to cities.json")
    args = parser.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    cities = config["cities"]
    target_regions = [c["redfin_region"] for c in cities]

    prices = fetch_latest_prices(target_regions)

    any_changed = False
    missing = []
    print("\nResults:", file=sys.stderr)
    for city in cities:
        region = city["redfin_region"]
        file_path = Path(args.cities_dir) / city["file"]

        if region not in prices:
            missing.append(region)
            print(f"  [missing] {region}: not found in Redfin data "
                  f"(schema or name may have changed)", file=sys.stderr)
            continue

        if not file_path.exists():
            print(f"  [missing file] {file_path}", file=sys.stderr)
            continue

        period_end, price = prices[region]
        if update_file(file_path, period_end, price):
            any_changed = True

    if missing:
        print(f"\n{len(missing)} of {len(cities)} cities not found in this month's "
              f"data: {', '.join(missing)}. Nothing was changed for those pages.",
              file=sys.stderr)

    # Signal to the calling workflow whether anything changed.
    print("changed=true" if any_changed else "changed=false")


if __name__ == "__main__":
    main()
