# Telegram game recommendation bot

An MVP for recommending cooperative games to a Telegram group using IGDB metadata and OpenAI. It stores game IDs, recommendation dates, and short game-preference signals in SQLite; it does not persist chat messages, usernames, or Telegram user IDs.

## Requirements

- Python 3.11+ (or Docker)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- OpenAI API key
- IGDB/Twitch application credentials ([IGDB API docs](https://api-docs.igdb.com/))

Copy `.env.example` to `.env` and fill in the credentials. Do not commit `.env`.

The initial preference profile asks for cooperative games for at least 3 players, avoids MMOs and named mainstream competitive games, prefers Xbox, and treats Steam Deck compatibility as unverified unless a source can confirm it. The AI ranks only games whose IGDB data confirms a co-op capacity of 3 or more. The initial profile can be changed in `src/gamebot/store.py`.

## Run locally

```sh
python -m venv .venv
. .venv/bin/activate
pip install -e .
cp .env.example .env
gamebot
```

In the Telegram group, run `/start` once to register the group. Use `/recommend [request]` for an on-demand suggestion and `/preferences` to see the preference profile.

## Message access and privacy

`MESSAGE_SCOPE=addressed` is the default. The bot processes commands, messages that mention it, and replies to its recommendations. Leave Telegram's privacy mode enabled for this setting.

Set `MESSAGE_SCOPE=all` to have the bot inspect ordinary group messages for game feedback. This sends message text to OpenAI for classification, so tell group members and obtain their agreement first. Telegram privacy mode must also be disabled for the bot via @BotFather; changing this environment variable alone cannot override Telegram's delivery rules. The bot does not save raw messages or sender identities; it stores only a short preference signal when feedback is clear. Ambiguous feedback is not saved.

SQLite keeps recommendation IDs and timestamps to avoid immediate repeats, plus preference signals needed for future recommendations. It does not retain full conversation history. Keep the `data/` directory private and include it in backups.

## Schedule and costs

`SCHEDULE_CRON` uses a standard five-field cron expression. The default is Friday at 18:00 UTC (`0 18 * * 5`); set `TIMEZONE` to an IANA timezone such as `Europe/Berlin` if desired. A chat is scheduled only after `/start`.

The default model is `gpt-4.1-mini`. [OpenAI's pricing page](https://developers.openai.com/api/docs/pricing) currently lists $0.40 per million input tokens and $1.60 per million output tokens; actual cost depends on message and candidate sizes. `MAX_AI_CALLS_PER_CHAT_PER_DAY` defaults to 30 and limits requests per group, not dollars. Configure an appropriate spend limit or alert in the OpenAI project dashboard as an additional safeguard.

## CI/CD and GitHub Container Registry

GitHub Actions runs tests and builds the Docker image on pull requests. Pushes to `main` publish `ghcr.io/artemkiyashko/game-recommendation-bot:latest` and a commit-specific tag; version tags such as `v1.2.0` publish versioned images as well.

The GitHub Actions workflow needs no additional secrets: it publishes using the automatically provided `GITHUB_TOKEN`. After the first successful publish, set the package visibility to **Public** in the repository's Packages settings to let the VPS pull without credentials. If you keep it private, authenticate Docker on the VPS with a GitHub token that has `read:packages`.

## Run on a VPS with Docker

```sh
cp .env.example .env
# Fill in .env, then:
docker compose pull
docker compose up -d
docker compose logs -f
```

The compose file pulls the published GHCR image. Docker restarts the bot after failures or host reboots. SQLite state is stored in `./data`; back up that directory securely. The container log is size-limited.

For local development, build the image directly with `docker build -t game-recommendation-bot .`.

## Known limits

- IGDB/Twitch and OpenAI credentials are required; live API behavior depends on their current access policies and quotas.
- IGDB can verify platform and co-op metadata, but this MVP does not verify Steam Deck compatibility. It explicitly says so rather than guessing.
- Korean origin and “mainstream” status are not consistently structured IGDB fields. The AI avoids obvious examples, but these preferences need refinement from group feedback.
- The schedule is shared by all registered chats and is configured through environment variables, not Telegram commands yet.
