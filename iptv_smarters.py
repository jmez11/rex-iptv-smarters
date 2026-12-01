#!/usr/bin/env python3
"""rex-iptv-smarters: a rex addon for hardcoded-URL IPTV Smarters (Xtream Codes) providers.

Standard library only; requires ffprobe (auto-detected on PATH or configured via config.json).
Follows https://notes.debridmediamanager.com/rex/addon-iptv/
"""
import argparse
import base64
import concurrent.futures
import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = logging.getLogger("rex-iptv-smarters")

DEFAULTS = {
    "server_url": "",
    "username": "",
    "password": "",
    "user_agent": "IPTVSmartersPro",
    "rex_url": "http://rex:32400",
    "listen": "0.0.0.0:9984",
    "relay_url": None,
    "source": "smarters",
    "library": "IPTV Smarters",
    "directory": "tv",
    "categories": [],
    "event_categories": [],
    "first_channel_number": 1000,
    "probe_mode": "http",  # "http" (fast #EXTM3U check), "skip" (instant, matches APK), or "ffprobe"
    "stream_mode": "ts",  # "ts" (continuous MPEG-TS like APK, sliced to local HLS via ffmpeg -c copy) or "hls"
    "placeholder_guide": True,  # fill 6h guide blocks with channel name when no XMLTV EPG exists
    "title_includes_now": False,  # if true, appends currently airing show to library title ("Channel — Show")
    "epg_mode": "xmltv",  # "xmltv" (1 request, matches APK), "api" (per-channel), or "none"
    "epgshare_fallback": True,  # fill missing channel EPGs from free epgshare01.online feeds
    "epgshare_files": [
        "epg_ripper_US2.xml.gz",
        "epg_ripper_US_LOCALS1.xml.gz",
        "epg_ripper_US_SPORTS1.xml.gz",
        "epg_ripper_CA2.xml.gz",
        "epg_ripper_UK1.xml.gz",
        "epg_ripper_IN1.xml.gz",
    ],
    "epgshare_hours": 12,
    "epg_workers": 12,
    "probe_workers": 5,
    "probe_hours": 168,
    "dead_probe_hours": 24,
    "interval_minutes": 180,
    "cache_thumbs": True,
    "iptv_org_logos": True,
    "plex_token": None,
    "rex_claim_file": "/rex-config/claim_state.json",
    "ffprobe": None,
    "ffmpeg": None,
    "state_file": "state.json",
}

IPTV_ORG_API = "https://iptv-org.github.io/api"
EPGSHARE01_BASE = "https://epgshare01.online/epgshare01/"
POSTER_DARK, POSTER_LIGHT = "0x1a1a2e", "0xf2f2f2"
POSTER_W, POSTER_H, POSTER_BOX = 600, 900, 480

SYNTHETIC_HLS_INFO = {
    "streams": [
        {
            "index": 0,
            "codec_name": "h264",
            "codec_long_name": "H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10",
            "profile": "High",
            "codec_type": "video",
            "width": 1920,
            "height": 1080,
            "coded_width": 1920,
            "coded_height": 1080,
            "sample_aspect_ratio": "1:1",
            "display_aspect_ratio": "16:9",
            "pix_fmt": "yuv420p",
            "level": 40,
            "r_frame_rate": "30000/1001",
            "avg_frame_rate": "30000/1001",
            "time_base": "1/90000",
        },
        {
            "index": 1,
            "codec_name": "aac",
            "codec_long_name": "AAC (Advanced Audio Coding)",
            "profile": "LC",
            "codec_type": "audio",
            "sample_fmt": "fltp",
            "sample_rate": "48000",
            "channels": 2,
            "channel_layout": "stereo",
            "time_base": "1/90000",
        },
    ],
    "format": {
        "nb_streams": 2,
        "nb_programs": 1,
        "format_name": "hls",
        "format_long_name": "Apple HTTP Live Streaming",
        "probe_score": 100,
    },
}

WIN_FFPROBE_FALLBACKS = [
    r"C:\Program Files\Virtual Desktop Streamer\ffprobe.exe",
    r"C:\ffmpeg\bin\ffprobe.exe",
]


def load_config(path):
    cfg = dict(DEFAULTS)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    if not cfg.get("relay_url"):
        host, port = cfg["listen"].rsplit(":", 1)
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        cfg["relay_url"] = f"http://{host}:{port}"
    cfg["server_url"] = cfg["server_url"].rstrip("/")
    cfg["rex_url"] = cfg["rex_url"].rstrip("/")
    cfg["relay_url"] = cfg["relay_url"].rstrip("/")
    if not cfg.get("ffprobe"):
        found = shutil.which("ffprobe")
        if not found and os.name == "nt":
            for cand in WIN_FFPROBE_FALLBACKS:
                if os.path.exists(cand):
                    found = cand
                    break
        cfg["ffprobe"] = found or "ffprobe"
    if not cfg.get("ffmpeg"):
        found_ff = shutil.which("ffmpeg")
        if not found_ff and cfg["ffprobe"] and os.path.isabs(cfg["ffprobe"]):
            cand = os.path.join(os.path.dirname(cfg["ffprobe"]), "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            if os.path.exists(cand):
                found_ff = cand
        cfg["ffmpeg"] = found_ff or "ffmpeg"
    return cfg


def http_get_bytes(url, user_agent, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def http_get_json(url, user_agent, timeout=30):
    data = http_get_bytes(url, user_agent, timeout=timeout)
    return json.loads(data.decode("utf-8", "replace") or "{}")


class XtreamClient:
    """Talks to the IPTV Smarters / Xtream Codes backend (player_api.php & xmltv.php)."""

    def __init__(self, server_url, username, password, user_agent="IPTVSmartersPro"):
        self.server_url = server_url.rstrip("/")
        self.username = username
        self.password = password
        self.user_agent = user_agent

    def _api_url(self, action=None, **params):
        q = {"username": self.username, "password": self.password}
        if action:
            q["action"] = action
        q.update(params)
        return f"{self.server_url}/player_api.php?{urllib.parse.urlencode(q)}"

    def auth_info(self):
        return http_get_json(self._api_url(), self.user_agent, timeout=20)

    def live_categories(self):
        data = http_get_json(self._api_url("get_live_categories"), self.user_agent, timeout=30)
        return data if isinstance(data, list) else []

    def live_streams(self, category_id=None):
        params = {"category_id": str(category_id)} if category_id is not None else {}
        data = http_get_json(self._api_url("get_live_streams", **params), self.user_agent, timeout=120)
        return data if isinstance(data, list) else []

    def stream_url(self, stream_id):
        return f"{self.server_url}/live/{self.username}/{self.password}/{stream_id}.m3u8"

    def ts_stream_url(self, stream_id):
        return f"{self.server_url}/live/{self.username}/{self.password}/{stream_id}.ts"

    def channel_epg_api(self, stream_id):
        """Fetch per-channel EPG from Xtream get_simple_data_table (fast, UTC timestamps)."""
        url = self._api_url("get_simple_data_table", stream_id=str(stream_id))
        data = http_get_json(url, self.user_agent, timeout=20)
        listings = data.get("epg_listings") if isinstance(data, dict) else []
        if not listings:
            return []
        now = time.time()
        lo = now - 3 * 3600
        hi = now + 7 * 86400
        programmes = []
        for entry in listings:
            try:
                start_ts = int(entry.get("start_timestamp") or 0)
                stop_ts = int(entry.get("stop_timestamp") or 0)
            except (TypeError, ValueError):
                continue
            if not start_ts or not stop_ts or stop_ts <= start_ts:
                continue
            if stop_ts <= lo or start_ts >= hi:
                continue
            title = decode_b64(entry.get("title", "")) or "?"
            desc = decode_b64(entry.get("description", ""))
            prog = {
                "start": datetime.fromtimestamp(start_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                "end": datetime.fromtimestamp(stop_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                "title": title,
            }
            if desc:
                prog["summary"] = desc
            programmes.append(prog)
        return programmes

    def xmltv_guides(self, wanted_epg_ids):
        """Download xmltv.php and extract programmes for wanted epg_channel_id values."""
        if not wanted_epg_ids:
            return {}
        q = urllib.parse.urlencode({"username": self.username, "password": self.password})
        url = f"{self.server_url}/xmltv.php?{q}"
        LOG.info("downloading XMLTV guide from %s/xmltv.php ...", self.server_url)
        raw = http_get_bytes(url, self.user_agent, timeout=180)
        return parse_xmltv_bytes(raw, wanted_epg_ids)


def parse_xmltv_bytes(raw, wanted_ids):
    """Parse XMLTV bytes and return {channel_id: [programmes]} for wanted_ids."""
    if not wanted_ids:
        return {}
    now = datetime.now(timezone.utc)
    lo = (now - timedelta(hours=3)).strftime("%Y%m%d%H%M%S")
    hi = (now + timedelta(days=7)).strftime("%Y%m%d%H%M%S")
    found = {cid: [] for cid in wanted_ids}
    for _, el in ET.iterparse(io.BytesIO(raw)):
        if el.tag == "programme":
            start, stop, ch = el.get("start", ""), el.get("stop", ""), el.get("channel")
            if ch in found and start and stop and stop[:14] > lo and start[:14] < hi:
                try:
                    start_iso = xmltv_time_to_iso(start)
                    end_iso = xmltv_time_to_iso(stop)
                    if datetime.fromisoformat(end_iso) > datetime.fromisoformat(start_iso):
                        p = {
                            "start": start_iso,
                            "end": end_iso,
                            "title": el.findtext("title") or "?",
                            "summary": el.findtext("desc"),
                            "categories": [c.text for c in el.findall("category") if c.text],
                        }
                        ns = el.findtext("episode-num[@system='xmltv_ns']")
                        m = re.match(r"\s*(\d+)?\s*\.\s*(\d+)", ns or "")
                        if m and m.group(2):
                            p.update(
                                type="episode",
                                show=p["title"],
                                title=el.findtext("sub-title") or p["title"],
                                season=int(m.group(1) or 0) + 1,
                                episode=int(m.group(2)) + 1,
                            )
                        if el.find("previously-shown") is not None:
                            p["previously_shown"] = True
                        icon = el.find("icon")
                        if icon is not None and (icon.get("src") or "").startswith("http"):
                            p["thumb"] = icon.get("src")
                        found[ch].append({k: v for k, v in p.items() if v not in (None, [])})
                except ValueError:
                    pass
            el.clear()
        elif el.tag == "channel":
            el.clear()
    return found


def epgshare01_guides(missing_channels, cache_dir, files, max_age_hours=12):
    """Fill EPG for channels missing from provider XMLTV using cached epgshare01 feeds."""
    if not missing_channels or not files:
        return {}
    os.makedirs(cache_dir, exist_ok=True)
    max_age = float(max_age_hours) * 3600

    # Candidate normalized lookup keys per channel key
    cand_keys = {}
    for ch in missing_channels:
        keys = []
        n = normalize_channel_name(ch["name"])
        if n:
            keys.append(n)
        epg_id = (ch.get("epg_id") or "").strip()
        if epg_id:
            base_id = re.sub(r"\.[A-Za-z0-9]+$", "", epg_id)
            nb = normalize_channel_name(base_id)
            if nb and nb not in keys:
                keys.append(nb)
        if keys:
            cand_keys[ch["key"]] = keys

    result = {}
    remaining = set(cand_keys.keys())

    for fname in files:
        if not remaining:
            break
        local_gz = os.path.join(cache_dir, fname)
        if not os.path.exists(local_gz) or os.path.getmtime(local_gz) < time.time() - max_age:
            try:
                LOG.info("downloading epgshare01 guide %s ...", fname)
                req = urllib.request.Request(EPGSHARE01_BASE + fname, headers={"User-Agent": "rex-iptv-smarters/1.0"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = r.read()
                tmp = local_gz + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, local_gz)
            except Exception as e:
                LOG.warning("epgshare01 download failed for %s: %s", fname, e)
                if not os.path.exists(local_gz):
                    continue
        try:
            with open(local_gz, "rb") as f:
                raw = gzip.decompress(f.read())
        except Exception as e:
            LOG.warning("epgshare01 read failed for %s: %s", fname, e)
            continue

        # Index <channel> elements by normalized display-name and ID stem
        by_norm = {}
        for _, el in ET.iterparse(io.BytesIO(raw)):
            if el.tag == "channel":
                cid = el.get("id")
                if cid:
                    for dn in el.findall("display-name"):
                        k = normalize_channel_name(dn.text or "")
                        if k and k not in by_norm:
                            by_norm[k] = cid
                    stem = re.sub(r"\.[A-Za-z0-9]+$", "", cid)
                    ks = normalize_channel_name(stem)
                    if ks and ks not in by_norm:
                        by_norm[ks] = cid
                el.clear()
            elif el.tag == "programme":
                el.clear()

        matched_cids = {}
        for ch_key in list(remaining):
            for k in cand_keys[ch_key]:
                if k in by_norm:
                    matched_cids[ch_key] = by_norm[k]
                    break
        if not matched_cids:
            continue

        parsed = parse_xmltv_bytes(raw, set(matched_cids.values()))
        for ch_key, cid in matched_cids.items():
            progs = parsed.get(cid)
            if progs:
                result[ch_key] = progs
                remaining.discard(ch_key)

    return result


def decode_b64(val):
    if not val:
        return ""
    try:
        return base64.b64decode(val).decode("utf-8", "replace").strip()
    except Exception:
        return str(val).strip()


def xmltv_time_to_iso(xmltv):
    t = datetime.strptime(xmltv[:14], "%Y%m%d%H%M%S")
    zone = xmltv[14:].strip() or "+0000"
    return t.strftime("%Y-%m-%dT%H:%M:%S") + zone[:3] + ":" + zone[3:5]


def clean_name(name):
    name = (name or "").strip()
    if name.startswith("#EXTINF:"):
        name = name.rsplit(",", 1)[-1].strip()
    return re.sub(r"\s+", " ", name) or "Channel"


def normalize_channel_name(name):
    """Strip region prefixes, feed tags, and punctuation for iptv-org logo matching."""
    s = clean_name(name)
    # Strip common provider prefixes: "US ", "USA: ", "CA : ", "UK: ", etc.
    s = re.sub(r"^(?:USA|US|CA|CAN|UK|AU|FR|DE|IT|ES|PT|BR|MX|AR|CO|IN|PH|VN|GR|LATINO|24/7)\s*[:|-]?\s+", "", s, flags=re.I)
    # Strip trailing parentheticals like (East), (West), (A), (D), (S), (SP), (HD)
    s = re.sub(r"\s*\([^)]*\)", "", s)
    # Strip quality/feed suffixes
    s = re.sub(r"\b(?:FHD|UHD|HD|SD|4K|HEVC|H265|VIP|EAST|WEST|BACKUP|ALT)\b", "", s, flags=re.I)
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def load_iptv_org_logos(cache_dir):
    """Download & cache iptv-org channel->logo map once a day. Returns {normalized_name: logo_url}."""
    os.makedirs(cache_dir, exist_ok=True)
    index_path = os.path.join(cache_dir, "iptv_org_index.json")
    if os.path.exists(index_path) and os.path.getmtime(index_path) > time.time() - 86400:
        try:
            with open(index_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    try:
        LOG.info("downloading iptv-org logo index...")
        channels = http_get_json(f"{IPTV_ORG_API}/channels.json", "rex-iptv-smarters/1.0", timeout=45)
        logos = http_get_json(f"{IPTV_ORG_API}/logos.json", "rex-iptv-smarters/1.0", timeout=45)
        logo_by_id = {}
        for entry in logos:
            cid = entry.get("channel")
            url = entry.get("url") or ""
            if not cid or not url.startswith("https://") or url.lower().endswith(".svg"):
                continue
            if entry.get("feed") is None and cid not in logo_by_id:
                logo_by_id[cid] = url
        for entry in logos:
            cid = entry.get("channel")
            url = entry.get("url") or ""
            if cid and cid not in logo_by_id and url.startswith("https://") and not url.lower().endswith(".svg"):
                logo_by_id[cid] = url

        # Prefer US/CA/GB channels when names collide
        pref_countries = {"US": 0, "CA": 1, "GB": 2}
        best = {}
        for ch in channels:
            cid = ch.get("id")
            url = logo_by_id.get(cid)
            if not url:
                continue
            prio = pref_countries.get(ch.get("country"), 5)
            names = [ch.get("name") or ""] + list(ch.get("alt_names") or [])
            for nm in names:
                key = normalize_channel_name(nm)
                if not key:
                    continue
                if key not in best or prio < best[key][0]:
                    best[key] = (prio, url)
        index = {k: v[1] for k, v in best.items()}
        tmp = index_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(index, f)
        os.replace(tmp, index_path)
        LOG.info("cached %d iptv-org channel logos", len(index))
        return index
    except Exception as e:
        LOG.warning("could not load iptv-org logos: %s", e)
        return {}


def placeholder_guide(title, is_event=False):
    """Build 6-hour placeholder Live TV guide blocks from 3h ago to 48h ahead."""
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # Align to 6-hour boundary <= now - 3h
    start = now - timedelta(hours=3)
    start = start.replace(hour=(start.hour // 6) * 6)
    end_limit = now + timedelta(hours=48)
    progs = []
    while start < end_limit:
        stop = start + timedelta(hours=6)
        p = {
            "start": start.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "end": stop.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "title": title,
        }
        if is_event:
            p["categories"] = ["Sports"]
        progs.append(p)
        start = stop
    return progs


def now_and_next(programmes):
    """Return (current_title, summary_text) from a channel's EPG list."""
    if not programmes:
        return None, None
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    ordered = sorted(programmes, key=lambda p: p.get("start", ""))
    current = None
    upcoming = None
    for p in ordered:
        start, end = p.get("start", ""), p.get("end", "")
        if start <= now_iso < end:
            current = p
        elif start > now_iso and upcoming is None:
            upcoming = p
    lines = []
    if current:
        line = f"Now: {current['title']}"
        if current.get("summary"):
            line += f" — {current['summary']}"
        lines.append(line)
    if upcoming:
        lines.append(f"Next: {upcoming['title']}")
    return (current["title"] if current else None), ("\n".join(lines) if lines else None)


class Addon:
    def __init__(self, cfg, limit=None):
        self.cfg = cfg
        self.limit = limit
        self.client = XtreamClient(cfg["server_url"], cfg["username"], cfg["password"], cfg["user_agent"])
        self.state_path = cfg["state_file"]
        self.state = self._load_state()
        self.state_lock = threading.Lock()
        self.streams = {}  # key -> upstream m3u8 URL
        self.channels_meta = {}  # key -> channel dict (for on-play refresh)
        self.last_refresh = {}  # key -> epoch timestamp (cooldown)
        self.guide_path = os.path.join(os.path.dirname(os.path.abspath(self.state_path)), "guides.json")
        self.guide_cache = self._load_guides()  # key -> list of programmes (never blanked on transient EPG drops)
        self.thumb_urls = {}  # key -> list of candidate upstream logo URLs
        self.thumb_names = {}  # key -> display channel name (for text fallback poster)
        self.thumb_lock = threading.Lock()
        self.iptv_org = {}
        self.active_playlists = {}  # key -> (resolved_lb_url, timestamp)
        self.playlist_403_until = {}  # key -> epoch timestamp to back off after 403
        self.ts_fail_until = {}  # key -> epoch timestamp for fast fail backoff
        self.seg_map = OrderedDict()  # seg_id -> upstream_seg_url (bounded LRU)
        self.proxy_lock = threading.Lock()
        self.ts_relays = {}  # key -> {"proc": Popen, "dir": path, "last_access": float, "lock": Lock}
        self.ts_root = os.path.join(tempfile.gettempdir(), "rex-smarters-hls")
        os.makedirs(self.ts_root, exist_ok=True)
        threading.Thread(target=self._reap_idle_relays, daemon=True).start()
        self.thumb_dir = os.path.join(os.path.dirname(os.path.abspath(self.state_path)), "thumbs")
        if self.cfg.get("cache_thumbs", True):
            os.makedirs(self.thumb_dir, exist_ok=True)
        self.force = os.environ.get("REX_FORCE") == "1"

    def _load_state(self):
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                data.setdefault("numbers", {})
                data.setdefault("probes", {})
                return data
            except Exception as e:
                LOG.warning("could not read state file %s: %s", self.state_path, e)
        return {"numbers": {}, "probes": {}}

    def _save_state(self):
        tmp = self.state_path + ".tmp"
        with self.state_lock:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    def _load_guides(self):
        if os.path.exists(self.guide_path):
            try:
                with open(self.guide_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception as e:
                LOG.debug("could not read guide cache %s: %s", self.guide_path, e)
        return {}

    def _save_guides(self):
        tmp = self.guide_path + ".tmp"
        with self.state_lock:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.guide_cache, f)
        os.replace(tmp, self.guide_path)

    @staticmethod
    def _prune_progs(progs):
        if not progs:
            return []
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        kept = []
        for p in progs:
            end = p.get("end", "")
            if end:
                try:
                    dt = datetime.fromisoformat(end)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00") > cutoff:
                        kept.append(p)
                except ValueError:
                    pass
        return kept

    def number_for(self, key):
        with self.state_lock:
            if key not in self.state["numbers"]:
                taken = set(self.state["numbers"].values())
                n = int(self.cfg["first_channel_number"])
                while str(n) in taken:
                    n += 1
                self.state["numbers"][key] = str(n)
            return self.state["numbers"][key]

    def _check_m3u8_http(self, url, timeout=4):
        req = urllib.request.Request(url, headers={"User-Agent": self.cfg["user_agent"]})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            head = r.read(256).decode("utf-8", "replace")
        if "#EXTM3U" not in head:
            raise ValueError("empty or non-HLS playlist")

    def probe(self, stream_id, url):
        mode = (self.cfg.get("probe_mode") or "skip").lower()
        if mode == "skip":
            return SYNTHETIC_HLS_INFO

        cache_key = str(stream_id)
        max_age = float(self.cfg["probe_hours"]) * 3600
        dead_age = float(self.cfg.get("dead_probe_hours", 24)) * 3600
        with self.state_lock:
            old = self.state["probes"].get(cache_key)
        if old:
            if old.get("dead"):
                if old.get("at", 0) > time.time() - dead_age:
                    raise ValueError("cached dead stream")
            elif old.get("at", 0) > time.time() - max_age:
                if old.get("real") and old.get("info"):
                    return old["info"]
                return SYNTHETIC_HLS_INFO if mode == "http" else old["info"]

        try:
            # Fast HTTP pre-check avoids hanging ffprobe on offline streams
            self._check_m3u8_http(url, timeout=4)
            if mode == "http":
                with self.state_lock:
                    self.state["probes"][cache_key] = {"at": time.time(), "info": SYNTHETIC_HLS_INFO}
                return SYNTHETIC_HLS_INFO

            cmd = [
                self.cfg["ffprobe"],
                "-v", "error",
                "-rw_timeout", "5000000",
                "-probesize", "512000",
                "-analyzeduration", "1000000",
                "-print_format", "json",
                "-show_format",
                "-show_streams",
                url,
            ]
            out = subprocess.run(cmd, capture_output=True, timeout=20)
            info = json.loads(out.stdout or b"{}")
            fmt_name = info.get("format", {}).get("format_name")
            if fmt_name != "hls" or not info.get("streams"):
                err = out.stderr.decode("utf-8", "replace").strip()[-200:]
                raise ValueError(f"not a live HLS stream ({err or fmt_name})")
            # Ensure live channels have no duration so rex treats them as live broadcasts
            if "format" in info and "duration" in info["format"]:
                info["format"].pop("duration", None)
            with self.state_lock:
                self.state["probes"][cache_key] = {"at": time.time(), "info": info}
            return info
        except Exception:
            with self.state_lock:
                self.state["probes"][cache_key] = {"at": time.time(), "dead": True}
            raise

    def fetch_selected_channels(self):
        cats = self.client.live_categories()
        cat_by_id = {str(c["category_id"]): clean_name(c["category_name"]) for c in cats}
        wanted = [str(x).strip().lower() for x in (self.cfg.get("categories") or []) if str(x).strip()]

        if wanted:
            selected_ids = {
                str(c["category_id"])
                for c in cats
                if str(c["category_id"]).lower() in wanted or clean_name(c["category_name"]).lower() in wanted
            }
            if not selected_ids:
                raise RuntimeError(f"No categories matched {self.cfg['categories']}. Run with --list-categories.")
            if len(selected_ids) <= 3:
                raw_streams = []
                for cid in selected_ids:
                    raw_streams.extend(self.client.live_streams(category_id=cid))
            else:
                LOG.info("fetching stream catalog (1 request) and filtering to %d categories...", len(selected_ids))
                raw_streams = [
                    s for s in self.client.live_streams()
                    if str(s.get("category_id") or "") in selected_ids
                ]
        else:
            raw_streams = self.client.live_streams()

        event_wanted = {str(x).strip().lower() for x in (self.cfg.get("event_categories") or []) if str(x).strip()}
        channels = []
        seen = set()
        for s in raw_streams:
            sid = s.get("stream_id")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            cid = str(s.get("category_id") or "")
            cat_name = cat_by_id.get(cid, "")
            is_event = cid.lower() in event_wanted or cat_name.lower() in event_wanted
            channels.append({
                "key": f"smarters-{sid}",
                "stream_id": sid,
                "name": clean_name(s.get("name")),
                "logo": (s.get("stream_icon") or "").strip(),
                "epg_id": (s.get("epg_channel_id") or "").strip(),
                "category_id": cid,
                "category": cat_name,
                "is_event": is_event,
                "url": self.client.stream_url(sid),
            })
        if self.limit and self.limit > 0:
            channels = channels[:self.limit]
        return channels

    def rex_request(self, method, path, body):
        url = self.cfg["rex_url"] + path
        req = urllib.request.Request(
            url,
            json.dumps(body).encode("utf-8"),
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"rex answered {e.code}: {msg}") from None

    def build_item(self, ch, media_info, progs):
        key = ch["key"]
        directory = self.cfg["directory"].strip("/")
        title_includes_now = bool(self.cfg.get("title_includes_now", False))
        cur_title, summary = now_and_next(progs)
        lib_title = f"{ch['name']} — {cur_title}" if (title_includes_now and cur_title) else ch["name"]
        display = {"title": lib_title}
        if summary:
            display["summary"] = summary
        if self.cfg.get("cache_thumbs", True):
            candidates = []
            if ch["logo"].startswith(("http://", "https://")) and not ch["logo"].lower().endswith(".svg"):
                candidates.append(ch["logo"])
            if self.iptv_org:
                norm = normalize_channel_name(ch["name"])
                fallback = self.iptv_org.get(norm)
                if fallback and fallback not in candidates:
                    candidates.append(fallback)
            # For dynamic event channels, include title hash in art key so renamed events get fresh posters
            art_key = key
            if ch.get("is_event"):
                th = hashlib.sha1(ch["name"].encode("utf-8")).hexdigest()[:8]
                art_key = f"{key}-{th}"
            self.thumb_urls[art_key] = candidates
            self.thumb_names[art_key] = ch["name"]
            display["thumb"] = f"{self.cfg['relay_url']}/{directory}/art/{art_key}.png"
        elif ch["logo"].startswith(("http://", "https://")):
            display["thumb"] = ch["logo"]

        guide = progs
        if not guide and self.cfg.get("placeholder_guide", True):
            guide = placeholder_guide(ch["name"], is_event=ch.get("is_event", False))

        item = {
            "id": key,
            "path": f"{directory}/{key}.m3u8",
            "media_info": media_info,
            "display": display,
            "channel": {
                "number": self.number_for(key),
                "title": ch["name"],
                "guide": guide,
            },
        }
        if ch["category"]:
            item["collections"] = [ch["category"]]
        return item

    def _pick_background(self, raw_path):
        """Inspect average brightness of opaque pixels; dark logos get a light card, light logos get dark."""
        try:
            cmd = [
                self.cfg["ffmpeg"], "-v", "error", "-i", raw_path,
                "-vf", "scale=64:64:force_original_aspect_ratio=decrease,format=rgba",
                "-f", "rawvideo", "-",
            ]
            out = subprocess.run(cmd, capture_output=True, timeout=15)
            buf = out.stdout
            if out.returncode == 0 and len(buf) >= 4:
                total_luma, count = 0.0, 0
                for i in range(0, len(buf) - 3, 4):
                    a = buf[i + 3]
                    if a >= 32:
                        r, g, b = buf[i], buf[i + 1], buf[i + 2]
                        total_luma += 0.299 * r + 0.587 * g + 0.114 * b
                        count += 1
                if count > 0 and (total_luma / count) < 85:
                    return POSTER_LIGHT
        except Exception:
            pass
        return POSTER_DARK

    def _render_logo_poster(self, raw_path, out_path):
        bg = self._pick_background(raw_path)
        filt = (
            f"color={bg}:s={POSTER_W}x{POSTER_H}[bg];"
            f"[0]scale={POSTER_BOX}:{POSTER_BOX}:force_original_aspect_ratio=decrease,format=rgba[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=rgb24"
        )
        tmp = out_path + ".tmp.png"
        out = subprocess.run(
            [self.cfg["ffmpeg"], "-v", "error", "-y", "-i", raw_path, "-filter_complex", filt, "-frames:v", "1", tmp],
            capture_output=True,
            timeout=25,
        )
        if out.returncode != 0 or not os.path.exists(tmp):
            if os.path.exists(tmp):
                os.remove(tmp)
            raise RuntimeError(out.stderr.decode("utf-8", "replace").strip()[-200:] or "ffmpeg logo render failed")
        os.replace(tmp, out_path)

    def _render_text_poster(self, title, out_path):
        lines = textwrap.wrap(title, 15, break_long_words=True)[:4] or [title]
        size = max(24, min(68, int(POSTER_W * 0.78 / max(len(l) for l in lines) * 1.65)))
        font = "fontfile='C\\:/Windows/Fonts/arialbd.ttf'" if os.name == "nt" else "font=Sans"
        step = int(size * 1.3)
        start_y = int((POSTER_H - step * len(lines)) / 2)
        tmp_dir = tempfile.mkdtemp(prefix="rex_txt_")
        try:
            draws = []
            for idx, line in enumerate(lines):
                tf = os.path.join(tmp_dir, f"{idx}.txt")
                with open(tf, "w", encoding="utf-8") as f:
                    f.write(line)
                tf_esc = tf.replace("\\", "/").replace(":", "\\:")
                y = start_y + idx * step
                draws.append(f"drawtext={font}:textfile='{tf_esc}':fontcolor=white:fontsize={size}:x=(w-text_w)/2:y={y}")
            vf = ",".join(draws)
            tmp = out_path + ".tmp.png"
            out = subprocess.run(
                [
                    self.cfg["ffmpeg"], "-v", "error", "-y",
                    "-f", "lavfi", "-i", f"color={POSTER_DARK}:s={POSTER_W}x{POSTER_H}:d=1",
                    "-vf", vf, "-frames:v", "1", tmp,
                ],
                capture_output=True,
                timeout=25,
            )
            if out.returncode != 0 or not os.path.exists(tmp):
                raise RuntimeError(out.stderr.decode("utf-8", "replace").strip()[-200:] or "ffmpeg text render failed")
            os.replace(tmp, out_path)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def get_cached_thumb(self, filename):
        """Return (png_bytes, 'image/png') for a 2:3 framed poster, generating & caching on first request."""
        if not filename.endswith(".png"):
            return None, None
        key = filename[:-4]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            return None, None
        out_path = os.path.join(self.thumb_dir, f"{key}.png")
        if os.path.exists(out_path):
            try:
                with open(out_path, "rb") as f:
                    return f.read(), "image/png"
            except OSError:
                pass

        with self.thumb_lock:
            if os.path.exists(out_path):
                with open(out_path, "rb") as f:
                    return f.read(), "image/png"
            candidates = list(self.thumb_urls.get(key) or [])
            title = self.thumb_names.get(key)
            if not candidates and not title:
                return None, None

            # Try provider logo first, then iptv-org fallback
            for url in candidates:
                raw_path = out_path + ".raw"
                try:
                    req = urllib.request.Request(
                        url,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                    )
                    with urllib.request.urlopen(req, timeout=10) as r:
                        data = r.read(5 * 1024 * 1024)
                    if not data or data.lstrip()[:4] in (b"<svg", b"<?xm", b"<htm", b"<!DO"):
                        continue
                    with open(raw_path, "wb") as f:
                        f.write(data)
                    self._render_logo_poster(raw_path, out_path)
                    with open(out_path, "rb") as f:
                        return f.read(), "image/png"
                except Exception:
                    continue
                finally:
                    if os.path.exists(raw_path):
                        try:
                            os.remove(raw_path)
                        except OSError:
                            pass

            # Fallback: crisp text poster on dark 2:3 card so no channel is ever blank
            if title:
                try:
                    self._render_text_poster(title, out_path)
                    with open(out_path, "rb") as f:
                        return f.read(), "image/png"
                except Exception as e:
                    LOG.debug("text poster failed for %s: %s", key, e)
            return None, None

    def _reap_idle_relays(self):
        """Stop idle ffmpeg .ts->HLS remuxers after 35s of inactivity to free Xtream connections."""
        while True:
            time.sleep(10)
            now = time.time()
            stale = []
            with self.proxy_lock:
                for key, rel in list(self.ts_relays.items()):
                    if now - rel["last_access"] > 35 or (rel["proc"] and rel["proc"].poll() is not None):
                        stale.append((key, self.ts_relays.pop(key)))
            for key, rel in stale:
                self._stop_relay(key, rel)

    def _stop_relay(self, key, rel):
        proc = rel.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        d = rel.get("dir")
        if d and os.path.exists(d):
            shutil.rmtree(d, ignore_errors=True)
        LOG.info("stopped TS relay for %s", key)

    def _mark_dead_on_play(self, key, stream_id):
        """Mark a non-event 24/7 channel dead in state.json after a playback failure so it clears on next sync."""
        ch = self.channels_meta.get(key)
        if ch and ch.get("is_event"):
            return
        with self.state_lock:
            self.state["probes"][str(stream_id)] = {"at": time.time(), "dead": True}
        try:
            self._save_state()
        except Exception:
            pass

    def fetch_ts_hls_playlist(self, key, stream_id):
        """Stream continuous .ts (like APK) through local ffmpeg -c copy into live HLS segments."""
        with self.proxy_lock:
            if time.time() < self.ts_fail_until.get(key, 0):
                return None
            rel = self.ts_relays.get(key)
            if rel is None:
                rel = {"proc": None, "dir": os.path.join(self.ts_root, key), "last_access": time.time(), "lock": threading.Lock()}
                self.ts_relays[key] = rel
            rel["last_access"] = time.time()

        with rel["lock"]:
            rel["last_access"] = time.time()
            work_dir = rel["dir"]
            playlist_path = os.path.join(work_dir, "index.m3u8")
            if rel["proc"] is None or rel["proc"].poll() is not None:
                if os.path.exists(work_dir):
                    shutil.rmtree(work_dir, ignore_errors=True)
                os.makedirs(work_dir, exist_ok=True)
                ts_url = self.client.ts_stream_url(stream_id)
                cmd = [
                    self.cfg["ffmpeg"],
                    "-hide_banner", "-loglevel", "error",
                    "-user_agent", self.cfg["user_agent"],
                    "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2",
                    "-rw_timeout", "8000000",
                    "-i", ts_url,
                    "-map", "0:v:0?", "-map", "0:a:0?",
                    "-c", "copy",
                    "-f", "hls",
                    "-hls_time", "2",
                    "-hls_list_size", "6",
                    "-hls_flags", "delete_segments+omit_endlist",
                    "-hls_segment_filename", os.path.join(work_dir, "seg_%06d.ts"),
                    playlist_path,
                ]
                LOG.info("starting TS->HLS relay for %s (%s)", key, ts_url)
                rel["proc"] = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

            # Wait up to 9s for ffmpeg to produce at least 1 segment in index.m3u8
            deadline = time.time() + 9
            while time.time() < deadline:
                if rel["proc"].poll() is not None:
                    err = ""
                    try:
                        err = rel["proc"].stderr.read().decode("utf-8", "replace").strip()[-300:]
                    except Exception:
                        pass
                    LOG.warning("TS->HLS relay exited early for %s: %s", key, err)
                    with self.proxy_lock:
                        self.ts_fail_until[key] = time.time() + 30
                    self._mark_dead_on_play(key, stream_id)
                    return None
                if os.path.exists(playlist_path):
                    try:
                        with open(playlist_path, "r", encoding="utf-8") as f:
                            text = f.read()
                        if ".ts" in text:
                            directory = self.cfg["directory"].strip("/")
                            lines = []
                            for line in text.splitlines():
                                s = line.strip()
                                if s and not s.startswith("#"):
                                    lines.append(f"/{directory}/live/{key}/{s}")
                                else:
                                    lines.append(line)
                            return ("\n".join(lines) + "\n").encode("utf-8")
                    except OSError:
                        pass
                time.sleep(0.25)
            LOG.warning("timed out waiting for first HLS segment on %s; backing off 30s", key)
            with self.proxy_lock:
                self.ts_fail_until[key] = time.time() + 30
                self.ts_relays.pop(key, None)
            self._stop_relay(key, rel)
            self._mark_dead_on_play(key, stream_id)
            return None

    def get_ts_hls_segment(self, key, seg_name):
        if not re.fullmatch(r"seg_\d+\.ts", seg_name):
            return None
        with self.proxy_lock:
            rel = self.ts_relays.get(key)
            if not rel:
                return None
            rel["last_access"] = time.time()
            seg_path = os.path.join(rel["dir"], seg_name)
        if not os.path.exists(seg_path):
            return None
        try:
            with open(seg_path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def fetch_proxied_playlist(self, key, upstream_url):
        """Fetch HLS playlist with IPTVSmartersPro UA, reuse stable LB token, auto-recover only on error."""
        ua = self.cfg["user_agent"]
        now = time.time()
        with self.proxy_lock:
            if now < self.playlist_403_until.get(key, 0):
                return None
            cached = self.active_playlists.get(key)
        lb_url = cached[0] if (cached and now - cached[1] < 1800) else None

        body = None
        final_url = None
        used_cached = False
        for idx, attempt_url in enumerate([lb_url, upstream_url] if lb_url else [upstream_url]):
            try:
                req = urllib.request.Request(attempt_url, headers={"User-Agent": ua})
                to = 6 if (idx == 0 and lb_url) else 12
                with urllib.request.urlopen(req, timeout=to) as r:
                    data = r.read().decode("utf-8", "replace")
                    if "#EXTM3U" in data:
                        body = data
                        final_url = r.geturl()
                        used_cached = (idx == 0 and lb_url is not None)
                        break
                    else:
                        LOG.warning("non-HLS playlist for %s from %s (len=%d)", key, attempt_url[:60], len(data))
            except urllib.error.HTTPError as e:
                LOG.warning("playlist fetch failed for %s (%s): %s", key, attempt_url[:60], e)
                if e.code == 403 and idx == (1 if lb_url else 0):
                    with self.proxy_lock:
                        self.playlist_403_until[key] = time.time() + 8
                continue
            except Exception as e:
                LOG.warning("playlist fetch failed for %s (%s): %s", key, attempt_url[:60], e)
                continue

        if not body or not final_url:
            with self.proxy_lock:
                self.active_playlists.pop(key, None)
            return None

        with self.proxy_lock:
            self.active_playlists[key] = (final_url, now if not used_cached else cached[1])

        # Rewrite segment/key URLs to local proxy endpoints so rex never sends Lavf UA upstream
        directory = self.cfg["directory"].strip("/")
        out_lines = []
        for line in body.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                # Also rewrite URI="..." inside #EXT-X-KEY if present
                if s.startswith("#EXT-X-KEY") and 'URI="' in s:
                    def _repl_uri(m):
                        abs_u = urllib.parse.urljoin(final_url, m.group(1))
                        sid = self._register_segment(abs_u)
                        return f'URI="/{directory}/seg/{sid}.key"'
                    line = re.sub(r'URI="([^"]+)"', _repl_uri, line)
                out_lines.append(line)
            else:
                abs_seg = urllib.parse.urljoin(final_url, s)
                sid = self._register_segment(abs_seg)
                out_lines.append(f"/{directory}/seg/{sid}.ts")
        return ("\n".join(out_lines) + "\n").encode("utf-8")

    def _register_segment(self, url):
        sid = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
        with self.proxy_lock:
            self.seg_map[sid] = url
            self.seg_map.move_to_end(sid)
            while len(self.seg_map) > 800:
                self.seg_map.popitem(last=False)
        return sid

    def get_segment_url(self, sid):
        with self.proxy_lock:
            return self.seg_map.get(sid)

    def refresh_channel_async(self, key, cooldown=900):
        """Refresh a single channel's EPG & Now/Next metadata in rex when played."""
        ch = self.channels_meta.get(key)
        if not ch or (self.cfg.get("epg_mode") or "api").lower() == "none":
            return
        now = time.time()
        with self.state_lock:
            if now - self.last_refresh.get(key, 0) < cooldown:
                return
            self.last_refresh[key] = now

        def _run():
            try:
                progs = self.client.channel_epg_api(ch["stream_id"]) if (self.cfg.get("epg_mode") or "xmltv").lower() != "none" else []
                with self.state_lock:
                    cached = self.state["probes"].get(str(ch["stream_id"]))
                upgraded = False
                # If this channel only has synthetic media_info, upgrade it with a real ffprobe once
                if cached and cached.get("real") and cached.get("info"):
                    media_info = cached["info"]
                else:
                    try:
                        cmd = [
                            self.cfg["ffprobe"], "-v", "error",
                            "-user_agent", self.cfg["user_agent"],
                            "-rw_timeout", "8000000",
                            "-probesize", "512000", "-analyzeduration", "1500000",
                            "-print_format", "json", "-show_format", "-show_streams",
                            ch["url"],
                        ]
                        out = subprocess.run(cmd, capture_output=True, timeout=20)
                        info = json.loads(out.stdout or b"{}")
                        if info.get("format", {}).get("format_name") == "hls" and info.get("streams"):
                            info["format"].pop("duration", None)
                            media_info = info
                            upgraded = True
                            with self.state_lock:
                                self.state["probes"][str(ch["stream_id"])] = {"at": time.time(), "info": info, "real": True}
                            self._save_state()
                            codecs = [(s.get("codec_type"), s.get("codec_name"), s.get("width"), s.get("height")) for s in info["streams"]]
                            LOG.info("upgraded real ffprobe for %s: %s", ch["name"], codecs)
                        else:
                            media_info = cached["info"] if (cached and cached.get("info")) else SYNTHETIC_HLS_INFO
                    except Exception:
                        media_info = cached["info"] if (cached and cached.get("info")) else SYNTHETIC_HLS_INFO

                if progs:
                    with self.state_lock:
                        self.guide_cache[key] = progs
                else:
                    with self.state_lock:
                        progs = self._prune_progs(self.guide_cache.get(key, []))
                    if not upgraded:
                        LOG.debug("on-play EPG empty for %s; keeping existing guide", ch["name"])
                        return

                item = self.build_item(ch, media_info, progs)
                source = self.cfg["source"]
                self.rex_request("POST", f"/rex/feed/{source}/items", {"items": [item]})
                LOG.info("refreshed on play: %s (%d EPG entries)", ch["name"], len(progs))
            except Exception as e:
                LOG.debug("on-play refresh failed for %s: %s", key, e)

        threading.Thread(target=_run, daemon=True).start()

    def _get_plex_token(self):
        if self.cfg.get("plex_token"):
            return self.cfg["plex_token"]
        claim_file = self.cfg.get("rex_claim_file")
        if claim_file and os.path.exists(claim_file):
            try:
                with open(claim_file, "r", encoding="utf-8") as f:
                    claim = json.load(f)
                for k, v in claim.items():
                    if "token" in k.lower() and isinstance(v, str) and v:
                        return v
            except Exception as e:
                LOG.debug("could not read claim file %s: %s", claim_file, e)
        return None

    def cleanup_empty_collections(self):
        """Delete 0-item collections left behind in rex's library after categories are removed."""
        token = self._get_plex_token()
        if not token:
            return
        hdr = {"X-Plex-Token": token}

        def _get_xml(path):
            req = urllib.request.Request(self.cfg["rex_url"] + path, headers=hdr)
            with urllib.request.urlopen(req, timeout=30) as r:
                return ET.fromstring(r.read())

        try:
            sections = _get_xml("/library/sections")
            for sec in sections.findall("Directory"):
                if sec.get("title") != self.cfg["library"]:
                    continue
                cols = _get_xml(f"/library/sections/{sec.get('key')}/collections")
                removed = []
                for col in cols.findall("Directory"):
                    if int(col.get("childCount") or 0) == 0:
                        rk = col.get("ratingKey")
                        req = urllib.request.Request(
                            f"{self.cfg['rex_url']}/library/collections/{rk}",
                            headers=hdr,
                            method="DELETE",
                        )
                        urllib.request.urlopen(req, timeout=30).read()
                        removed.append(col.get("title") or rk)
                if removed:
                    LOG.info("removed %d empty collections: %s", len(removed), ", ".join(removed))
        except Exception as e:
            LOG.warning("empty collection cleanup failed: %s", e)

    def sync(self, dry_run=False):
        auth = self.client.auth_info()
        user_info = auth.get("user_info") or {}
        if str(user_info.get("auth")) != "1":
            raise RuntimeError(f"IPTV Smarters login failed: {user_info}")
        LOG.info(
            "authenticated as %s (status=%s, max_connections=%s)",
            user_info.get("username"),
            user_info.get("status"),
            user_info.get("max_connections"),
        )

        if self.cfg.get("cache_thumbs", True) and self.cfg.get("iptv_org_logos", True):
            self.iptv_org = load_iptv_org_logos(self.thumb_dir)

        listed = self.fetch_selected_channels()
        LOG.info("fetched %d channels across selected categories", len(listed))
        if not listed:
            LOG.warning("no channels returned; skipping sync")
            return

        # 1. Probe streams (event categories and "skip" mode bypass probing; 24/7 categories use cache)
        probe_mode = (self.cfg.get("probe_mode") or "http").lower()
        probed = {}
        skipped = 0
        to_probe = []
        event_kept = 0
        for ch in listed:
            if probe_mode == "skip" or ch.get("is_event"):
                cached = self.state["probes"].get(str(ch["stream_id"]))
                probed[ch["key"]] = cached["info"] if (cached and cached.get("real") and cached.get("info")) else SYNTHETIC_HLS_INFO
                if ch.get("is_event"):
                    event_kept += 1
            else:
                to_probe.append(ch)

        if event_kept:
            LOG.info("kept %d event-category channels without probing", event_kept)
        if not to_probe:
            LOG.info("prepared %d HLS channels without probing", len(probed))
        else:
            done = 0
            total = len(to_probe)

            def _probe_one(ch):
                return ch, self.probe(ch["stream_id"], ch["url"])

            workers = max(1, int(self.cfg.get("probe_workers", 5)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(_probe_one, ch) for ch in to_probe]
                for fut in concurrent.futures.as_completed(futures):
                    done += 1
                    try:
                        ch, info = fut.result()
                        probed[ch["key"]] = info
                    except Exception as e:
                        skipped += 1
                        LOG.debug("probe skipped: %s", e)
                    if done % 100 == 0 or done == total:
                        LOG.info("probe progress: %d/%d (%d playable, %d skipped)", done, total, len(probed) - event_kept, skipped)
                        self._save_state()

            self._save_state()
            LOG.info("probed %d playable 24/7 channels (%d skipped) + %d event channels", len(probed) - event_kept, skipped, event_kept)
            if not probed:
                LOG.warning("no channel could be probed: not sending a snapshot")
                return

        playable = [ch for ch in listed if ch["key"] in probed]

        # 2. Fetch EPG guide
        epg_mode = (self.cfg.get("epg_mode") or "api").lower()
        guide_by_key = {}
        if epg_mode == "api":
            epg_workers = max(1, int(self.cfg.get("epg_workers", 8)))

            def _epg_one(ch):
                try:
                    return ch["key"], self.client.channel_epg_api(ch["stream_id"])
                except Exception as e:
                    LOG.debug("epg skipped for %s: %s", ch["name"], e)
                    return ch["key"], []

            with concurrent.futures.ThreadPoolExecutor(max_workers=epg_workers) as pool:
                for key, progs in pool.map(_epg_one, playable):
                    if progs:
                        guide_by_key[key] = progs
            LOG.info("fetched API EPG for %d of %d channels", len(guide_by_key), len(playable))
        elif epg_mode == "xmltv":
            wanted_ids = {ch["epg_id"] for ch in playable if ch["epg_id"]}
            xmltv_map = self.client.xmltv_guides(wanted_ids)
            for ch in playable:
                if ch["epg_id"] and xmltv_map.get(ch["epg_id"]):
                    guide_by_key[ch["key"]] = xmltv_map[ch["epg_id"]]
            LOG.info("matched XMLTV EPG for %d of %d channels", len(guide_by_key), len(playable))

        # Fallback to free epgshare01 feeds for any non-event channel missing from provider EPG
        if epg_mode != "none" and self.cfg.get("epgshare_fallback", True):
            missing = [ch for ch in playable if not guide_by_key.get(ch["key"]) and not ch.get("is_event")]
            if missing:
                epg_cache_dir = os.path.join(os.path.dirname(os.path.abspath(self.state_path)), "epg_cache")
                fb = epgshare01_guides(
                    missing,
                    epg_cache_dir,
                    self.cfg.get("epgshare_files") or [],
                    self.cfg.get("epgshare_hours", 12),
                )
                guide_by_key.update(fb)
                if fb:
                    LOG.info("filled %d missing channels from epgshare01", len(fb))

        # Preserve previously cached guide programmes when a channel temporarily drops from EPG
        if epg_mode != "none":
            preserved = 0
            with self.state_lock:
                for ch in playable:
                    key = ch["key"]
                    if guide_by_key.get(key):
                        self.guide_cache[key] = guide_by_key[key]
                    else:
                        prev = self._prune_progs(self.guide_cache.get(key, []))
                        if prev:
                            self.guide_cache[key] = prev
                            guide_by_key[key] = prev
                            preserved += 1
                        else:
                            self.guide_cache.pop(key, None)
            self._save_guides()
            if preserved:
                LOG.info("preserved cached EPG for %d channels missing from current feed", preserved)

        # 3. Build Rex snapshot items & update live redirect table
        directory = self.cfg["directory"].strip("/")
        items = []
        new_streams = {}
        new_meta = {}
        for ch in playable:
            key = ch["key"]
            new_streams[key] = ch["url"]
            new_meta[key] = ch
            progs = guide_by_key.get(key, [])
            items.append(self.build_item(ch, probed[key], progs))

        self.streams = new_streams
        self.channels_meta = new_meta
        self._save_state()

        if dry_run:
            LOG.info("dry-run complete: %d items ready (first item: %s)", len(items), items[0]["display"]["title"])
            return

        # 4. Register source & push snapshot to Rex
        source = self.cfg["source"]
        self.rex_request(
            "PUT",
            f"/rex/sources/{source}",
            {
                "url": self.cfg["relay_url"],
                "trash": False,
                "directories": [{"name": directory, "movies": self.cfg["library"]}],
            },
        )
        session = str(time.time())
        last_answer = {}
        for n in range(0, len(items), 100):
            part = n // 100
            complete = n + 100 >= len(items)
            payload = {
                "session": session,
                "part": part,
                "complete": complete,
                "items": items[n : n + 100],
            }
            if complete and self.force:
                payload["force"] = True
            last_answer = self.rex_request("PUT", f"/rex/feed/{source}/snapshot", payload)
            for bad in last_answer.get("rejected") or []:
                LOG.warning("rex rejected %s: %s", bad.get("id"), bad.get("reason"))

        LOG.info(
            "sent %d channels to rex: created=%s updated=%s unchanged=%s removed=%s",
            len(items),
            last_answer.get("created", 0),
            last_answer.get("updated", 0),
            last_answer.get("unchanged", 0),
            last_answer.get("removed", 0),
        )
        self.cleanup_empty_collections()


def make_handler(addon):
    prefix = "/" + addon.cfg["directory"].strip("/") + "/"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
            if path == "/health":
                body = json.dumps({"ok": True, "channels": len(addon.streams)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                return

            art_prefix = prefix + "art/"
            if path.startswith(art_prefix):
                art_id = path[len(art_prefix):]
                data, ct = addon.get_cached_thumb(art_id)
                if not data:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
                return

            live_prefix = prefix + "live/"
            if path.startswith(live_prefix):
                parts = path[len(live_prefix):].split("/", 1)
                if len(parts) != 2:
                    self.send_error(404)
                    return
                data = addon.get_ts_hls_segment(parts[0], parts[1])
                if not data:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return

            seg_prefix = prefix + "seg/"
            if path.startswith(seg_prefix):
                seg_name = path[len(seg_prefix):]
                sid = seg_name.rsplit(".", 1)[0]
                seg_url = addon.get_segment_url(sid)
                if not seg_url:
                    self.send_error(404)
                    return
                last_err = None
                for _ in range(2):
                    try:
                        req = urllib.request.Request(seg_url, headers={"User-Agent": addon.cfg["user_agent"]})
                        with urllib.request.urlopen(req, timeout=8) as r:
                            ct = r.headers.get("Content-Type") or "video/mp2t"
                            cl = r.headers.get("Content-Length")
                            self.send_response(200)
                            self.send_header("Content-Type", ct)
                            if cl:
                                self.send_header("Content-Length", cl)
                            else:
                                self.send_header("Connection", "close")
                            self.end_headers()
                            if self.command != "HEAD":
                                while True:
                                    chunk = r.read(65536)
                                    if not chunk:
                                        break
                                    self.wfile.write(chunk)
                        return
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    except Exception as e:
                        last_err = e
                LOG.debug("segment proxy error for %s: %s", sid, last_err)
                try:
                    self.send_error(502)
                except Exception:
                    pass
                return

            if not path.startswith(prefix) or not path.endswith(".m3u8"):
                self.send_error(404)
                return
            key = path[len(prefix) : -len(".m3u8")]
            target = addon.streams.get(key)
            if not target:
                m = re.fullmatch(r"smarters-(\d+)", key)
                if m:
                    target = addon.client.stream_url(m.group(1))
            if not target:
                self.send_error(404)
                return
            # Trigger background EPG + Now/Next refresh on actual playback (GET)
            if self.command == "GET":
                addon.refresh_channel_async(key)
            stream_mode = (addon.cfg.get("stream_mode") or "ts").lower()
            m_sid = re.fullmatch(r"smarters-(\d+)", key)
            if stream_mode == "ts" and m_sid:
                playlist = addon.fetch_ts_hls_playlist(key, m_sid.group(1))
            else:
                playlist = addon.fetch_proxied_playlist(key, target)
            if not playlist:
                self.send_error(502)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(playlist)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(playlist)

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description="Rex addon for IPTV Smarters (Xtream Codes)")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--list-categories", action="store_true", help="List available live categories and exit")
    parser.add_argument("--once", action="store_true", help="Run one sync and exit")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and probe channels without pushing to rex")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of channels (useful for testing)")
    parser.add_argument("--debug", action="store_true", help="Verbose logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    cfg = load_config(args.config)
    if not cfg["server_url"] or not cfg["username"] or not cfg["password"]:
        LOG.error("server_url, username, and password must be set in %s", args.config)
        return 1

    if args.list_categories:
        client = XtreamClient(cfg["server_url"], cfg["username"], cfg["password"], cfg["user_agent"])
        cats = client.live_categories()
        for c in cats:
            print(f"{str(c['category_id']):>4} : {clean_name(c['category_name'])}")
        return 0

    addon = Addon(cfg, limit=args.limit)

    if args.once or args.dry_run:
        addon.sync(dry_run=args.dry_run)
        return 0

    host, port = cfg["listen"].rsplit(":", 1)
    server = ThreadingHTTPServer((host, int(port)), make_handler(addon))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    LOG.info(
        "relay on http://%s/ (announced as %s), rex at %s, server at %s",
        cfg["listen"],
        cfg["relay_url"],
        cfg["rex_url"],
        cfg["server_url"],
    )

    interval = max(1, int(cfg.get("interval_minutes", 30))) * 60
    while True:
        try:
            addon.sync()
            sleep_for = interval
        except Exception as e:
            sleep_for = 60 if not addon.streams else interval
            LOG.error("sync failed, retrying in %d sec: %s", sleep_for, e)
        time.sleep(sleep_for)


if __name__ == "__main__":
    sys.exit(main())
