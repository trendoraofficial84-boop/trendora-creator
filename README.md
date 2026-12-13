# Trendora Dashboard v1.0

A local-first product research and content workflow dashboard built with Python, Flask, SQLite, HTML, CSS and JavaScript.

## Features
- Save product research notes and source URLs.
- Create starter content drafts from local templates (no paid AI API required).
- Approve or reject drafts with a recorded decision.
- Schedule approved content in a manual publishing planner.
- Export approved drafts as CSV.
- Store data locally in `trendora.db`.

## Requirements
- Python 3.10 or newer
- Internet is not required after Flask is installed.

## Setup on Windows
1. Extract the ZIP.
2. Open the `trendora_dashboard` folder in VS Code.
3. Open Terminal in that folder.
4. Create a virtual environment:

   ```powershell
   py -m venv .venv
   .venv\Scripts\activate
   ```

5. Install dependencies:

   ```powershell
   pip install -r requirements.txt
   ```

6. Start the app:

   ```powershell
   python app.py
   ```

7. Open `http://127.0.0.1:5000` in your browser.

## Important safety and operating notes
- This is a local development app, not a production-secure public website.
- Keep it on your own computer. Do not expose the Flask development server to the public internet.
- There is no login system in this beginner version. Do not store passwords, payment details, private customer data or sensitive information.
- Draft generation uses a transparent local template, not an AI model.
- Product details, prices, ratings, stock and claims must be independently verified before publication.
- Use only images and text you created or have permission to use.
- No Amazon API, affiliate account, affiliate link creation, order placement or automatic social publishing is included.
- An eligible adult must handle any affiliate programme account and related legal/payment responsibilities while the creator is under 18.
- Scheduling is a planning tool only; it does not publish posts.

## Database
SQLite creates `trendora.db` automatically on first run. Tables:
- products
- content
- approvals
- schedules
- activity_logs

## Suggested next upgrades
1. Add editing and deletion with confirmation.
2. Add authentication before any deployment.
3. Add a proper AI provider only after reviewing API costs, privacy and age requirements.
4. Add official platform integrations only where the account owner is eligible and the platform authorizes the integration.
