# Starlink Monitor

A self-hosted dashboard for a Starlink dish, packaged as one Docker Compose service. It talks to the dish's local gRPC API, samples it every 10 seconds whether or not a browser is open, and keeps the last 24 hours in memory.

![Dashboard overview with live readings and history charts](docs/screenshots/overview.png)

The screenshots show demo mode, which uses sample data.

## What it shows

- **Live readings**: connection state and the reason for an outage, download and upload rate, latency, packet drop, sky obstruction, GPS, Ethernet link, power draw, service plan, firmware.
- **History**: traffic, latency and packet drop over the last 15 minutes, 1 hour, 6 hours or 24 hours. The monitor fills the charts from the dish's own per-second buffer, so they have no gaps between polls.
- **Outages and events**: every outage the dish reports, with cause and duration, next to the monitor's own log of lost and restored service, alerts, restarts, firmware changes and dish commands.
- **Health**: all alerts the dish raises, plus speed restrictions, pending updates, weak signal and account or service state.
- **Alignment and sky view**: tilt and rotation guidance, and the dish's obstruction map. Press **Live** on the Alignment card while you move the dish: the guidance and an aiming circle then follow it about ten times a second.
- **Dish controls** for the administrator: reboot, stow and unstow, snow melt mode, obstruction map reset.
- **Monitoring hooks**: a Prometheus `/metrics` page and an optional webhook for events.

![Dish status, health checks, alignment and sky view](docs/screenshots/health-and-sky.png)

![Outage list, monitor log and dish controls](docs/screenshots/events-and-controls.png)

Every dish command asks for confirmation first, and the page adapts to a phone:

<p>
  <img src="docs/screenshots/reboot-confirm.png" width="72%" alt="Confirmation dialog before a reboot">
  <img src="docs/screenshots/mobile.png" width="19%" alt="Dashboard on a phone">
</p>

## Install

You need Docker Engine with Docker Compose on a machine that can reach the dish at `192.168.100.1:9200`.

```sh
cp .env.example .env
docker compose up -d --build
```

Open `http://localhost:8080` on that machine. Without a password the dashboard answers only on the machine itself and is read-only.

To try it without a dish, set `DEMO_MODE=true` in `.env`.

### Use it from other devices

Set these in `.env`, then run `docker compose up -d`:

```sh
WEB_BIND=0.0.0.0
DASHBOARD_PASSWORD=choose-a-long-password
```

Open `http://<server-address>:8080` and sign in as `admin`. The service refuses to start on a network address without a password.

The sign-in is HTTP Basic, so on plain HTTP the password crosses the network unencrypted. Use the HTTPS option below, a VPN, or an SSH tunnel to the default loopback address:

```sh
ssh -N -L 8080:127.0.0.1:8080 user@your-server
```

### HTTPS

The `tls` profile adds a [Caddy](https://caddyserver.com) container that serves the dashboard over HTTPS. Set the name or address people will type, then start both services:

```sh
TLS_HOSTNAME=192.168.1.50
DASHBOARD_PASSWORD=choose-a-long-password
```

```sh
docker compose --profile tls up -d --build
```

Open `https://192.168.1.50`. Leave `WEB_BIND=127.0.0.1` to keep the plain HTTP port off the network.

The certificate comes from Caddy's own local authority, so browsers warn until you trust it. Export the root certificate and add it to your device's trusted authorities:

```sh
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt caddy-root.crt
```

For a public domain name, edit [Caddyfile](Caddyfile) as its comment describes.

### Accounts

| Account | Variables | Can do |
| --- | --- | --- |
| Administrator | `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD` | View everything and send dish commands |
| Viewer | `VIEWER_USERNAME`, `VIEWER_PASSWORD` | View everything |

The viewer account is optional. Give it to people and tools that only need to look, such as a Prometheus scraper. Set `DISH_CONTROLS=false` to remove the dish commands for everyone.

Passwords need at least 8 characters. After 4 failed sign-ins from one address, each further failure locks that address out, starting at 30 seconds and doubling up to 15 minutes. Failed sign-ins, new sign-ins and dish commands are written to the container log with the client address.

To keep a password out of `.env`, put it in a file and point `DASHBOARD_PASSWORD_FILE` or `VIEWER_PASSWORD_FILE` at it. With Compose secrets, create `compose.override.yaml`:

```yaml
services:
  starlink:
    environment:
      DASHBOARD_PASSWORD_FILE: /run/secrets/dashboard_password
    secrets:
      - dashboard_password

secrets:
  dashboard_password:
    file: ./secrets/dashboard_password
```

The container runs as user 65532, so that user must be able to read the file.

## Settings

Change `.env`, then apply with `docker compose up -d`.

| Variable | Default | Use |
| --- | --- | --- |
| `DISH_ADDRESS` | `192.168.100.1:9200` | Dish gRPC host and port |
| `WEB_BIND` | `127.0.0.1` | Host address that serves the dashboard |
| `WEB_PORT` | `8080` | Host port that serves the dashboard |
| `DASHBOARD_USERNAME` | `admin` | Administrator name |
| `DASHBOARD_PASSWORD` | Empty | Administrator password; required for network access and dish commands |
| `VIEWER_USERNAME` | `viewer` | Read-only account name |
| `VIEWER_PASSWORD` | Empty | Read-only account password; empty turns the account off |
| `DISH_CONTROLS` | `true` | `false` removes the dish commands |
| `WEBHOOK_URL` | Empty | Address that receives events |
| `WEBHOOK_FORMAT` | `json` | `json`, or `text` for a plain message |
| `OUTAGE_ALERT_SECONDS` | `60` | How long the dish must be offline before it is logged and reported |
| `TLS_HOSTNAME` | `localhost` | Name or address in the HTTPS certificate |
| `TLS_BIND` | `0.0.0.0` | Host address for HTTPS |
| `TLS_PORT` | `443` | Host port for HTTPS |
| `TRUSTED_PROXIES` | `caddy` | Reverse proxies whose `X-Forwarded-For` header is believed |
| `DEMO_MODE` | `false` | Sample readings and simulated commands |

If you run your own reverse proxy in front of the dashboard, set `TRUSTED_PROXIES` to its address, network or host name. Otherwise every visitor appears to come from the proxy and they share one sign-in lockout.

## Alerts

### Webhook

Set `WEBHOOK_URL` to receive a POST when something changes. The monitor reports the dish going offline or becoming unreachable for longer than `OUTAGE_ALERT_SECONDS`, service coming back, warnings raised and cleared, restarts and firmware changes. Warnings that are already present when the monitor starts are reported once.

The JSON body looks like this:

```json
{
  "source": "starlink-monitor",
  "event": "offline",
  "level": "warning",
  "message": "The dish is not connected: obstructed (for 1 min 10 s).",
  "text": "Starlink: The dish is not connected: obstructed (for 1 min 10 s).",
  "time": "2026-01-15T07:55:00+00:00"
}
```

`event` is one of `offline`, `unreachable`, `online`, `alert`, `alert_cleared`, `restart` or `firmware`. With `WEBHOOK_FORMAT=text` the body is the `text` line alone, which suits services such as [ntfy](https://ntfy.sh).

A failed delivery is retried every minute for an hour. This covers the common case: a webhook on the internet is unreachable while the dish is down, and the message arrives once service returns.

### Prometheus

`/metrics` serves the current readings in Prometheus text format, behind the same sign-in as the dashboard:

```yaml
scrape_configs:
  - job_name: starlink
    static_configs:
      - targets: ["192.168.1.50:8080"]
    basic_auth:
      username: viewer
      password: the-viewer-password
```

`starlink_dish_reachable` and `starlink_dish_connected` are the two series to alert on. `/healthz` answers without a sign-in and reports only that the service is running.

## Good to know

- Live alignment keeps one extra connection to the dish open while a page has it switched on, and closes it a few seconds after the last such page is closed or hidden. Up to four pages can follow it at once, and it switches itself off after 30 minutes.
- History, outages and the event log live in memory and start again when the container restarts. After a restart the charts are refilled with what the dish still holds, about the last 15 minutes.
- Fields appear when the dish firmware supplies them. Dishes without motors show no stow control.
- Dish commands go to the same local API the Starlink app uses. Firmware decides whether to accept them; when the dish refuses, the dashboard shows the refusal.
- The reboot button stays locked for 30 seconds after use, and the page follows the dish until it is back online.
- The password requirement depends on `WEB_BIND` matching the address the port is published on. If you change the `ports` entry in `compose.yaml` by hand, set a password.

## Troubleshooting

If the page shows **Dish unreachable**, check that the server can reach the dish:

```sh
nc -vz -w 3 192.168.100.1 9200
```

With your own router or bypass mode, the router needs a route to `192.168.100.1` through the Starlink uplink. If your LAN also uses `192.168.100.0/24`, change one of the two subnets.

If the container keeps restarting, read its log. A rejected setting is reported there as `Configuration error:` with the fix.

```sh
docker compose logs -f starlink
```

Run `docker compose down` to stop the dashboard.

## Development

The service is a Python package, [starlink_monitor](starlink_monitor/), served by gunicorn. It calls a small Rust program, [dish-client](dish-client/), for each dish request. The page in [static](static/) is plain HTML, CSS and JavaScript.

```sh
python3 -m unittest discover -s tests -t .
```

```sh
cd dish-client && cargo test --locked
```

The Python tests need no dependencies. The Rust build needs `protoc`.

## Licence and upstream

Released under the MIT licence; see [LICENSE](LICENSE). The gRPC client in `dish-client` is adapted from [bigmalloy/starlink-panel](https://github.com/bigmalloy/starlink-panel/tree/85000e2211a7164d3c8e7a69d1b63cdbf84a31db) and keeps its licence in [dish-client/LICENSE](dish-client/LICENSE). The panel is based on the dish features in [bigmalloy/openwrt-starlink-control](https://github.com/bigmalloy/openwrt-starlink-control/tree/eba23f37c8f42589f5fc9dfe4c1c6537011a71fb).

This project is not affiliated with SpaceX or Starlink.
