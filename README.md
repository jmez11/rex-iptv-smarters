# rex-iptv-smarters

A [rex](https://notes.debridmediamanager.com/rex/) Live TV & library addon for **IPTV Smarters / Xtream Codes** providers, built following the [Rex IPTV Addon Tutorial](https://notes.debridmediamanager.com/rex/addon-iptv/).

## Features

- **Standard-library Python 3 only** — no pip dependencies; uses `ffmpeg`/`ffprobe` (bundled in the Docker image).
- **Continuous MPEG-TS → Local HLS relay (`stream_mode: "ts"`):** Opens a single continuous `.ts` stream per active channel (just like the official IPTV Smarters app, avoiding short-lived `.m3u8` token expirations and `403` errors) and slices it into 2-second local HLS segments with `ffmpeg -c copy` (~0% CPU, zero re-encoding). Idle relays are automatically stopped after 35 seconds.
- **Smart probing + caching:**
  - `probe_mode: "http"` filters out dead channels with a fast `#EXTM3U` check, caching working channels (`probe_hours: 168`) and dead channels (`dead_probe_hours: 24`) in `state.json`.
  - `event_categories` bypass probing so off-air sports/PPV event channels stay listed with their dynamic game titles and play as soon as they go live.
  - **On-play real `ffprobe` upgrade:** Automatically probes a channel's real codec (e.g., HEVC vs H.264) on first playback and saves it to `state.json` so `rex` handles every codec properly without slow upfront `ffprobe` scans.
- **EPG & Live TV Guide:**
  - `epg_mode: "xmltv"` fetches the full multi-day guide in 1 request (`xmltv.php`), skipping malformed entries where `end <= start`.
  - Automatic free **[epgshare01](https://epgshare01.online/epgshare01/)** fallback (`epgshare_fallback: true`, cached 12h in `/data/epg_cache/`) fills missing channels by name when provider XMLTV has gaps.
  - Preserves previously cached guide programmes in `guides.json` so channels are never blanked by transient EPG drops.
  - Populates each library item's **Now / Next** summary (and optionally title via `title_includes_now: true`), refreshed on sync and on playback.
  - Generates 6-hour placeholder guide blocks (`placeholder_guide: true`) for channels without XMLTV data (24/7 and event channels).
- **2:3 Framed Posters + `iptv-org` Fallback:**
  - Lazily renders every channel logo onto a clean `600×900` 2:3 poster (auto-picking dark `#1a1a2e` or light `#f2f2f2` backgrounds) and caches them in `/data/thumbs/`.
  - Falls back to the [iptv-org](https://github.com/iptv-org/api) logo database when provider icons are missing/dead, and generates a clean text poster if no logo exists.
- **Automatic empty collection cleanup:** When mounted with `rex`'s `claim_state.json`, automatically removes 0-item collections left behind after removing categories.

---

## Docker / Portainer Setup

This addon is designed to run on the same Docker bridge network as `rex` with no host ports exposed and non-root file ownership (`user: "1000:1000"`).

### 1. Create the config directory on the Docker host

```bash
mkdir -p /srv/rex/iptv-smarters
```

Create `/srv/rex/iptv-smarters/config.json` (see [config.example.json](config.example.json)):

```json
{
  "server_url": "http://your-provider.example.com:8080",
  "username": "YOUR_USERNAME",
  "password": "YOUR_PASSWORD",
  "rex_url": "http://rex:32400",
  "listen": "0.0.0.0:9984",
  "relay_url": "http://rex-iptv-smarters:9984",
  "source": "smarters",
  "library": "IPTV Smarters",
  "categories": ["1"],
  "event_categories": [],
  "first_channel_number": 1000,
  "stream_mode": "ts",
  "probe_mode": "http",
  "probe_hours": 168,
  "dead_probe_hours": 24,
  "epg_mode": "xmltv",
  "interval_minutes": 180,
  "cache_thumbs": true,
  "iptv_org_logos": true,
  "placeholder_guide": true,
  "state_file": "/data/state.json"
}
```

### 2. Add to your Docker Compose / Portainer stack

Portainer can build directly from this GitHub repository — no manual `docker build` needed on failover:

```yaml
services:
  rex:
    image: ghcr.io/debridmediamanager/rex:nightly
    container_name: rex
    hostname: rex
    restart: unless-stopped
    user: "1000:1000"
    ports:
      - "32500:32400"
    command: --announce-url https://rex.example.com:443
    volumes:
      - /srv/rex/config:/config
    # Optional Intel/AMD hardware transcoding (replace 993 with your `getent group render` GID):
    # devices:
    #   - /dev/dri:/dev/dri
    # group_add:
    #   - "993"

  rex-iptv-smarters:
    build: https://github.com/jmez11/rex-iptv-smarters.git#main
    container_name: rex-iptv-smarters
    restart: unless-stopped
    user: "1000:1000"
    depends_on:
      - rex
    volumes:
      - /srv/rex/iptv-smarters:/data
      # Optional: enables automatic cleanup of empty collections after removing categories
      - /srv/rex/config/claim_state.json:/rex-config/claim_state.json:ro
```

### Docker Notes

- **Permissions (`user: "1000:1000"`):** Replace `1000:1000` with your host user's `id -u` / `id -g` so all files under `/srv/rex` stay owned by your user without `sudo`.
- **Reverse Proxy / Cloudflare Tunnel:** Point your HTTP reverse proxy/tunnel at `http://<host>:32500` and **block `/rex/*`** at the proxy so `rex`'s unauthenticated feed API stays internal-only.
- **Trimming >50% of channels at once:** `rex` refuses snapshots that remove more than half of a source's channels (`409`). Temporarily add `environment: ["REX_FORCE=1"]` to `rex-iptv-smarters` for one sync, then remove it.
- **Sharing in Plex:** Once the first sync finishes, sign into `app.plex.tv` as the Plex account that claimed `rex` and grant access to the **IPTV Smarters** library in **Settings → Manage Library Access**.

---

## Configuration Reference

| Key | Default | Description |
|---|---|---|
| `server_url` | *(required)* | Xtream Codes base URL (e.g. `http://provider.example.com:8080`) |
| `username`, `password` | *(required)* | Provider login credentials |
| `user_agent` | `IPTVSmartersPro` | `User-Agent` header sent to provider API and streams |
| `rex_url` | `http://rex:32400` | Address of your `rex` server |
| `listen` | `0.0.0.0:9984` | Bind address for the local relay HTTP server |
| `relay_url` | `http://<listen>` | Address `rex` uses to reach this addon (e.g. `http://rex-iptv-smarters:9984`) |
| `source` | `smarters` | Source name registered in `rex` |
| `library` | `IPTV Smarters` | Library title shown in Plex |
| `categories` | `[]` | Category IDs or names to include (`[]` = all) |
| `event_categories` | `[]` | Category IDs or names that skip probing (ideal for off-air sports/PPV slots) |
| `first_channel_number` | `1000` | Starting Live TV channel number (kept clear of other Live TV addons) |
| `stream_mode` | `ts` | `ts` (continuous `.ts` sliced locally to HLS via `ffmpeg -c copy`) or `hls` (`.m3u8` proxy) |
| `probe_mode` | `http` | `http` (fast `#EXTM3U` check), `skip` (no probing), or `ffprobe` (full upfront probe) |
| `probe_hours` | `168` | Hours to cache working channel probes in `state.json` |
| `dead_probe_hours` | `24` | Hours to cache dead/offline channel probes in `state.json` |
| `epg_mode` | `xmltv` | `xmltv` (single `xmltv.php` download), `api` (per-channel), or `none` |
| `interval_minutes` | `180` | Minutes between sync cycles |
| `cache_thumbs` | `true` | Render and cache 2:3 framed PNG posters in `/data/thumbs/` |
| `iptv_org_logos` | `true` | Fall back to `iptv-org` channel logos when provider icons are missing/dead |
| `placeholder_guide` | `true` | Fill 6-hour Live TV guide blocks with channel name when no XMLTV EPG exists |
| `title_includes_now` | `false` | Append currently airing show to library title (`Channel — Show`) |
| `state_file` | `state.json` | Path to persistent channel numbers and probe cache |

---

## Local CLI Usage

```bash
# List available live categories and their IDs
python3 iptv_smarters.py --config config.json --list-categories

# Test fetching/probing without pushing to rex
python3 iptv_smarters.py --config config.json --dry-run --limit 10

# Run a single sync and exit
python3 iptv_smarters.py --config config.json --once
```
