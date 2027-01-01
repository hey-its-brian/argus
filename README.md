# Argus

One web page that shows the health of a home lab: the hardware (processor, memory, storage, temperature, network, power, uptime) and the software running on it (services, containers, cameras, clients). It runs as a single Docker container, installs nothing on the systems it watches, and looks like [DECK//OS](https://github.com/hey-its-brian/tab5-cyberdeck). It is the sibling of [Soteria](https://github.com/hey-its-brian/soteria), which backs the same systems up.

![Dashboard](docs/images/dashboard.png)
![Systems](docs/images/systems.png)

## What it watches

| System | Hardware | Services and specifics | How it connects |
| --- | --- | --- | --- |
| Unraid | CPU, RAM, load, temperatures, network, uptime, CPU watts when the kernel reports them, graphics card with the Nvidia runtime | Array state, parity check, every disk with temperature, state, errors and fill level, cache pools | Read-only mapped folders |
| Docker | CPU and RAM per container | Each container: state, health, restarts, image, uptime | Docker socket, or a socket proxy |
| pfSense | CPU, RAM, disk, temperature, traffic per interface, uptime | Gateway latency and loss, firewall states, key services, WireGuard tunnels | SSH |
| Pi-hole 6 | CPU, RAM, temperature and uptime of its host | Queries, percent blocked, clients, blocking on or off, age of the block lists, updates, and a real DNS lookup through it | Web address and password |
| Omada | Per switch and access point: CPU, RAM, uptime, traffic, PoE watts | Controller: devices and clients. Switch: every port with link speed and PoE. Access point: clients per radio | Controller Open API |
| Frigate | CPU and RAM of Frigate, graphics card load, recording storage | Every camera's frame rates, detector speed, version and updates | Web address |
| Mac | CPU, RAM, disk, network, uptime, heat throttling, chip watts with one extra step | The busiest processes | SSH (Remote Login) |
| Home Assistant | Disk, plus CPU, RAM and temperature from System Monitor | Version, unavailable entities, add-ons, pending updates, repair issues | Web address and access token |

Omada is one login and several tiles: the controller, and every switch and access point it has adopted, each get their own. You can add more than one system of a kind, such as a second Docker host.

## Install

**Unraid:** open a terminal on the server and run

```
wget -P /boot/config/plugins/dockerMan/templates-user https://raw.githubusercontent.com/hey-its-brian/argus/main/unraid/argus-monitor.xml
```

Then go to Docker > Add Container and pick `argus-monitor` from the template list. (Another Docker app is already called Argus, so the container is named `argus-monitor`.)

**Anywhere else:** edit the folders in [docker-compose.yml](docker-compose.yml) and run `docker compose up -d`. To build it yourself, run `docker build -t argus-monitor .`

Open `http://your-server:8585` and choose a password. Then open SYSTEMS, pick a grey tile, read HOW TO CONNECT, fill in SETUP, press SAVE AND TEST, and turn it on.

Forgot the password? `docker exec argus-monitor python -m argus reset-password`

**Graphics card numbers on Unraid:** install the Nvidia driver plugin, then add `--runtime=nvidia` under Extra Parameters and a variable `NVIDIA_VISIBLE_DEVICES=all` to the Argus container. The UNRAID tile then shows the card's load, temperature, fan and watts.

## How it works

- **Nothing is installed on the systems it watches.** Argus reaches each one the way you would: its web API, SSH, or a folder mapped read-only. It only ever reads. The one command it runs over SSH is fixed and shown in the event log.
- **One connection per system.** Sessions, tokens and SSH connections are kept and reused between polls, so Argus does not fill the login logs or session tables of the systems it watches.
- **Each system is polled on its own timer:** every 30 seconds (Home Assistant every 60) unless you change it on its SETUP tab.
- **Status** is OK, WARN, CRIT, DOWN or STALE. A reading has to stay bad for its holding time before it counts as a problem, and stay good as long before the problem closes, so a value hovering at its limit does not alert every minute. The limits are set per system.
- **Alerts** can go to ntfy, Discord or a webhook: once when a problem opens, once when it closes. Quiet hours hold them back without losing them.
- **History** is kept in full for a day, then as five-minute averages for a month. Every number on a system's page has a graph for the last hour, day, week or month.
- **A system that stops answering** shows as DOWN after two missed polls. A poll that hangs is not started a second time.
- **A menu bar app for the Mac** lives in [Argus-Apps](https://github.com/hey-its-brian/Argus-Apps). It shows the same status, notifies you when a problem opens or clears, and raises the alarm when Argus itself stops answering, which Argus cannot do for itself.

### Power

Power appears wherever something reports it, and the dashboard says where each figure came from:

| Label | Source |
| --- | --- |
| CPU+GPU | Unraid: the processor's own counter (Intel RAPL), plus the graphics card with the Nvidia runtime |
| POE | An Omada access point: what its switch port is feeding it |
| CHIP | A Mac: `powermetrics`, after one sudo rule is added |
| WALL | Any system: a metering plug in Home Assistant, named in that system's "Power sensor in Home Assistant" field |

A switch's PoE total is graphed on its own page but not added to the dashboard total, because the access points it feeds are already counted.

### Log levels

| Level | Meaning |
| --- | --- |
| INFO | Something worked |
| NOTICE | Anything out of the ordinary that is not a failure |
| WARNING | Every problem and failure |
| DEBUG | Every request Argus sends |

## Known limits

- pfSense needs an admin SSH login for the full picture. The firewall's state table and the gateway monitor are only readable by root. Argus only ever runs a fixed list of read commands.
- Argus must be allowed to reach the Omada controller. Keep that in mind when adding VLAN rules for a management network.
- A Mac reports whether macOS is slowing the processor because of heat, not degrees. Chip power needs one sudo rule. A sleeping Mac shows as DOWN.
- Home Assistant temperature and host CPU need the System Monitor integration turned on. Add-ons and host details need a token from an administrator.
- Component power figures are not wall power.
- Unraid hardware detail needs Argus to run on the Unraid box.
- The Pi-hole DNS test runs every five minutes, so a resolver that stops answering is noticed within about seven.
- Omada access points show clients per radio but not channel load.

## Security

- Logins you save are encrypted in `/config`, but the key is stored there too. Protect that folder.
- Host folders are mapped read-only.
- **The Docker socket is optional, and it is powerful.** Mapping `/var/run/docker.sock` gives a container full control over Docker on that server, also when the mapping is read-only. Argus only sends read requests, but the safer way is a socket proxy such as `tecnativa/docker-socket-proxy` with `CONTAINERS=1`, which passes on read requests only. Then choose "An address" on the DOCKER tile and enter the proxy's address.
- Use the least an account needs: a viewer role in Omada and Frigate, an app password in Pi-hole.
- The web page is plain HTTP. Keep it on your own network or put it behind a reverse proxy.

## Adding a system

Add one file to [argus/modules](argus/modules). It describes its settings and has a `collect` function that returns readings and checks. The tile, forms, graphs, limits, alerts and log come with it. [base.py](argus/modules/base.py) starts with a short example, and [pihole.py](argus/modules/pihole.py) is a small real one.

## Development

```
pip install -r requirements.txt pytest ruff
ARGUS_CONFIG_DIR=./config python -m argus
pytest
```

`ARGUS_DEMO=1` starts Argus with a made-up lab, which is how the screenshots above were taken.

`python -m argus sample <system-id>` polls one system once and saves every raw answer to `config/samples/`, with passwords, tokens, serial numbers, hardware addresses and public IP addresses taken out. That is how a real answer becomes a test. Read the files before sharing them anyway.

## Credits

Fonts: [Orbitron](https://github.com/theleagueof/orbitron) and [Share Tech Mono](https://fonts.google.com/specimen/Share+Tech+Mono), both under the SIL Open Font License. Icons: [Material Design Icons](https://pictogrammers.com/library/mdi/), Apache 2.0.
