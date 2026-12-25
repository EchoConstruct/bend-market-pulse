"""Bend Morning Market Pulse: builds index.html from mortgage rates and Redfin Data Center CSVs."""
import csv
import html
import io
import json  # noqa: F401
import re
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone

ZIPS = ["97701", "97702", "97703"]
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id="
MND = "https://www.mortgagenewsdaily.com/mortgage-rates/mnd"
MND_PRODUCTS = [("30 Yr. Fixed", "30-yr fixed"), ("15 Yr. Fixed", "15-yr fixed"), ("30 Yr. FHA", "30-yr FHA"),
                ("30 Yr. VA", "30-yr VA"), ("30 Yr. Jumbo", "30-yr jumbo")]
REDFIN = "https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_data_center/"
MARKET = REDFIN + "housing_market/monthly/all_zips.csv"  # all residential
DROPS = REDFIN + "price_drops/monthly/all_zips.csv"


class Progress(io.RawIOBase):
    """Wrap a download and print megabytes received every 5 seconds."""

    def __init__(self, response, name):
        self.response, self.name = response, name
        self.total = int(response.headers.get("Content-Length") or 0) / 1e6
        self.done = 0
        self.start = self.last = time.monotonic()

    def readable(self):
        return True

    def readinto(self, buffer):
        count = self.response.readinto(buffer)
        self.done += count
        now = time.monotonic()
        if now - self.last >= 5 or (not count and self.total > 1):
            self.last = now
            mb = self.done / 1e6
            pct = f" of {self.total:,.0f} MB ({mb / self.total:.0%})" if self.total else " MB"
            speed = mb / max(now - self.start, 0.001)
            print(f"  {self.name}: {mb:,.0f}{pct}, {speed:.1f} MB/s", flush=True)
        return count

    def close(self):
        self.response.close()
        super().close()


def open_text(url):
    response = urllib.request.urlopen(url, timeout=120)
    name = url.split("=")[-1] if "fred" in url else url.split("redfin_data_center/")[-1]
    raw = io.BufferedReader(Progress(response, name), 1 << 20)
    return io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def mnd_rates():
    """Daily rates and 1-day change from the first rate table on the MND page."""
    request = urllib.request.Request(MND, headers={"User-Agent": "bend-market-pulse"})
    with urllib.request.urlopen(request, timeout=60) as response:
        page = html.unescape(response.read().decode("utf-8", "replace"))
    updated = re.search(r"Last Updated:\s*(\d{1,2}/\d{1,2}/\d{2})\b", page).group(1)
    as_of = datetime.strptime(updated, "%m/%d/%y").date()
    if (date.today() - as_of).days > 7:
        raise ValueError(f"MND rates are stale ({as_of})")
    rates = []
    for heading, name in MND_PRODUCTS:
        m = re.search(rf"<th>\s*{re.escape(heading)}\s*</th>\s*<td>\s*([\d.]+)%\s*</td>"
                      r"\s*<td[^>]*>\s*<span>\s*([+-]?[\d.]+)%", page)
        rate = float(m.group(1))  # AttributeError here means the page layout changed
        if not 1 < rate < 20:
            raise ValueError(f"Implausible {name} rate: {rate}")
        rates.append((name, rate, float(m.group(2))))
    return {"rates": rates, "span": "1 day", "as_of": str(as_of), "url": MND,
            "source": "Mortgage News Daily"}


def fred_rates():
    """Weekly Freddie Mac averages, with the change over 4 weeks."""
    rates, dates = [], []
    for series, name in (("MORTGAGE30US", "30-yr fixed"), ("MORTGAGE15US", "15-yr fixed")):
        with open_text(FRED + series) as f:
            rows = [(r["observation_date"], num(r[series])) for r in csv.DictReader(f)]
        rows = [r for r in rows if r[1] is not None]
        rates.append((name, rows[-1][1], rows[-1][1] - rows[-5][1]))
        dates.append(rows[-1][0])
    return {"rates": rates, "span": "4 wk", "as_of": min(dates),
            "url": "https://fred.stlouisfed.org/series/MORTGAGE30US", "source": "FRED / Freddie Mac (weekly)"}


def mortgage_rates():
    try:
        return mnd_rates()
    except Exception as error:  # network, HTTP or layout change
        print(f"MND unavailable ({error}); using FRED", flush=True)
        return fred_rates()


def zip_rows(url):
    """Stream a large CSV; return {zip: {period_end: row}} for our ZIPs only."""
    needles = [f'"{z}"' for z in ZIPS]
    found = {z: {} for z in ZIPS}
    with open_text(url) as f:
        header = next(csv.reader([f.readline()]))
        for line in f:
            if not any(n in line for n in needles):
                continue  # cheap skip before CSV parsing
            row = dict(zip(header, next(csv.reader([line]))))
            z = row["REGION NAME"]
            if z in found and row["REGION TYPE"] == "Zip" and row["IS SEASONALLY ADJUSTED"] == "false":
                found[z][row["PERIOD END"]] = row
    missing = [z for z in ZIPS if not found[z]]
    if missing:
        raise SystemExit(f"No rows for {missing} in {url}; keeping the old index.html")
    return found


def months_before(end, months):
    """Last day of the month `months` before the month-end date `end`."""
    d = date.fromisoformat(end).replace(day=1)
    index = d.year * 12 + d.month - 1 - months + 1
    return str(date(index // 12, index % 12 + 1, 1) - timedelta(days=1))


# label, column, source, value format, change type
METRICS = [
    ("Median days on market", "MEDIAN DAYS ON MARKET (DAYS)", "m", "{:.0f}", "days"),
    ("Active inventory", "INVENTORY", "m", "{:,.0f}", "pct"),
    ("Months of supply", "MONTHS OF SUPPLY", "m", "{:.1f}", "months"),
    ("Median sale price", "MEDIAN SALE PRICE NSA ($)", "m", "${:,.0f}", "pct"),
    ("Sale-to-list ratio", "AVERAGE SALE TO LIST RATIO (%)", "m", "{:.1f}%", "pts"),
    ("Active with price drops", "PERCENT ACTIVE WITH PRICE DROPS (%)", "d", "{:.1f}%", "pts"),
]


def delta(now, before, kind):
    if now is None or before is None or (kind == "pct" and not before):
        return None
    return (now / before - 1) * 100 if kind == "pct" else now - before


def arrow(change, kind, label):
    if change is None:
        return f'<span class="flat">{label} n/a</span>'
    shown = round(change, 0 if kind == "days" else 1)
    unit = {"days": "d", "pct": "%", "months": " mo", "pts": " pt"}[kind]
    cls, mark = ("up", "▲") if shown > 0 else ("down", "▼") if shown < 0 else ("flat", "■")
    digits = 0 if kind == "days" else 1
    return f'<span class="{cls}">{label} {mark} {abs(shown):.{digits}f}{unit}</span>'


def summarize(market, drops):
    """Use the newest period present for every ZIP so the ZIPs are comparable."""
    common = set.intersection(*(set(market[z]) for z in ZIPS))
    end = max(common)
    prior = {"MoM": months_before(end, 1), "YoY": months_before(end, 12)}
    data = {}
    for z in ZIPS:
        data[z] = []
        for label, col, src, fmt, kind in METRICS:
            rows = (market if src == "m" else drops)[z]
            now = num(rows.get(end, {}).get(col))
            changes = {k: delta(now, num(rows.get(p, {}).get(col)), kind) for k, p in prior.items()}
            data[z].append((label, now, fmt, kind, changes))
    return end, data


def takeaways(data):
    value = {z: {m[0]: m[1] for m in data[z]} for z in ZIPS}

    def best(label, pick):
        have = [z for z in ZIPS if value[z][label] is not None]
        return pick(have, key=lambda z: value[z][label]) if have else None

    out = []
    z = best("Median days on market", min)
    if z:
        out.append(f"<b>{z} is moving fastest:</b> median {value[z]['Median days on market']:.0f} days on market.")
    z = best("Months of supply", max)
    if z:
        out.append(f"<b>{z} has the most supply:</b> {value[z]['Months of supply']:.1f} months, "
                   "so buyers there have more to choose from.")
    z = best("Active with price drops", max)
    if z:
        ratio = value[z]["Sale-to-list ratio"]
        tail = f"; homes there close at {ratio:.1f}% of list" if ratio is not None else ""
        out.append(f"<b>Most price cuts in {z}:</b> "
                   f"{value[z]['Active with price drops']:.1f}% of listings reduced{tail}.")
    return out


def pacific_now():
    utc = datetime.now(timezone.utc)

    def sunday(month, nth):
        first = datetime(utc.year, month, 1, tzinfo=timezone.utc)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    dst = sunday(3, 2) + timedelta(hours=10) <= utc < sunday(11, 1) + timedelta(hours=9)
    local = utc - timedelta(hours=7 if dst else 8)
    return local.strftime("%b %d, %Y %I:%M %p ") + ("PDT" if dst else "PST")


def rate_box(name, rate, change, span):
    c = round(change, 2)
    cls, mark = ("up", "▲") if c > 0 else ("down", "▼") if c < 0 else ("flat", "■")
    return (f'<div class="rate"><small>{name}</small><strong>{rate:.2f}%</strong>'
            f'<span class="{cls}">{mark} {abs(c):.2f} pt / {span}</span></div>')


def render(rates, end, data):
    cards = ""
    for z in ZIPS:
        rows = ""
        for label, now, fmt, kind, changes in data[z]:
            shown = "n/a" if now is None else fmt.format(now)
            arrows = "".join(arrow(c, kind, k) for k, c in changes.items())
            rows += (f'<div class="metric"><span>{label}</span><strong>{shown}</strong>'
                     f'<div class="arrows">{arrows}</div></div>')
        cards += f'<section><h2>{z}</h2>{rows}</section>'
    items = "".join(f"<li>{t}</li>" for t in takeaways(data))
    start = date.fromisoformat(months_before(end, 3)) + timedelta(days=1)
    period = f"{start:%b %Y} – {date.fromisoformat(end):%b %Y}"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Bend Pulse">
<meta name="theme-color" content="#0f1216">
<title>Bend Morning Market Pulse</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:#0f1216;color:#e8eaed;font:16px/1.4 -apple-system,system-ui,sans-serif;
padding:calc(env(safe-area-inset-top) + 14px) 14px calc(env(safe-area-inset-bottom) + 20px);
max-width:520px;margin:auto;overflow-wrap:anywhere}}
h1{{font-size:1.25rem}} h2{{font-size:1.1rem;margin-bottom:4px}}
small,.note{{color:#9aa0a6;font-size:.78rem}}
.rates{{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}}
.rate,section{{background:#1a1f26;border-radius:14px;padding:12px;min-width:0}}
.rate strong{{display:block;font-size:1.6rem}} .rate span{{font-size:.75rem}}
section{{margin-top:12px}} li{{margin:6px 0 0 18px}}
.metric{{display:grid;grid-template-columns:1fr auto;gap:2px 8px;padding:8px 0;border-top:1px solid #2a313b}}
.arrows{{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:12px;font-size:.78rem}}
.up{{color:#4cd07d}} .down{{color:#ff6b6b}} .flat{{color:#9aa0a6}}
footer{{margin-top:14px}}
</style>
</head>
<body>
<header>
<h1>Bend Morning Market Pulse</h1>
<small>Last updated {html.escape(pacific_now())}</small>
<div class="rates">{"".join(rate_box(*r, rates["span"]) for r in rates["rates"])}</div>
<small>Rates: {rates["source"]}, {rates["as_of"]}</small>
</header>
<section><h2>Out-the-Door Takeaways</h2><ul>{items}</ul></section>
{cards}
<footer class="note">
Housing data: rolling 3 months, {period}, all residential. MoM compares with the window ending one month earlier.
Green = up, red = down (not good or bad). <br>
Sources: <a style="color:inherit" href="https://www.redfin.com/news/data-center/">Redfin</a>
(non-commercial use) and
<a style="color:inherit" href="{rates["url"]}">{rates["source"]}</a>.
</footer>
</body>
</html>
"""


def main():
    rates = mortgage_rates()
    print("Rates:", rates["source"], rates["as_of"], rates["rates"], flush=True)
    print("Streaming Redfin market file (~2 GB)...", flush=True)
    market = zip_rows(MARKET)
    print("Streaming Redfin price-drop file (~800 MB)...", flush=True)
    drops = zip_rows(DROPS)
    end, data = summarize(market, drops)
    page = render(rates, end, data)
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(page)
    print("Wrote index.html for period ending", end, flush=True)
    for z in ZIPS:
        print(z, [(m[0], m[1]) for m in data[z]], flush=True)


if __name__ == "__main__":
    main()
