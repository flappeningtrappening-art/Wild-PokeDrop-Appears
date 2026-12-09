# PokePing

A personal Pokémon TCG restock alert bot for southern New Mexico — Tularosa, Alamogordo and Las Cruces. It watches Target, Walmart, Best Buy, GameStop and Pokémon Center, pings Discord when something is really in stock, says what the price means against live TCGplayer data, and shows the stores near home on a map.

It exists to help a collector get product at fair prices ahead of resellers: confirmed restock alerts within about a minute, a price check so you know whether a listing is a good deal, the nearest open store, and a route around the Las Cruces shops.

Site: <https://flappeningtrappening-art.github.io/Wild-PokeDrop-Appears/> (Map, Route, ETBs, 30th guide). `map_url` in `config/search_config.json` is the address every alert links to.

## How an alert is decided

- **In stock is what matters.** Price never blocks an alert; it only changes what the alert says.
- **Unknown is never in stock.** A bot wall (even one that answers HTTP 200), a 403/429, a timeout, a disabled placeholder button or a missing signal is stored as unknown and never alerts.
- **The page's own signal beats generic data.** GameStop's `data-available` flag overrides its JSON-LD (which says `InStock` for items that are not). A disabled "Add to cart" button (Target's loading placeholder) is not stock.
- **Proof is stated.** *Verified* means the page's own flag or structured data says in stock; *Likely* means only cart or pickup wording was found.
- **New listings alert once**, only if the first reading is in stock, at most 5 per run (a summary covers the rest).
- **A reseller is not a restock.** Best Buy shows an enabled "Add to cart" for third-party marketplace sellers ("Sold & shipped by Shopville Inc", "More options from Marketplace sellers $94.99 - $155.94") even when Best Buy itself has none. Measured on 2026-10-04: every Best Buy "in stock" reading so far (Chaos Rising, Perfect Order, Pitch Black) was a reseller at about twice retail. A reading counts as in stock only when the seller is the store itself or the page names no seller (`bot/sellers.py`), so a first-party restock is never missed; a reseller-only page is recorded as out of stock with reason `marketplace_only`.
- **Something in stock is checked often.** Calm products are read every few cycles (Best Buy pages every ~10 minutes), but once a page is in stock it is re-read at the hot rhythm (every cycle over HTTP, about every 2 minutes in the browser), so it stays on Live online (hidden after 5 minutes without a check) and a sell-out shows quickly.
- **One alert per stay in stock.** After an alert the item is disarmed. It can alert again only after confirmed out-of-stock readings lasting 20 minutes (`rearm_minutes`); unknown readings (blocked or half-loaded pages) never re-arm it, so a flickering page cannot ping twice for the same stay.
- **One listing, one URL.** Fragments, query strings and trailing slashes are dropped, so a product linked several ways is not counted several times.
- **Repeat alerts are cooled down** per listing, and a blocked check can never suppress a later real restock.

## The Discord alert

One embed per alert, coloured by the price verdict, with `@everyone` in the message when `DISCORD_PING` is on:

| Part | Example |
| --- | --- |
| Title | `🟢 IN STOCK · GameStop` (`🆕 NEW LISTING IN STOCK`, `🧪 TEST ALERT`) |
| Product | the name, as a bold hyperlink (no giant image preview) |
| Verdict | `BUY: LOW`, `FAIR PRICE`, `ABOVE MARKET`, or `AT RETAIL` / `ABOVE MSRP` when no market price exists |
| Fields | price, retail (and `above MSRP (+70%)`), TCGplayer market with its age, proof, links: **Product page**, **Add to cart** (Walmart and Best Buy only: tapping it puts the item in your cart, you check out yourself), **Map**, **TCGplayer price** |

The verdict compares the listed price with the live TCGplayer market price: 10% or more under is `BUY: LOW`, within 10% is `FAIR PRICE`, more than 10% over is `ABOVE MARKET`. The market price is looked up by product name (`bot/advisor.py`), cached in `docs/market.json` and never older than 10 minutes when an alert is sent. If TCGplayer cannot be reached the alert simply omits the comparison.

Blind-spot notices (below) use the same card style.

## What the bot can and cannot see

Measured from GitHub's runner. The map's status lamps show the live state and explain each one on hover.

| Retailer | Reading? | Why |
| --- | --- | --- |
| GameStop | yes | its page carries its own availability flag |
| Walmart | sometimes | redirects automated visitors to a robot check ("Robot or human?"); read whenever it lets the bot in |
| Target | no | server page shows a disabled placeholder; real stock comes from a captcha-protected API |
| Best Buy | spotty | read in a real browser; its bot defence serves an empty page about half the time (an empty page is "unknown", never "in stock"; a half-loaded page is reloaded once, a robot wall never is), and only the store's own offers count, not marketplace resellers |
| Pokémon Center | no | 403 or a robot check |

A retailer that cannot be read looks exactly like "nothing in stock", so each run records per-retailer counts in `docs/health.json`. After 24 hours unreadable the bot posts one **BLIND SPOT** notice, and one **RECOVERED** notice when it can read again. Listings never readable for 7 days are pruned (seed URLs stay).

## The site (`docs/`, served by GitHub Pages)

- **Map**: live online hits (one compact row each, with price and nearest store), stores sorted by distance from home, click a card to zoom to its pin, closed stores in red, status lamps for each retailer.
- **Route**: the fixed Las Cruces run with real road miles and drive minutes (OSRM), live open/closed status and weekly hours.
- **30th guide**: every 30th Celebration product with live TCGplayer market price, premium over MSRP, target buy price, verdict, and the real top chase cards.

Open/closed comes from each store's weekly schedule in `docs/stores.json` (`hours`, with `hours_source` and `hours_checked`), read in Mountain time by one shared reader in `docs/js/common.js`; the pages re-read the clock every 15 seconds so a store flips at its opening and closing minute. A store whose schedule cannot be read shows "Hours?", never "Open".

**Add to cart links.** Walmart's is built from the item id in the product URL. Best Buy's needs the 7-digit SKU (its product codes such as `JJG2TL8XCJ` are rejected as "Invalid SKU"): the browser reader takes it from the page and the watcher remembers it in `state.json`; `bestbuy_skus` in `config/search_config.json` holds the ones verified against Best Buy's own `/sku/` pages. Target, GameStop and Pokémon Center publish no such link, so their alerts use the product page's own button.

Every script and stylesheet link in `docs/*.html` carries a content hash (`js/common.js?v=1a2b3c4d`) so a browser can never pair an old script with a new page. After changing anything in `docs/js` or `docs/css`, run `python tools/stamp_assets.py` (the tests fail if you forget).

Home is hard-set in `docs/stores.json`. Store pins come from each store's own OpenStreetMap record where one exists (otherwise the exact street-address point), and `pin_source` says which; `tools/check_pins.py` re-checks them.

## How it runs

`.github/workflows/monitor.yml` runs the tests on every push and pull request, and, separately and without waiting for them, one long-lived watcher job (`bot/monitor_loop.py`, about 55 minutes) on manual dispatch that starts its own successor. The tests gate code changes only: a scheduled run that waited for them left nobody watching for about three minutes an hour, and a data-dependent test failure there once silenced every alert for two weeks. GitHub's cron is best effort (measured median gap between scheduled runs was 239 minutes), so the job polls inside itself every 30 seconds and the cron is only a safety net.

A cron hit no longer starts the 55-minute watcher: it runs one short job (`ensure`) that calls `tools/ensure_watcher.py`, which starts a watcher only when none is running or queued. That job has its own concurrency group (`pokeping-restart`), because the watcher's group holds one *pending* run and the watcher's own hand-over would replace a queued cron run with itself. **Why no scheduled run had ever fired before 2026-12-08:** a duplicate `BESTBUY_API_KEY` key in this file made it unparseable, so GitHub rejected every run and never registered the cron at all. `tests/test_accuracy.py` now fails on a duplicate key in any workflow.

If a watcher job is killed outright (a lost runner, the job timeout) its hand-over step never runs, so `watchdog.yml` runs whenever any monitor run ends and `tools/ensure_watcher.py` starts a watcher if none is running or queued. Hand-over, watchdog and the cron's `ensure` job are three independent ways the watcher comes back.

The watcher runs in its own concurrency group (`pokeping-watcher`), separate from the test runs on push and PR, and the cron's `ensure` job has a group of its own (`pokeping-restart`). GitHub keeps only one *pending* run per group, so when the watcher shared a group with the test runs, every merge to `main` replaced the watcher's queued handover and the chain broke until the next cron hit (the data went stale after each merge).

Each cycle checks the seed and recently readable listings, refreshes the live-hit list and announces new listings. Every 10th cycle also searches by keyword for new listings and refreshes market prices, and about every 20 cycles the 30th guide prices refresh from TCGplayer. State is committed every 5 minutes as a heartbeat (even when nothing changed, so the site's "checked N min ago" stays current) and at once when the live-hit list changes. On an always-on machine, `python bot/monitor_loop.py` does the same.

| Workflow | Purpose |
| --- | --- |
| `monitor.yml` | tests on every PR and push (they gate code, not the watcher); the watcher on manual dispatch; on the cron only the restart check |
| `30th-prices.yml` | hourly fallback refresh of the 30th guide prices |
| `snapshot.yml` | manual: saves the retailer pages exactly as the runner receives them |
| `watchdog.yml` | whenever a monitor run ends: starts a watcher if none is running or queued |
| `bestbuy-api-check.yml` | manual: asks Best Buy's official API about every known SKU (needs the `BESTBUY_API_KEY` secret) |
| `walmart-api-check.yml` | manual: asks Walmart's Affiliate API about every known item id (needs the `WALMART_*` secrets) |
| `verify-deployed.yml` | after every Pages build: loads the live site in a real browser and checks it works and matches the repo (`tools/verify_deployed.py`) |
| `reader-probe.yml` | manual: shows what the browser reader sees on Best Buy from a runner |
| `test-alert.yml` | manual: posts clearly labelled TEST alerts and prints Discord's answer |

Secrets: `DISCORD_WEBHOOK_URL` (required for alerts), `DISCORD_PING=true` (optional, adds `@everyone`), `BESTBUY_API_KEY` (optional; the monitor job passes it to the watcher, which then reads Best Buy from its official API), and `WALMART_CONSUMER_ID` + `WALMART_PRIVATE_KEY` (+ `WALMART_KEY_VERSION`, usually `1`, and the optional `WALMART_PUBLISHER_ID`) for Walmart's official API. With none of them set, every manual workflow that needs one fails loudly on purpose rather than pretending to have run.

## Best Buy's official API (recommended)

Best Buy publishes a free product API that answers "can this be ordered online right now?" for its own stock, with no browser and no bot wall in the way. With a key, the watcher asks it for every known SKU in one request each cycle and uses the browser only for products it does not cover (or if the API is down).

1. Go to developer.bestbuy.com, **Get API Key**, sign up with your email, and activate the key from the email.
2. Add it as a repository secret named `BESTBUY_API_KEY` (GitHub > Settings > Secrets and variables > Actions, or `gh secret set BESTBUY_API_KEY`).
3. Run the **Best Buy API check** workflow once: it prints what the API says for each known SKU and lists the Pokemon products Best Buy has, so more SKUs can go into `bestbuy_skus` in `config/search_config.json`. The key is never printed.

**Heads-up (learned 2026-10-05):** Best Buy's developer portal refuses personal addresses ("Free email and .edu addresses are not allowed at this time"), so a Gmail account cannot get a key; it needs an address on a company or personal domain. Until one exists, Best Buy alerts come from the browser reader and the email route below. A product counts as in stock only when the API says it can be ordered online **and** its ordering status is exactly "Available"; sold-out and coming-soon statuses are out of stock, and anything unrecognised is unknown (never an alert). Without a key nothing changes: Best Buy is read in a browser as before.

## Walmart's official API (the only way past its wall)

Walmart answers `/blocked` (a "Robot or human?" page) to this project's runner for most listings, and no amount of reader work changes that: it is Walmart refusing the request, and the repo's rule is that a wall is respected rather than solved. Walmart's own Affiliate Marketing API answers "is this item buyable right now?" for an item id, with price, and it is not behind the wall.

It does **not** hand out a plain key: you need a Walmart I/O account (`walmart.io`), an application, and an RSA key pair. The request signs `consumerId`, a millisecond timestamp and the key version, each on its own line, with RSA-SHA256 and `WM_*` headers, so the private key has to live in a secret.

1. Create the account and an application at walmart.io, follow `walmart.io/key-tutorial` to make the key pair, and upload the **public** key in the application's production environment. Walmart then shows a **consumer id**; note it and the **key version** (usually `1`).
2. Add the secrets: `WALMART_CONSUMER_ID`, `WALMART_PRIVATE_KEY` (the whole private key, `BEGIN … END` lines included) and, when it is not `1`, `WALMART_KEY_VERSION`. `WALMART_PUBLISHER_ID` is optional: it is your Impact Radius id and only tags the returned links with your affiliate id.
3. Run the **Walmart API check** workflow once (`walmart-api-check.yml`). It prints the signature status, the HTTP answer and what the API says about every known item id, so the keys are proved before the watcher relies on them. A wrong consumer id, key version or uploaded public key shows as HTTP 401/403; a private key that cannot be read is named as such. The private key and the signature are never printed.
4. Nothing else to switch on: when both `WALMART_CONSUMER_ID` and `WALMART_PRIVATE_KEY` are present the watcher asks the API for every known item id each cycle (20 ids per request) and reads item 15718673510 and friends from it instead of loading Walmart pages and their wall. `bot/walmart_api.py` is never given a page fallback: an id the API does not know is read the old way.

An item counts as in stock only when the API says it can be bought online **and** its stock is exactly `Available`; anything unrecognised is unknown, and unknown never alerts. The private key and the signature are never printed or put in a URL.

**Not the same thing:** the other Walmart I/O services are for *sellers* (Marketplace Seller, Drop Ship, Warehouse Supplier, and the Content Provider API - all about feeding a partner's own catalogue and orders into Walmart.com, and all needing a business/seller relationship), or subscription-based (Inbound Shipments, Order Fulfillment). They cannot read retail stock for an individual, so the Affiliate Marketing API above is the one to apply for.

## Repository layout

```text
bot/        everything that runs: monitor, loop, advisor, notify, new-listing and live-hit steps, 30th price updater, accuracy maths
config/     search_config.json: keywords, seed URLs, retail price (MSRP) rules, market-search rules
data/       state.json (what the bot has seen), ground_truth.json (human-checked outcomes for measuring accuracy)
docs/       the site and the public JSON it reads: stores, alerts, health, market, 30th prices
tools/      pin checker, page snapshotter, test-alert sender
tests/      Python and Node tests, plus captured real retailer and TCGplayer responses in tests/fixtures
.github/    workflows
```

## Testing

```bash
pip install -r requirements.txt
python tests/test_accuracy.py     # detection, health, advisor, embeds, loop, pins, site structure
node tests/web/common.test.js     # the page helpers
python tests/test_end_to_end.py   # a restock goes through the real watcher code to a (local) Discord webhook and onto the real site in Chromium
```

The end-to-end test stages a restock at Target, Walmart, Best Buy and GameStop and checks that Discord and Live online agree (title, price, link), that nothing pings twice for the same stay (even through a blocked reading), that a sell-out clears Live online, and that Pokémon Center is shown as "can't read" and never alerts. CI runs it on every PR.

Tests run against captured real responses (retailer pages, TCGplayer searches), and the habit is to prove a check can fail: change one thing, watch the right test fail, restore it. Never trust a check that cannot fail.

## Measuring accuracy

`bot/accuracy.py` computes precision, recall, F1 and detection latency from `data/ground_truth.json`. Record what you actually saw when you clicked an alert (retailer, URL, alert type, whether it was purchasable, when). Never label an event from the bot's own prediction; the point is independent ground truth.

## Credits

This install is built on **[pokemon-alert-bot](https://github.com/poncema4/pokemon-alert-bot)** by **Marco Ponce** ([@poncema4](https://github.com/poncema4)). The architecture, the watcher loop, the browser reader, the Discord embeds and the accuracy harness are his work. What changed here is the focus (Tularosa, Alamogordo and Las Cruces instead of North Jersey), the store list and its hand-checked hours, the clocks, and the visual design.

The upstream project ships **without a license file**, which by default means its author keeps all rights and grants nothing beyond what GitHub's terms allow — reading it and forking it on GitHub. This repository is a modified copy kept with that attribution for one person's use. It is not offered, sold or licensed for reuse, and its code is not mine to distribute. Anyone who wants to build on the original should ask its author first.

Not affiliated with, endorsed by or sponsored by The Pokémon Company, Nintendo, or any of the retailers it watches. Store names, product names and prices belong to those companies.
