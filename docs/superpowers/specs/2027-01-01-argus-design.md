# Argus: design

Date: 2027-01-01
Status: approved by Brian on 2027-01-01, with the Mac menu bar app added the same day

## What it is and why

Argus is a sibling to [Soteria](https://github.com/hey-its-brian/soteria). Soteria backs the home lab up; Argus watches its health. It is one Docker container with one web page in the DECK//OS look, and it answers one question: is everything in the lab healthy right now, and if not, what is wrong. Today that answer means opening the admin page of six different systems.

It watches both halves of each system where it can: the hardware (processor, memory, storage, temperature, network, power, uptime) and the software running on it (services, containers, cameras, clients).

## Goals

1. One dashboard row per system with status, CPU, RAM, disk, temperature, network in and out, power and uptime.
2. A detail page per system with history graphs and what is specific to that system.
3. A clear status for each system, with rules Brian can adjust, and alerts when a status changes.
4. Adding a system later is one Python file, with no change to the web page.
5. Installs on Unraid the same way Soteria does.

## Not in this version

- No control. Argus never restarts, stops, or changes anything it watches.
- No software installed on the watched machines (no agents).
- No log collection. netmon already does that for pfSense.
- No long-term metrics store. History is 30 days. It does not replace Grafana.
- No multiple users, no TLS of its own, no exposure to the internet.
- Not yet: the K3s cluster, Proxmox nodes, a UPS, a tile for Soteria's backup status, certificate expiry. See "Later".

## What would make it a failure even if it works

- **Noise.** A status that flaps, or the same alert sent every minute. Problems must hold for a set time before they count, and an alert is sent once when a problem starts and once when it ends.
- **Harming what it watches.** Signing in again on every poll fills Pi-hole's session table and floods pfSense's login log. Connections and sessions are kept open and reused.
- **Old numbers shown as current.** When a system stops answering, its row must say so and show how old the numbers are.
- **Writing to a watched system.** Every command and request is a read.

## Constraints

- Same stack as Soteria so both apps are maintained the same way: Python 3.13, FastAPI, SQLite, httpx, paramiko, websockets, and a web page in plain JavaScript with no build step.
- Same look: Orbitron and Share Tech Mono, the cut-corner panels, the same colors and accent choices.
- Runs on Unraid 7 as a single container. Also runs with `docker compose` anywhere, with less Unraid hardware detail.
- Saved logins are encrypted in `/config` exactly as in Soteria.
- The page allows no outside resources (the same content security policy), so charts are drawn by Argus itself as SVG.

## Approaches considered

**A. Argus reaches out to each system (chosen).** One container polls every system over that system's own interface: mapped read-only folders for Unraid, SSH for pfSense and the Mac, web APIs for the rest. Nothing is installed anywhere else. The cost is shallower hardware detail on the boxes reached remotely (no temperature in degrees on the Mac without extra setup, for example).

**B. An agent on every machine, Argus as the collector.** Deeper hardware detail, but nothing can be installed on the Omada switch or AP, pfSense and Home Assistant OS make it awkward, and it leaves eight things to keep updated. Rejected because half the list cannot take an agent.

**C. Prometheus, exporters and Grafana.** Mature and already sketched in `homelab_stack_docker`, but it is five or more containers, it looks nothing like Soteria, and every system-specific view would be a hand-built Grafana panel. Rejected because the request is a Soteria-style app.

**D. Build monitoring into Soteria.** One container instead of two, and the logins are already there. Rejected because Soteria runs one job at a time and stops containers during appdata backups; a monitor has to poll many systems at once and stay up while backups run. Two small apps with separate failure modes is safer.

Brian approved approach A and the design below on 2027-01-01, and chose the name.

## What Brian decided

- A separate app that mimics Soteria, in Docker.
- The name: **Argus**.
- The metrics: storage, processor, RAM, uptime, power when available, network activity, running services and connections, plus other sensible indicators.
- The systems: Unraid server, Unraid Docker, pfSense, Pi-hole, Omada switch, Omada AP, Omada controller, Frigate (server and services), Mac mini, Home Assistant (hardware and services).
- The dashboard layout, the per-system detail list, and the rules shown in the proposal: read-only logins; statuses with editable thresholds; alerts to ntfy, Discord or a webhook; history of 24 hours in detail and 30 days thinned.
- A Mac menu bar app like Soteria's. It receives the alerts, and it raises the alarm when Argus itself goes quiet.

Everything below this line that is not in that list is my call, and is marked so where it matters.

## The page

Four tabs, as in Soteria: **DASHBOARD**, **SYSTEMS**, **EVENTS**, **SETTINGS**. The bar at the top shows the overall status and the count of open problems.

**DASHBOARD.** Left card: clock and date, overall status (`ALL NOMINAL` or `2 PROBLEMS` with their names), internet health (gateway latency and loss, WAN in and out, taken from pfSense), total watts across every system that reports power, and open problems. Right: one row per system.

```
System        Status   CPU   RAM   Disk   Temp   Net in/out    Power   Up
UNRAID        OK       12%   41%   68%    44C    3.1 / 0.4 MB  96 W    41d
DOCKER        OK       21 of 22 running                                -
PFSENSE       OK        4%   22%   11%    51C    8.2 / 1.1 MB  -       112d
FRIGATE       WARN     38%   2.1G  81%    -      -             -       6d
AP OFFICE     OK        9%   48%   -      -      0.6 / 0.1 MB  7 W     19d
```

A cell a system cannot supply shows a dash. Each number has a sparkline of the last hour behind it. Below the table: recent notices and warnings, and the red ticker at the bottom when something is wrong, as in Soteria.

**SYSTEMS.** The tile grid with hotkeys. A tile shows the icon, name, status and the one number that matters most for that system. Opening a tile gives three tabs: **STATUS** (graphs with 1 hour, 24 hours, 7 days and 30 days ranges, then the system's own sections), **SETUP** (the connection form with SAVE AND TEST, and the thresholds), **HOW TO CONNECT** (what to turn on at the other end, per system).

**EVENTS.** The log, filtered by level and system, same levels as Soteria (INFO, NOTICE, WARNING, DEBUG).

**SETTINGS.** Password, alerts, accent and effects, poll speed, Argus's SSH public key and remembered host keys, history size.

## Systems and where the numbers come from

One tile per system. Hardware and services are two halves of the same tile, not separate tiles, so the twelve requested items become the tiles below (my call).

**More than one of a kind (my call).** A system is an *instance* of a module type, with its own name, settings, thresholds and history. Argus starts with one grey tile per type, as Soteria does, and SYSTEMS has an ADD A SYSTEM tile that picks a type. This is built in from the start because it is costly to add later, and the lab already has candidates (a second Docker host, more Linux boxes). Soteria keys everything by module id; Argus keys by instance id.

| Tile | How Argus connects | Hardware | Services and specifics |
| --- | --- | --- | --- |
| UNRAID | Read-only mapped folders: host `/proc`, `/sys`, `/var/local/emhttp` | CPU, RAM, load, temperatures, network per interface, uptime, CPU watts (Intel RAPL) when readable | Array state, parity check progress and errors, every disk with temperature, state, errors and fill level, cache pools, shares |
| DOCKER | Docker socket, or a socket proxy address | CPU and RAM per container | Each container: state, health, restart count, image, uptime. Counts running of total |
| PFSENSE | SSH, one connection kept open | CPU, RAM, disk, temperature, per-interface traffic, uptime | Gateway latency and loss, firewall state count, key services running, VPN tunnels |
| PI-HOLE | Web API (version 6), one session reused | CPU, RAM, temperature and uptime of its host, from the same API | Queries, percent blocked, active clients, blocking on or off, list age, update available, and a live DNS lookup through it every poll |
| OMADA | Controller Open API, one login | Per switch and AP: CPU, RAM, uptime, traffic, PoE watts | Controller: version, adopted and disconnected devices, clients, alerts. Switch: ports, link speed, PoE per port. AP: clients per radio, channel, load |
| FRIGATE | Web API (`/api/stats`) | Process CPU and RAM, GPU load, recording storage fill | Per camera: camera, detect and process FPS. Detector speed. Version and update available |
| MAC MINI | SSH (Remote Login) | CPU, RAM and memory pressure, disk, network, uptime, thermal state | Top processes. Watts and degrees only with an optional extra step |
| HOME ASSISTANT | Web API and WebSocket with an access token | Disk, plus CPU, RAM, temperature from the System Monitor integration | Version, unavailable entity count, add-ons and their state, pending updates, repair issues |

Notes on this table:

- **Omada is one login and several tiles.** The controller, and every adopted switch and AP, each get their own tile, found automatically. A second AP would appear by itself. The live controller is the software controller at `192.168.1.230`, version 5.15.24.21 (checked 2027-01-01), which has the Open API; the address `.8` labeled as a physical controller did not answer in the October audit. The controller's own CPU and RAM show as dashes in this version; the generic Linux tile under "Later" would fill them in. PoE sections appear only if the switch reports PoE; its model is not recorded in the vault.
- **Frigate runs in Docker on Unraid**, so its "server" half is the Frigate process numbers and GPU from Frigate's own statistics. The host is the UNRAID tile.
- **The live DNS lookup through Pi-hole** catches the failure recorded in the vault, where Unbound stopped answering while Pi-hole's page still looked healthy.

### Power

Power appears wherever something reports it, and the dashboard labels where it came from:

- Omada: PoE watts per port, so the AP's draw is real.
- Unraid: CPU package watts from Intel RAPL when the kernel exposes it. With `--runtime=nvidia` on the Argus container, the GTX 1050 Ti's watts, load, temperature and fan as well. These are component figures, not wall power, and are labeled so.
- Mac mini: chip power from `powermetrics`, only if Brian adds one sudo rule. Otherwise a dash.
- **Any system:** each system's SETUP has an optional "Power sensor in Home Assistant" field. Point it at a metering smart plug's entity and that system shows true wall power, which replaces the component figure.

Brian did not say whether he has a UPS or metering plugs. The Home Assistant field costs little and covers plugs; a UPS tile is under "Later". (My call.)

## Status and alerts

Each system has one status: **OK**, **WARN**, **CRIT**, **DOWN** (not answering), **SETUP** (settings missing) or **OFF**.

- Every module returns *checks*, each with a name, a status and a sentence. The system's status is its worst check.
- Shared checks with editable thresholds: CPU, RAM, disk fill, temperature. Defaults: CPU over 90% for 10 minutes is WARN; RAM over 90% for 10 minutes is WARN; disk over 85% is WARN and over 95% is CRIT; temperature over 80 C for 5 minutes is WARN.
- Module checks, for example: array not started, a disk reporting errors or disabled, parity errors, a container that was running and is now stopped, unhealthy or restart-looping, gateway loss over 5%, Pi-hole blocking turned off or the DNS lookup failing, a camera at 0 FPS, a switch or AP disconnected, an update available (NOTICE only).
- **Holding time.** A check must fail for its holding time before the status changes, and must pass for as long before it clears. DOWN needs two missed polls in a row.
- **Alerts** go out when a problem opens and when it resolves, never in between. Targets are ntfy, Discord or a webhook, with a minimum level setting. A container can be marked "expected to be stopped" so it never alerts.
- **Planned outages (my call).** Soteria's appdata backup stops containers while it copies them, and updates restart things. Two guards: the "container stopped" check holds for 15 minutes by default, and SETTINGS has quiet windows (days and a time range, for example Sunday 02:30 to 04:30). Inside a quiet window statuses still change on the page and in EVENTS, but no alert is sent unless the problem is still open when the window ends.
- **What Argus cannot see.** It runs on Unraid, so it cannot report Unraid going down, and an alert cannot leave when the internet is down. Brian's answer: the Mac menu bar app (below) is the watcher. When Argus stops answering, the Mac says so. Unsent ntfy, Discord and webhook alerts are kept and retried until they go out (my call).
- Numbers older than three poll intervals are drawn dimmed with their age.

## How it is built

**Layout.** A new repository, `~/dev/tools/argus`, package `argus`, laid out like Soteria:

```
argus/
  __main__.py      serve, reset-password
  engine.py        the poll loop, status rules, alerts
  history.py       samples, rollups, pruning
  server.py        JSON API and the page
  db.py secrets.py logs.py notify.py net.py    copied from Soteria and adapted
  modules/         base.py and one file per system
  web/             index.html, app.js, style.css, icons.js, fonts
tests/
unraid/argus.xml   Dockerfile   docker-compose.yml   README.md
```

The shared files are copied from Soteria, not shared as a library, so neither app can break the other. (My call.)

**Modules.** A module declares its id, name, icon, hotkey, settings fields and connection help, and has two methods: `test(ctx)` and `collect(ctx)`. `collect` returns one or more *nodes* (most modules return one; Omada returns one per device). A node carries:

- `metrics`: a flat set of standard names (`cpu_pct`, `mem_pct`, `disk_pct`, `temp_c`, `net_rx_bps`, `net_tx_bps`, `power_w`, `uptime_s`) plus any of its own it wants graphed, such as `dns_queries` or `inference_ms`;
- `checks`: as above;
- `sections`: display blocks in a few generic kinds (key and value list, table, bar list). The page draws these kinds without knowing which system they came from, which is what keeps a new system to one Python file.

**Polling.** Each enabled module runs on its own timer in its own worker, so a system that hangs cannot delay the others. Default every 30 seconds, adjustable per system, with a time limit per poll and slower retries while a system is down. Rates (CPU percent, bytes per second) are worked out from the difference between two polls. Long-lived connections (SSH, the Pi-hole session, the Home Assistant socket, the Omada token) are kept by the module between polls and rebuilt on failure.

**History.** Every metric value is stored in SQLite as a raw sample kept for 24 hours, and rolled into 5-minute averages with minimum and maximum kept for 30 days. Both lengths are settings. Sections are kept as the latest snapshot only. Open and past problems are stored so the dashboard survives a restart.

**Web.** The page fetches one overview document every few seconds and the open system's detail on its own timer. Sparklines and graphs are inline SVG drawn by the page. Same single-password sign-in, session cookie and request header guard as Soteria.

**Container.** Port **8585** (Soteria is 8484). `/config` at `/mnt/user/appdata/argus`. Read-only mappings for `/proc`, `/sys` and `/var/local/emhttp`. The Docker socket is optional, as is `--runtime=nvidia`. The README says plainly that a mounted Docker socket gives full control of Docker even though Argus only reads from it, and names a socket proxy as the safer choice. Image built by the same GitHub workflow as Soteria, with an Unraid template.

**Demo mode.** `ARGUS_DEMO=1` swaps every module for one that produces believable moving numbers for the whole lab, including a failure or two. It is used to build and check the page without the real systems, and for the README screenshots. (My call.)

**Tests.** Each module is tested against saved sample answers from its system (faked HTTP, faked SSH output, a fake `/proc` tree). The engine is tested for holding times, flapping, alert-once behavior, quiet windows, rollups and pruning. The server is tested like Soteria's. A module counts as finished only after SAVE AND TEST passes against the real system in Brian's lab.

**Working against the real lab (my call).** Modules are first written from each system's current documentation and tested on made-up samples. Then Argus runs on the Mac mini, which sits on the same network, and Brian types each login into Argus's own SETUP form; the logins never pass through the chat. `python -m argus sample <system>` saves that system's raw answers with secrets removed, and those become the test samples. Versions seen on 2027-01-01: Omada controller 5.15.24.21, Pi-hole core 6.4.3 with web 6.6, Home Assistant answering at `.220`, Unraid's web page answering at `.155`. Frigate did not answer on port 5000 or 8971, and the last session note on the Unraid recovery says the array was not started, so UNRAID, DOCKER and FRIGATE are verified last, when the server is back to normal.

**Publishing.** Creating the GitHub repository, the first push and the container image are Brian's go-ahead, asked for when the build works. Another Docker app is already called Argus (a release checker), so the Unraid template and container are named `argus-monitor` to avoid a clash; the page and the repository stay Argus. (My call.)

## The Mac menu bar app

Brian asked for this on 2027-01-01. It mirrors the Soteria menu bar app (`~/dev/apps/Soteria-Apps/Mac`): Swift, XcodeGen, macOS 14 or newer, sandboxed, the same fonts and theme, and it only reads. The details below are my calls.

- **Where it lives.** A new repository `~/dev/apps/Argus-Apps` with a `Mac` folder, the same shape as Soteria-Apps, so other platforms can follow.
- **How it connects.** It signs in with the Argus web password (kept in the Keychain) and reads `/api/overview`: every minute, every 5 seconds while its panel is open, every 15 seconds while a problem is open. Redirects are not followed, and a refused password stops the retries, as in Soteria.
- **The icon.** `A` when all is clear, `!` for a warning, a red `!` for a critical or down system, a faded slash when Argus does not answer.
- **The panel.** Overall status, then one line per system with its status and the one number that matters most, open problems with how long they have been open, total watts, and OPEN ARGUS.
- **Alerts.** A notification when a problem opens and when it resolves, each announced once, also across restarts of the app. Argus decides what a problem is (holding times, quiet windows), so the app and the web page never disagree: the overview carries the list of open problems with a stable id for each.
- **The heartbeat.** Soteria's app stays quiet when the server is unreachable. This one must not: after 5 minutes without an answer it notifies once ("Argus is not answering"), and once more when Argus is back. The time is a setting. Waking from sleep restarts the count, so opening the lid away from home does not fire it.
- **Order of work.** Built last, once `/api/overview` is settled, and tested against a demo-mode Argus.

## What the builder decides

- Exact API paths and fields per system, checked against each system's current documentation and then against the real thing. The Omada Open API, Frigate's statistics and Pi-hole 6's API have all changed between versions.
- Table layouts, the overview document's shape, poll and page refresh defaults.
- Which pfSense services count as "key", and which commands read them.
- Icons, tile order and hotkeys.

## Known limits to say out loud in the README

- pfSense needs an admin SSH login for the full picture. Firewall state numbers need root, and gateway latency and loss probably do too (to be confirmed on the real firewall). Admin over SSH is the default the form asks for; Argus only ever runs a fixed list of read commands.
- Argus on Unraid must be allowed to reach the Omada controller once the planned management VLAN rules are in place.
- The Mac reports thermal state (nominal, fair, serious), not degrees, unless the optional step is done.
- Home Assistant temperature and host CPU need the System Monitor integration turned on.
- Component power figures are not wall power.
- Unraid hardware detail needs Argus to run on the Unraid box.

## Later

- An outbound heartbeat to an outside service, for when the Mac is off too.
- UPS tile (apcupsd or NUT): load, watts, battery, runtime.
- A tile that reads Soteria's backup status (needs a read-only token added to Soteria).
- Certificate expiry and simple "is this web page up" checks.
- K3s cluster and Proxmox nodes.
- A generic "Linux box over SSH" tile.
