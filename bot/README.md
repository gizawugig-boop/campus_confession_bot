# Campus Confession Bot

A Telegram bot built with Python, FastAPI, and a webhook for Render. The interaction design follows the reference screenshots in `../Images`: command menu, confession preview and categories, editable profiles, help, rules, and privacy information.

## What it does

- `/confess` (also `/submit`) guides a student through writing and previewing a confession, then selecting 1–3 categories before moderator review.
- `/start` displays the CC Confessions welcome message and a persistent reply keyboard with Confess, Profile, and Help buttons.
- A moderator must approve each confession before it is posted to the public channel.
- Each approved channel post has a red **View/Add Comments** button that opens the confession's page in the bot. From there, users can add anonymous comments or browse comments eight at a time.
- `/profile` opens a three-screen profile flow: Profile, Profile Customization, then Profile Details & Visibility. Each screen replaces the previous one and includes a back button. Students can edit a nickname, bio, emoji, campus, year, and gender; profile data stays private and is never added to a public confession.
- `/myconfessions` shows recent submission statuses.
- **Contact Admin** and `/contact` accept a 5–2,000 character message, share the sender's Telegram ID and username with moderators, and let authorized moderators reply by replying to the contact request in the moderator group.
- `/help`, `/rules`, `/privacy`, `/contact`, and `/cancel` cover the help and safety flows.
- The Telegram command menu is registered automatically when the service starts.

## Telegram setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Create a private moderator group and a public confession channel. Add the bot to both; give it permission to send messages in the group and post in the channel.
3. Get the numeric IDs for the moderator group, channel, and each moderator. Group/channel IDs often start with `-100`.
4. For local use, copy `.env.example` to `.env` and enter your values. The `.env` file is ignored by Git. Never put real credentials in `.env.example` or commit them.
5. On Render, set `BOT_TOKEN`, `ADMIN_CHAT_ID`, `ADMIN_USER_IDS` (comma-separated numeric IDs), `PUBLIC_CHANNEL_ID`, and `WEBHOOK_SECRET`. Use a random webhook secret made only of letters, numbers, underscores, or hyphens; Telegram rejects other characters.
6. Create a Render Web Service from `Campus/bot` or deploy its `render.yaml`. On startup, the bot registers its Telegram webhook using Render's HTTPS URL.
7. Open the bot and send `/start`, then `/confess`. Moderators approve or reject in the private group.

For local development, install `requirements.txt` in a Python virtual environment and run `uvicorn app:api --reload --env-file .env` from this directory. When `RENDER_EXTERNAL_URL` is not set, the app uses Telegram polling, so no tunnel is needed. Local polling removes the webhook for that bot token; stop the Render service first or use a separate test bot token so local testing does not interrupt a deployed bot.

## Privacy and storage

The bot stores Telegram user IDs privately to associate profiles and confession history with their owner. The confession review message and public post omit the sender's Telegram identity, but moderators can read the submitted text. When someone uses `/contact`, their Telegram user ID and username are sent to moderators so they can reply. Students should avoid identifying details in confessions. Profile details are not public and are not attached to confessions. `/privacy` explains this in the bot.

The default SQLite file on Render is under `/tmp`, which is temporary and can be cleared on restart. Attach a Render persistent disk and change `DATABASE_PATH` to a path under its mount point for durable profiles and history. Unsubmitted drafts are held in memory and are lost when the service restarts.
