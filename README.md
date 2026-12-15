# 🍓 Pi Monitor

A lightweight Telegram bot for monitoring and managing a **Raspberry Pi** (tested on Raspberry Pi 5). It runs directly on the host as a `systemd` service, ensuring it stays online even if Docker fails and providing native access to `vcgencmd`, `tailscale`, and system reboots.

## Features

- **📊 Single-Message Dashboard:** CPU temperature, power/throttling status (`vcgencmd`), progress bars for CPU, RAM, and disk usage, uptime, and a live count of running Docker containers.
- **🐳 Docker Management:** List all containers with live statuses, view the last 30 lines of logs, restart, start/stop, and safely prune dangling images.
- **🌐 Tailscale Integration:** Quick overview of `tailscale status` and `tailscale funnel status`.
- **🔔 Background Alerts:** Automatic notifications for CPU overheating, low disk space, Docker container stops or recoveries, and container restarts.
- **♻️ Safe Host Reboot:** Reboot the Raspberry Pi with an inline confirmation prompt.
- **🔒 Private by Design:** Strictly locked to a single `ADMIN_ID`; all other users are silently ignored.

## Tech Stack

- Python 3.12+ / [uv](https://docs.astral.sh/uv/)
- [aiogram 3](https://docs.aiogram.dev/)
- [docker-py](https://docker-py.readthedocs.io/) & [psutil](https://psutil.readthedocs.io/)
- [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
- [ruff](https://docs.astral.sh/ruff/)

## Bot Commands

| Command | Description |
| :--- | :--- |
| `/status` (`/start`) | Main Raspberry Pi system dashboard |
| `/docker` | List and manage Docker containers |
| `/tailscale` | Tailscale and Funnel status |
| `/prune` | Prune dangling Docker images |
| `/reboot` | Reboot the Raspberry Pi (with confirmation) |

## Configuration

See `.env.example` for all supported environment variables:

- `BOT_TOKEN` — Telegram bot token from `@BotFather` (required).
- `ADMIN_ID` — Numeric Telegram user ID allowed to use the bot (required).
- `TEMP_ALERT_C` — CPU temperature alert threshold in Celsius (default: `75.0`).
- `DISK_ALERT_PCT` — Root disk usage alert threshold in percent (default: `85.0`).
- `CHECK_INTERVAL_SEC` — Background check interval in seconds (default: `60`).
- `NOTIFY_CONTAINER_RESTART` — Send a notification when a running container restarts (default: `true`).

## Installation on Raspberry Pi

### 1. Clone and install dependencies

```bash
# Install uv (if not already installed)
curl -LsSf [https://astral.sh/uv/install.sh](https://astral.sh/uv/install.sh) | sh

git clone [https://github.com/](https://github.com/)vlkem/pi-monitor.git
cd pi-monitor
~/.local/bin/uv sync --frozen --no-dev
```

### 2. Configure environment variables

```bash
cp .env.example .env
nano .env
```

Set `BOT_TOKEN` (from `@BotFather`) and your numeric `ADMIN_ID`.

### 3. Grant passwordless `sudo` for reboot & service restart

Add a scoped `sudoers` rule so the bot can reboot the host and CI/CD can restart the service without a password (replace `<user>` with your Pi username):

```bash
echo "<user> ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart pi-monitor, /sbin/reboot, /usr/sbin/reboot" | sudo tee /etc/sudoers.d/pi-monitor > /dev/null
sudo chmod 0440 /etc/sudoers.d/pi-monitor
sudo visudo -cf /etc/sudoers.d/pi-monitor
```

### 4. Run as a `systemd` service

Create the unit file (replace `<user>` and paths with your own):

```bash
sudo tee /etc/systemd/system/pi-monitor.service > /dev/null << 'EOF'
[Unit]
Description=Raspberry Pi Telegram Monitor Bot
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
User=<user>
WorkingDirectory=/home/<user>/pi-monitor
ExecStart=/home/<user>/pi-monitor/.venv/bin/pi-monitor
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now pi-monitor
```

### Status & Logs

```bash
sudo systemctl status pi-monitor --no-pager
journalctl -u pi-monitor -f
```

## Automated Deployment (GitHub Actions & Tailscale)

The repository includes a `.github/workflows/deploy.yml` workflow that runs `ruff` checks, connects the GitHub runner to your tailnet via **Tailscale**, pulls the latest code onto your Raspberry Pi over SSH, syncs dependencies with `uv`, and restarts the `pi-monitor` `systemd` service.

### 1. Configure Tailscale ACL & Tags

Allow GitHub Actions runners tagged with `tag:ci` to reach your Raspberry Pi over SSH in your Tailscale **Access Controls** policy:

```json
{
  "tagOwners": {
    "tag:ci": ["autogroup:admin"]
  },
  "acls": [
    {
      "action": "accept",
      "src": ["tag:ci"],
      "dst": ["<your-pi-hostname>:22"]
    }
  ]
}
```

### 2. Create a Tailscale OAuth Client

1. In the Tailscale admin console, go to **Settings → Trust credentials** (or **OAuth clients**) and create a new OAuth client.
2. Assign it the tag `tag:ci` and write permissions for devices/auth keys as required by `tailscale/github-action`.
3. Copy the generated **Client ID** and **Client Secret**.

### 3. Add GitHub Secrets and Variables

In your GitHub repository, open **Settings → Secrets and variables → Actions**:

#### Secrets
| Name | Value | Example |
| :--- | :--- | :--- |
| `TS_OAUTH_CLIENT_ID` | Tailscale OAuth client ID | `k123abc456def` |
| `TS_OAUTH_SECRET` | Tailscale OAuth client secret | `tskey-client-...` |
| `PI_SSH_TARGET` | SSH user and Tailscale hostname/IP of your Pi | `pi@raspberrypi` |

#### Variables (Optional)
| Name | Value | Default |
| :--- | :--- | :--- |
| `PI_DEPLOY_PATH` | Project directory path on the Raspberry Pi | `~/bots/pi-monitor` |

### 4. Verify SSH Access from the Pi User

Make sure the SSH public key used for deployment is added to `~/.ssh/authorized_keys` for the `<user>` account on your Raspberry Pi, and that the `sudoers` rule from the installation steps allows passwordless `systemctl restart pi-monitor`.

Once configured, pushing to `main` automatically lints the code and restarts `pi-monitor` on your Raspberry Pi.

## Development

```bash
uv sync
uv run ruff format .
uv run ruff check .
```

## License

[MIT](LICENSE)
