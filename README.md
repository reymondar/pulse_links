# News Pulse

A Python script that aggregates and filters cryptocurrency and blockchain news from various RSS feeds, focusing on staking, restaking, validators, and institutional developments. The script posts curated news digests to Slack channels.

## Features

- **Strict Relevance Filtering**: Focuses on staking, restaking, validators, and institutional crypto news
- **Price Action Filtering**: Automatically excludes price-related content to focus on fundamental developments
- **Smart Deduplication**: Prevents duplicate content across multiple sources
- **Categorized Output**: Organizes news into logical categories (LST/LRT, Exchanges, Regulatory, etc.)
- **Slack Integration**: Posts formatted news digests to Slack channels
- **Configurable Sources**: Supports extensive RSS feed lists and custom HubSpot CSV imports

## Setup

### Environment Variables

Required:
- `SLACK_BOT_TOKEN`: Slack Bot User OAuth Token (starts with "xoxb-...")
- `SLACK_CHANNEL_ID`: Channel ID to post into (e.g., "C0123ABCD")

Optional:
- `PULSE_TIMEZONE`: Timezone for date grouping (default: "Europe/London")
- `PULSE_INTERVAL_HOURS`: How often to run in autorun mode (default: 6)
- `PULSE_SEEN_HISTORY_DAYS`: De-dupe window for URLs/titles (default: 21)
- `PULSE_AUTORUN`: Set to "1" to run continuously; otherwise runs once
- `PULSE_DEBUG`: Set to "1" for verbose logging
- `PULSE_USE_NITTER`: Set to "1" to rewrite Twitter links via Nitter
- `PULSE_HUBSPOT_CSV`: Path to CSV file with additional domains to monitor

### Quick Start

1. **Set up environment variables:**
   
   **Option A: Using .env file (Recommended)**
   ```bash
   # Copy the example file
   cp .env.example .env
   
   # Edit .env with your actual credentials
   # SLACK_BOT_TOKEN="xoxb-..."
   # SLACK_CHANNEL_ID="C0123ABCD"
   ```
   
   **Option B: Using export commands**
   ```bash
   export SLACK_BOT_TOKEN="xoxb-..."
   export SLACK_CHANNEL_ID="C0123ABCD"
   ```

2. **Run the script:**
   ```bash
   python news_pulse.py
   ```

3. **For continuous operation:**
   ```bash
   # Add to .env file: PULSE_AUTORUN=1
   # Or export: export PULSE_AUTORUN=1
   python news_pulse.py
   ```

## Dependencies

- feedparser
- requests
- pytz
- python-dateutil
- python-dotenv (for .env file support)

Install with:
```bash
pip install feedparser requests pytz python-dateutil python-dotenv
```

## News Sources

The script monitors RSS feeds from:
- Major crypto media outlets (CoinDesk, The Block, etc.)
- Protocol official blogs (Ethereum, Solana, etc.)
- Staking providers and validators
- Exchanges and custody providers
- Regulatory bodies
- Reddit communities

## Configuration

You can customize the script by modifying:
- RSS feed lists in the source code
- Relevance keywords and filters
- Category mappings
- Preferred domain rankings
- Slack message formatting

## License

This is a personal-use version of the original script with company-specific branding removed.
