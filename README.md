# Telegram game recommendation bot

An MVP for recommending cooperative games to a Telegram group using IGDB metadata and OpenAI. It stores game IDs, recommendation dates, and short game-preference signals in SQLite; it does not persist chat messages, usernames, or Telegram user IDs.

## Requirements

- Python 3.11+ (or Docker)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- OpenAI API key
- IGDB/Twitch application credentials ([IGDB API docs](https://api-docs.igdb.com/))

Copy `.env.example` to `.env` and fill in the credentials. Do not commit `.env`.

The initial preference profile asks for cooperative games for at least 3 players, avoids MMOs and named mainstream competitive games, prefers Xbox, and treats Steam Deck compatibility as unverified unless a source can confirm it. The initial profile is only a starting point; per-chat tuning requests (for example, "prefer Xbox only") are stored and affect later recommendations.

For each recommendation the bot works in this order:
1. The AI turns the request and chat preferences into a search phrase, a list of genres to exclude, and a list of required platforms. Genre names must match IGDB genres.
2. IGDB candidates are fetched: by search phrase when the request names a specific game or franchise, otherwise a random sample of co-op games.
3. Hard filters are applied in code: excluded genres are dropped and required platforms are enforced. Games recently recommended to the chat are skipped.
4. A random sample of up to 30 candidates from a pool of up to 100 is passed to the AI, which scores each game from 0 to 100 for the request and preferences. The bot then picks one game at random, weighted by score: higher scores win more often, but weaker matches can still surprise the group. A second AI call explains the chosen game in Russian. Soft preferences such as "preferably Xbox" raise scores without excluding other games; only explicit requirements become hard filters in step 3.

The AI ranks only games whose IGDB data confirms a co-op capacity of 3 or more, summarizes the supplied game description, and includes one IGDB screenshot in the same message when available. Telegram limits photo captions to 1024 characters, so longer text is shortened. The initial profile can be changed in `src/gamebot/store.py`.

## Run locally

```sh
python -m venv .venv
. .venv/bin/activate
pip install -e .
cp .env.example .env
gamebot
```

In the Telegram group, run `/start` once to register the group. Use `/recommend [request]` for an on-demand suggestion and `/preferences` to see the preference profile. In a private chat, send ordinary messages such as “исключи симуляторы” or “давай что-нибудь поновее”; in a group, mention the bot or reply to it. Explicit general preferences are saved per chat and included in later selections, while ambiguous feedback prompts a clarification. Newer explicit preferences take precedence when they conflict. Replies to a recommendation are treated as feedback about that game unless the message clearly specifies a general preference.

## Restricting access to chats

Set `ALLOWED_CHAT_IDS` in `.env` to a comma-separated allowlist, for example `-1001234567890,123456789`. An empty value denies all chats. In a chat not yet on the list, `/start` replies with its chat ID; add that ID and restart/recreate the bot. Other commands, messages, and scheduled recommendations are ignored for unapproved chats.

An allowed group chat is available to all its members; this setting restricts chats, not individual Telegram users. Chat history and preference signals remain separate per chat ID.

## Message access and privacy

`MESSAGE_SCOPE=addressed` is the default. The bot processes private chat messages, commands, group messages that mention it, and replies to the bot. These texts are sent to OpenAI for interpretation; in group chats leave Telegram's privacy mode enabled for this setting.

Set `MESSAGE_SCOPE=all` to have the bot inspect ordinary group messages for game feedback. This sends message text to OpenAI for classification, so tell group members and obtain their agreement first. Telegram privacy mode must also be disabled for the bot via @BotFather; changing this environment variable alone cannot override Telegram's delivery rules. The bot does not save raw messages or sender identities; it stores only a short preference signal when feedback is clear. Ambiguous feedback is not saved.

SQLite keeps recommendation IDs and timestamps to avoid immediate repeats, plus explicit preferences and feedback signals needed for future recommendations. Explicit preferences are retained until the database is removed, and the most recent 20 feedback signals are passed to the model. It does not retain full conversation history. Keep the `data/` directory private and include it in backups.

The bot can fetch IGDB ratings and, when an IGDB game has a Steam store link, Steam review counts and a small sample of positive and negative public reviews. When `WEB_SEARCH_ENABLED=true`, it also asks OpenAI web search for critic and player opinions restricted to `metacritic.com` and `opencritic.com`. The model combines these with the Steam samples into one short Russian summary without source labels. Review texts (without reviewer identities) are sent to OpenAI for paraphrasing. Review samples are not representative of all players; unavailable review data is omitted and failures are logged.

## Schedule and costs

`SCHEDULE_CRON` uses a standard five-field cron expression. The default is Friday at 18:00 UTC (`0 18 * * 5`); set `TIMEZONE` to an IANA timezone such as `Europe/Berlin` if desired. A chat is scheduled only after `/start`.

The default model is `gpt-4.1-mini`. [OpenAI's pricing page](https://developers.openai.com/api/docs/pricing) currently lists $0.40 per million input tokens and $1.60 per million output tokens; actual cost depends on message and candidate sizes. `MAX_AI_CALLS_PER_CHAT_PER_DAY` defaults to 30 and limits requests per group, not dollars. A recommendation uses up to five AI requests: search planning, game scoring, the game explanation, optional web opinions, and the review summary. Configure an appropriate spend limit or alert in the OpenAI project dashboard as an additional safeguard. `WEB_SEARCH_ENABLED` (default `true`) controls the web opinions call, which is billed as a web search tool call on top of tokens; set it to `false` to skip that call and its cost.

On an interactive recommendation request, the bot shows a typing indicator and asks the AI for a short status message. It waits at most four seconds for that request, then uses a fallback message if needed. The status uses one AI call, but is skipped when only one daily call remains so the recommendation can still be generated. Scheduled recommendations do not generate a status.

## CI/CD and GitHub Container Registry

GitHub Actions runs tests and builds the Docker image on pull requests and version tags. Only a version tag such as `v1.2.0` publishes to GHCR, tagged `ghcr.io/artemkiyashko/game-recommendation-bot:v1.2.0` and `latest`. Pushes to `main` do not publish.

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
