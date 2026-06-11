# 🛡 headscale-buddy

**Manage your [Headscale](https://github.com/juanfont/headscale) server from Telegram.**

See who's online, hand out pre-auth keys, invite people with a single
forwardable message, kick devices, get alerts when something joins your
network — and let the built-in watchdog restart Headscale if it ever hangs.

One Python file. No database server, no frontend, no Kubernetes. Runs happily
on the same 1 GB free-tier VPS as Headscale itself.

> Built for the classic homelab setup: Headscale on a free Oracle/Hetzner
> VPS, a handful of devices, and a phone with Telegram on it.

## Features

| | |
|---|---|
| 📡 **Devices** | who's online right now, IPs, last-seen times |
| 🔑 **Keys** | one-time (24 h) and reusable (30 d) pre-auth keys in two taps |
| ➕ **Invite** | generates a key + step-by-step join instructions (Windows/Linux/Mac/iOS/Android) in one message — just forward it |
| ❌ **Kick** | remove a device, with confirmation |
| 🗺 **Map** | tree view of your tailnet, exit nodes marked |
| 📊 **History** | joins, disconnects, key issues — logged to SQLite |
| 🔔 **Alerts** | DM when a new device joins your network |
| ♻️ **Watchdog** | if `/health` fails repeatedly, restarts Headscale and tells you |
| 🏓 **Pings** | latency to each device, shows direct vs DERP relay |
| 📁 **File bridge** *(optional)* | send the bot a file → it lands in your Nextcloud (WebDAV); say `get report` → it searches the **whole cloud** and sends the file back; browse folders with inline buttons |

The bot answers **only** the Telegram ids you allowlist. Everyone else gets
a polite refusal. English and Russian interface (`BOT_LANGUAGE`).

## Quick start

### 1. Create a bot and collect the values

```bash
# 1. Telegram: talk to @BotFather -> /newbot -> copy the token
# 2. Telegram: talk to @userinfobot -> copy your numeric id
# 3. On the headscale server:
headscale apikeys create --expiration 999d
```

### 2a. Run with Docker

```bash
git clone https://github.com/EunKage7/headscale-buddy && cd headscale-buddy
cp .env.example .env && nano .env     # fill in the three values above
docker compose up -d
```

> Note: inside Docker the watchdog can alert but can't `systemctl restart`
> the host's Headscale, and 🏓 Pings needs the `tailscale` CLI. For full
> functionality use the bare-metal install below.

### 2b. Run bare-metal (systemd)

```bash
sudo mkdir -p /opt/headscale-buddy && cd /opt/headscale-buddy
sudo git clone https://github.com/EunKage7/headscale-buddy .
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env     # fill in your values
sudo cp headscale-buddy.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now headscale-buddy
```

Open your bot in Telegram, hit `/start` — the menu appears. Done.

## Configuration

Everything is environment variables (see [.env.example](.env.example)):

| Variable | Required | What it is |
|---|---|---|
| `BOT_TOKEN` | ✅ | token from @BotFather |
| `ADMIN_IDS` | ✅ | comma-separated Telegram ids allowed to use the bot |
| `HS_API_KEY` | ✅ | `headscale apikeys create` |
| `HS_URL` | | Headscale API address, default `http://127.0.0.1:8080` |
| `SERVER_URL` | | public login URL shown in invites |
| `HS_USER_ID` | | headscale user that owns issued keys, default `1` |
| `BOT_LANGUAGE` | | `en` (default) or `ru` |
| `TZ_OFFSET` | | your UTC offset for history timestamps, default `0` |
| `WATCHDOG_ENABLED` | | default `true` |
| `HS_RESTART_CMD` | | default `sudo systemctl restart headscale` |
| `WEBDAV_URL` | | enable the file bridge, e.g. `https://cloud.x/remote.php/dav/files/admin` |
| `WEBDAV_USER` / `WEBDAV_PASS` | | WebDAV credentials (use an app password!) |
| `WEBDAV_FOLDER` | | upload folder, default `TelegramFiles` |

## Security notes

- The bot ignores everyone whose Telegram id is not in `ADMIN_IDS`.
- The Headscale API key never leaves your server — the bot talks to the API
  over localhost by default.
- For the file bridge, create a dedicated **app password**
  (Nextcloud → Settings → Security), don't use your real password:
  `nextcloud.occ user:add-app-password admin --name=buddy -n`
- Telegram limits bots to 20 MB downloads / 50 MB uploads — the bot tells
  you when a file is over the limit instead of failing silently.

## Tested with

- Headscale **0.28**, API v1
- Python 3.10+ / aiogram 3.x
- Ubuntu 22.04 (1 GB RAM VPS — uses ~40 MB)

## License

[MIT](LICENSE)
