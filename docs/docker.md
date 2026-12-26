# Docker

How to run tv-calibration in a container, on its own, with Compose or on Unraid, and how to connect it to a meter and Dogegen on a separate Windows PC.

| Section | Use it for |
| --- | --- |
| [Standalone Container](#standalone-container) | Most installs |
| [Docker Compose](#docker-compose) | Adding the LiteLLM proxy and a Samba share |
| [Unraid](#unraid) | The included container template |
| [Full Split-Host](#full-split-host) | Server on one machine, meter and Dogegen on a Windows PC |
| [Troubleshooting](#troubleshooting) | Connection and watch folder errors |

> [!WARNING]
> The app, the ZRO Bridge and the Dogegen agent have no authentication. Keep all three on a trusted network.

## Standalone Container

CI publishes `ghcr.io/jweber93/tv-calibration:latest` from `main` after every check passes.

```bash
docker run -d --name tv-cal \
  -p 8000:8000 \
  -v tv-cal-sessions:/app/.sessions \
  -v tv-cal-history:/app/.calibration-history \
  -v tv-cal-prefs:/app/.prefs \
  -v /path/to/zro-drops:/data/zro-drops \
  -e WATCH_ROOT=/data/zro-drops \
  ghcr.io/jweber93/tv-calibration:latest
```

Open `http://<docker-host>:8000` and enter `/data/zro-drops` as the watch folder.

| Container path | Contents |
| --- | --- |
| `/app/.sessions` | Calibration sessions, deleted after 7 days without changes |
| `/app/.calibration-history` | Per-TV history |
| `/app/.prefs` | Saved preferences. Mount the directory, not the file inside it. |
| `/data/zro-drops` | CSV files exported by ColourSpace |

`WATCH_ROOT` is needed because the server only watches folders inside it. The default is the container user's home directory, so without it `/data/zro-drops` is rejected.

To build the image yourself:

```bash
docker build -t tv-calibration/calcore-server:latest .
```

## Docker Compose

```bash
docker compose up -d
```

| Service | Port | Purpose |
| --- | --- | --- |
| `calcore-server` | 8000 | App and API, built from this checkout |
| `litellm` | 4000, loopback only | Optional LLM proxy |
| `samba` | 139, 445 | Shares the `calcore-zro` volume as `zro-drops` (user `zro`, password `zro`) |

The Samba login is a published default. Change it in `docker-compose.yml` before using the share on a network you do not control.

### Edit the Compose File First

The shipped `calcore-server` service already persists sessions, preferences and calibration history through the named volumes `calcore-sessions`, `calcore-prefs` and `calcore-history`. It does not include everything a lasting setup needs. Edit it in `docker-compose.yml`:

| To get | Change on `calcore-server` |
| --- | --- |
| Auto-import from the Samba share | Mount `calcore-zro` at `/data/zro-drops` and set `WATCH_ROOT=/data/zro-drops` |
| A remote ZRO Bridge or Dogegen agent | Fill in `ZRO_BRIDGE_URL` and `DOGEGEN_AGENT_URL` in the file. They are set to empty there, so exporting them in your shell has no effect. You can also set both in the app. |

> [!WARNING]
> **Migrating from an older image:** state written before this fix lived inside the container, not in a volume. Copy `/app/.sessions`, `/app/.prefs` and `/app/.calibration-history` out of the old container and into the new named volumes before starting the recreated stack, or that state is lost:
>
> ```bash
> # 1. Stop the old container first so no file is copied mid-write, then copy
> #    the state out of it to the host.
> docker stop <old-container>
> docker cp <old-container>:/app/.sessions /tmp/migrate-sessions
> docker cp <old-container>:/app/.prefs /tmp/migrate-prefs
> docker cp <old-container>:/app/.calibration-history /tmp/migrate-history
> # 2. Recreate the stack WITHOUT starting it: the app loads state once at
> #    startup, so starting first can overwrite migrated files with empty
> #    state. Then copy each host copy into the compose-managed volumes via
> #    the service itself — Compose prefixes declared volumes with the project
> #    name, so a plain `docker run -v calcore-sessions:...` would target an
> #    orphan, unprefixed volume the app never mounts.
> docker compose up --no-start --force-recreate
> docker compose run --rm --no-deps --entrypoint sh -v /tmp/migrate-sessions:/src:ro calcore-server -c 'cp -a /src/. /app/.sessions/'
> docker compose run --rm --no-deps --entrypoint sh -v /tmp/migrate-prefs:/src:ro calcore-server -c 'cp -a /src/. /app/.prefs/'
> docker compose run --rm --no-deps --entrypoint sh -v /tmp/migrate-history:/src:ro calcore-server -c 'cp -a /src/. /app/.calibration-history/'
> # 3. Start the stack.
> docker compose up -d
> ```
>
> The `cp -a /src/. /dst/` content-copy form copies the contents into the mount itself, so re-running it never nests the directory.

For the `litellm` service, see [AI Assistant](ai-assistant.md#litellm-proxy).

## Unraid

[`unraid-template.xml`](../unraid-template.xml) defines the port, the four mounts above, and fields for the Dogegen agent and ZRO Bridge URLs.

1. Add a container using the template, or enter the same values by hand.
2. Point **ZRO Drops Share** at the host folder ColourSpace will export to.
3. Add a `WATCH_ROOT` variable with the value `/data/zro-drops`. The template does not include it.
4. Share that host folder over SMB from Unraid, and map it on the Windows PC as the ColourSpace export folder.
5. Open `http://<unraid-ip>:8000` and enter `/data/zro-drops` as the watch folder.

Unraid cannot run `Dogegen.exe`. Use the split-host setup below.

## Full Split-Host

The container never touches the meter or HDMI output. Two small HTTP services on the Windows PC do that:

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#f3e8ff', 'primaryBorderColor': '#7c3aed', 'primaryTextColor': '#1f1235', 'lineColor': '#8b5cf6', 'edgeLabelBackground': '#f3e8ff', 'clusterBkg': 'transparent', 'clusterBorder': '#8b5cf6', 'titleColor': '#8b5cf6'}}}%%
flowchart LR
    C["tv-calibration<br/>container"] -->|":7070"| B["ZRO Bridge"]
    C -->|":7071"| G["Dogegen agent"]
    subgraph PC["Windows PC"]
        B --> Z["ColourSpace ZRO + meter"]
        G --> D["Dogegen"]
    end
    Z -->|"CSV over SMB"| C
```

1. **Start both services on the Windows PC.** Download `windows-companion-tools.zip` from [Releases](https://github.com/jweber93/tv-calibration/releases) and follow the [Windows Companion instructions](../tools/windows-companion-tools/README.md). To run from source instead, use `tools/windows-companion-tools/start.bat` with Python 3.10 or later. If ColourSpace runs on the same PC, first change the [agent's Resolve port settings](measurement-hardware.md#dogegen).

2. **Check both from the Docker host:**

   ```bash
   curl http://<windows-pc-ip>:7070/status
   curl http://<windows-pc-ip>:7071/status
   ```

3. **Point the app at them.** Set `ZRO_BRIDGE_URL=http://<windows-pc-ip>:7070` and `DOGEGEN_AGENT_URL=http://<windows-pc-ip>:7071` on the container, or enter both URLs in the app's side panel.

4. **Make the ColourSpace export folder reachable** from the container, using the `/data/zro-drops` mount.

`DOGEGEN_PATH` only applies when the server and Dogegen share a machine. It is ignored when an agent URL is set.

ADB control is not available in the container, because the image does not include `adb`. Autocal falls back to manual instructions.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| "Watch path must be within allowed directory" | Set `WATCH_ROOT` to the mounted folder or one of its parents. |
| "Cannot reach ZRO Bridge" or "Dogegen agent unreachable" | Repeat the `curl` checks from the Docker host. Allow inbound TCP 7070 and 7071 in Windows Firewall. |
| An environment variable seems to be ignored | A URL saved in the app overrides it. Change it in the app. |
| ColourSpace cannot connect to Dogegen | Check the agent's [Resolve port settings](measurement-hardware.md#dogegen). |
| The bridge is reachable but measuring fails | Make sure `backend` in `bridge.json` matches the software you are running. |
| A Tailscale MagicDNS name does not resolve in the container | Use the PC's Tailscale IP, or add `--dns=100.100.100.100` to the container's arguments. |
| Sessions disappear after an update | Mount the three `/app/.*` paths listed under [Standalone Container](#standalone-container). |
