# Starlink Monitor

A Docker Compose dashboard for the Starlink dish. It connects directly to the dish's local gRPC API and refreshes telemetry every 10 seconds. It shows live throughput, latency, packet drop, obstruction, GPS, Ethernet, firmware, alignment guidance, health alerts, and snow melt mode. You can reboot the dish from the browser after setting a dashboard password.

## Install on a Linux server

You need Docker Engine with Docker Compose and a network route from the server to the dish at `192.168.100.1:9200`. Use a Linux server on your Starlink network or one routed to it.

From this directory on the Linux server:

```sh
cp .env.example .env
docker compose up -d --build
```

Open `http://localhost:8080` on the server. To use the panel from another computer, set `WEB_BIND` to the server's LAN address or `0.0.0.0`, and set `DASHBOARD_PASSWORD` in `.env` before starting the service. Then open `http://<server-lan-ip>:8080` and sign in as `admin` with that password. Use a private LAN or VPN, or put the dashboard behind an HTTPS reverse proxy. The service itself listens on HTTP.

You can also leave the default loopback binding and use an SSH tunnel to reach the dashboard from your computer:

```sh
ssh -N -L 8080:127.0.0.1:8080 user@your-linux-server
```

| Variable | Default | Use |
| --- | --- | --- |
| `DISH_ADDRESS` | `192.168.100.1:9200` | Dish gRPC host and port |
| `WEB_BIND` | `127.0.0.1` | Host address that serves the dashboard |
| `WEB_PORT` | `8080` | Host port that serves the dashboard |
| `DASHBOARD_USERNAME` | `admin` | Username for the browser sign-in |
| `DASHBOARD_PASSWORD` | Empty | Protects dashboard access and enables dish reboot |
| `DEMO_MODE` | `false` | Use sample telemetry and simulate reboot for a preview |

Apply configuration changes with `docker compose up -d`. Traffic history covers the last five minutes of the current browser session. Alignment and other hardware-dependent fields appear when the dish firmware supplies them. The snow melt mode is read-only.

## Troubleshooting

If the page loads but shows **Dish unreachable**, check TCP reachability from the Linux server with `nc -vz -w 3 192.168.100.1 9200`. If you use your own router or bypass mode, check the route to that address through the Starlink uplink. If your LAN also uses `192.168.100.0/24`, address the overlapping subnet so traffic can reach the dish. View the service logs with `docker compose logs -f starlink`.

Run `docker compose down` to stop the dashboard.

## Upstream

The panel is based on the dish features in [bigmalloy/openwrt-starlink-control](https://github.com/bigmalloy/openwrt-starlink-control/tree/eba23f37c8f42589f5fc9dfe4c1c6537011a71fb). The gRPC client is adapted from [bigmalloy/starlink-panel](https://github.com/bigmalloy/starlink-panel/tree/85000e2211a7164d3c8e7a69d1b63cdbf84a31db). See the [project license](LICENSE) and [upstream client license](dish-client/LICENSE).
