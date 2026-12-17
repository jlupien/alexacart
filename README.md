# AlexaCart

Automate your grocery ordering: read your Alexa shopping list, match items to Instacart products using your saved preferences, review the proposed cart, and add everything with one click.

## How It Works

1. **Fetch** — Reads your Alexa "Grocery List" via Amazon's mobile app API
2. **Match** — Looks up each item in your preference database (aliases + ranked products)
3. **Search** — Searches Instacart's API for products on your store. Rank-1 preferred products that are in stock are auto-added to cart immediately — no waiting for review.
4. **Review** — Shows a table of proposed matches; auto-added items appear read-only, remaining items can be accepted or swapped
5. **Commit** — Adds remaining items to your Instacart cart and checks them off your Alexa list
6. **Learn** — Saves your corrections so future orders get smarter (deduplicates by product URL)

## Setup

### Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) package manager (`brew install uv` on macOS, `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"` on Windows)
- Google Chrome (used by nodriver for login automation)

### Install

```bash
git clone <repo-url> alexacart
cd alexacart
uv sync
```

### Configure

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

```
# Directory for database (preferences, order log) — default: ./data/
# Set to a synced folder (e.g. Dropbox) to share preferences across machines
DATA_DIR=

# Directory for login cookies and browser profiles — default: ./data/
# Always local per machine (do NOT sync this)
LOCAL_DATA_DIR=

ALEXA_LIST_NAMES=Grocery List,Shopping List
INSTACART_STORE=Wegmans

# When debugging, you can skip checking off list items
#SKIP_ALEXA_CHECKOFF=true

# Debug: clear cookies on order start to test the login workflow
# Amazon: clears data/cookies.json + nodriver profile (data/nodriver-amazon/)
# Instacart: clears data/instacart_cookies.json + nodriver profile (data/nodriver-instacart/)
#DEBUG_CLEAR_AMAZON_COOKIES=true
#DEBUG_CLEAR_INSTACART_COOKIES=true
```

| Variable | Description | Default |
|----------|-------------|---------|
| `DATA_DIR` | Where the SQLite DB is stored (preferences, aliases, order log). Set to a synced folder (e.g. Dropbox) to share preferences across machines. | `./data/` |
| `LOCAL_DATA_DIR` | Where login cookies and nodriver browser profiles are stored. Always local per machine. | `./data/` |
| `ALEXA_LIST_NAMES` | Comma-separated Alexa list names to pull items from. Use `Shopping List` for the built-in default list. | `Grocery List` |
| `INSTACART_STORE` | Instacart store to search (must match the store name on Instacart) | `Wegmans` |
| `SKIP_ALEXA_CHECKOFF` | Skip checking off items on the Alexa list after commit (useful for debugging) | `false` |
| `DEBUG_CLEAR_AMAZON_COOKIES` | Clear Amazon cookies + Chrome profile on each order start (forces re-login) | `false` |
| `DEBUG_CLEAR_INSTACART_COOKIES` | Clear Instacart cookies + Chrome profile on each order start (forces re-login) | `false` |

### Run

```bash
uv run python run.py
```

Open http://127.0.0.1:8000 in your browser.

### Run at Login (macOS)

Install a LaunchAgent so the server starts automatically when you log in:

```bash
bash scripts/install-launchagent.sh
```

The script will prompt for your password to configure log rotation via `newsyslog` (caps `data/alexacart.log` at 5 MB). You can skip it — the server still works, logs just won't rotate.

The server runs in the background at http://127.0.0.1:8000.

**Managing the agent** (without removing it):

```bash
# Stop
launchctl unload ~/Library/LaunchAgents/com.alexacart.plist

# Start
launchctl load ~/Library/LaunchAgents/com.alexacart.plist

# Restart
launchctl unload ~/Library/LaunchAgents/com.alexacart.plist && launchctl load ~/Library/LaunchAgents/com.alexacart.plist

# Restart + clear logs (truncates the log file in-place; no need to reopen in editor)
bash scripts/restart-launchagent.sh
```

**Remove entirely:**

```bash
bash scripts/uninstall-launchagent.sh
```

### Run at Login (Windows)

Use Task Scheduler to start the server automatically:

1. Open **Task Scheduler** (`taskschd.msc`)
2. Click **Create Task** (not "Create Basic Task")
3. **General** tab:
   - Name: `AlexaCart`
   - Check "Run only when user is logged on"
4. **Triggers** tab → New:
   - Begin the task: **At log on**
   - Specific user: your account
5. **Actions** tab → New:
   - Action: **Start a program**
   - Program/script: path to `uv.exe` (e.g. `C:\Users\YOU\.local\bin\uv.exe` — run `where uv` to find it)
   - Add arguments: `run python run.py`
   - Start in: path to your alexacart checkout (e.g. `C:\Users\YOU\Code\alexacart`)
6. **Settings** tab:
   - Uncheck "Stop the task if it runs longer than"
   - Check "If the task fails, restart every" → 1 minute, up to 3 times
7. Click **OK**

**Managing the task:**

```powershell
# Start
schtasks /Run /TN "AlexaCart"

# Stop
schtasks /End /TN "AlexaCart"

# Delete
schtasks /Delete /TN "AlexaCart" /F
```

## Usage

### Start an Order

1. Click "Start Order" on the home page
2. Chrome windows open — log into Amazon and Instacart if prompted (first time only; sessions persist across runs via nodriver Chrome profiles)
3. The app fetches your Alexa list and searches Instacart for each item. Your preferred products are at the top, if available.
4. Review the proposed matches — pick alternatives or paste a custom Instacart URL for the rest.
   Rows that look like a duplicate of another saved item show a yellow suggestion box:
   - **New item** rows (e.g. "lucky charm" when you have "lucky charms" saved, or whose top
     search result is a product you saved for another item): **Same thing — use its preferences**
     adds the Alexa text as an alias of that item and re-searches the row with its saved products,
     so no new duplicate item is created. If that item already has a row in the order, the two
     rows are combined: the existing row keeps its product choice and the larger quantity, and
     both Alexa entries get checked off.
   - **Known item** rows that look like a duplicate of another saved item: **Merge…** opens the
     merge preview in a new tab; when you merge, the review page refreshes the affected rows.
   - **Not the same** dismisses the suggestion (permanently, for known items).
5. Click "Add Remaining to Cart" — live progress updates show each item being added to your cart and checked off the Alexa list.
   Rows with the same Instacart product are added once, using the largest quantity, and each is checked off.

### Manage Preferences

Visit `/preferences` to:

- Add grocery items with aliases (e.g., "skim milk" = "fat free milk")
- Rank preferred products per item (the app tries #1 first, falls back to #2, etc.)
- Filter the list by item name, alias, or product name
- Merge two items ("Merge…" on any item card)

The same Instacart product is never saved twice under one item: products are
matched by Instacart product ID (so `…?retailerSlug=wegmans` and the bare URL
are the same product, even if Instacart renamed it). Any such duplicates already
in the database are collapsed at startup, keeping the higher-ranked copy.

Visit `/preferences/duplicates` to review items that look like duplicates —
items that share a preferred product, have the same name modulo plurals and
punctuation ("lucky charm" / "lucky charms"), near-identical spellings
("lesser" / "lester eagle popcorn"), or one name contained in the other.
For each pair you can:

- **Merge…** — opens a side-by-side preview showing both items' current
  rankings and an editable merged ranking. Each product is tagged with where it
  came from (e.g. `A #2`, `B #1`); reorder by dragging or with the arrows, drop
  products you don't want, or start from a preset (A's order first, B's order
  first, alternate). Products in both items are listed once. Nothing changes
  until you click **Merge**. The removed item's name and aliases become aliases
  of the kept item, and its order history is re-pointed.
- **Not duplicates** — hides the pair permanently (undo from the
  "Marked as not duplicates" list at the bottom of the page).

### Order History

Visit `/order/history` to see past orders and which items were corrected. You can delete individual sessions or clear all history.

### Settings

Visit `/settings` to:

- Check Amazon and Instacart login status
- Validate Amazon cookies against the real API
- Log out of Amazon or Instacart (clears cookies + Chrome profile)
- View DB stats and current config
- Shut down the server

## Architecture

- **FastAPI** + **Jinja2** + **htmx** — server-rendered UI with dynamic updates
- **SQLite** via **SQLAlchemy** — preference database (aliases, ranked products, order log)
- **httpx** — direct HTTP calls to Instacart's GraphQL API (product search, add-to-cart) and Amazon's Alexa Shopping List API
- **nodriver** — undetectable Chrome automation for login/cookie extraction on both Amazon and Instacart (bypasses bot detection)
- **SSE** — real-time progress updates during search and commit phases

## File Structure

```
alexacart/
├── run.py                    # Entry point
├── alexacart/
│   ├── app.py                # FastAPI app factory
│   ├── config.py             # Settings from .env
│   ├── db.py                 # SQLAlchemy setup
│   ├── models.py             # ORM models
│   ├── nodriver_patch.py     # Compatibility patches for newer Chrome versions
│   ├── alexa/                # Amazon/Alexa integration
│   │   ├── auth.py           # Cookie management (OAuth device registration + nodriver)
│   │   └── client.py         # Alexa list API client (httpx)
│   ├── instacart/
│   │   ├── auth.py           # Cookie extraction via nodriver
│   │   └── client.py         # Instacart GraphQL API client (httpx)
│   ├── matching/
│   │   ├── matcher.py        # Alias resolution + preference lookup
│   │   ├── duplicates.py     # Possible-duplicate detection
│   │   └── merge.py          # Merging two grocery items
│   ├── routes/
│   │   ├── order.py          # Order flow endpoints
│   │   ├── preferences.py    # Preference CRUD, duplicates, merge
│   │   └── settings.py       # Settings + server shutdown
│   ├── templates/            # Jinja2 templates
│   └── static/               # CSS + JS
├── scripts/
│   ├── install-launchagent.sh   # Install macOS LaunchAgent (start at login)
│   ├── restart-launchagent.sh  # Restart agent + clear log (dev helper)
│   └── uninstall-launchagent.sh # Remove LaunchAgent
└── data/                     # Runtime data (gitignored)
```
