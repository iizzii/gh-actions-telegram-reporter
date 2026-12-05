# GitHub Actions Telegram Reporter

Sends a daily IST summary of GitHub Actions workflow runs for `DEVizzi` and `iizzii` to Telegram.

## Setup
1. Create a new GitHub repository and push this folder.
2. In **Settings → Secrets and variables → Actions**, add:
   - `TELEGRAM_BOT_TOKEN` (same bot token as `auto-recap-studio`)
   - `TELEGRAM_CHAT_ID` (same chat ID as `auto-recap-studio`)
   - `GH_PAT` *(optional)*: GitHub personal access token for private repos / higher rate limits.
3. Run manually via **Actions → Daily GitHub Actions Telegram Report → Run workflow**, or let it run daily at 9:00 PM IST (`30 15 * * *`).
