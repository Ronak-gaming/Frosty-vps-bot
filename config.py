"""Central configuration. Everything can be set via environment or a .env file."""
from __future__ import annotations

import ipaddress
import os
import socket
import urllib.request
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        os.environ[key] = val  # .env is managed by the installer and always wins over stale process env


_load_env_file(BASE_DIR / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    val = _env(name, "1" if default else "0").lower()
    return val in ("1", "true", "yes", "on")


BOT_VERSION = "4.0.0"
BOT_BRAND = _env("BOT_BRAND", "Apex Hosting")

# ── Discord ──────────────────────────────────────────────────────────────
DISCORD_BOT_TOKEN = _env("DISCORD_BOT_TOKEN")
MAIN_ADMIN_ID = _env_int("MAIN_ADMIN_ID", 0)
COMMAND_PREFIX = _env("COMMAND_PREFIX", "!")
# Slash commands need NO privileged intents. Turn this on only if you also want
# "!command" prefix commands AND enabled "Message Content Intent" in the dev portal.
ENABLE_MESSAGE_CONTENT = _env_bool("ENABLE_MESSAGE_CONTENT", False)
SYNC_GUILD_ID = _env_int("SYNC_GUILD_ID", 0)  # optional: instant slash sync in one server

# ── Paths ────────────────────────────────────────────────────────────────
DATA_DIR = Path(_env("DATA_DIR", str(BASE_DIR)))
DB_PATH = DATA_DIR / "frosty.db"
SSH_KEY_PATH = Path(_env("SSH_KEY_PATH", str(DATA_DIR / "frosty_node_key")))
SSH_PUB_KEY_PATH = Path(str(SSH_KEY_PATH) + ".pub")
STATIC_DIR = BASE_DIR / "static"
TEMPLATE_PATH = BASE_DIR / "terminal.html"

# ── Web terminal / pairing API (single HTTP server) ──────────────────────
WEB_BIND = _env("WEB_BIND", "0.0.0.0")
WEB_PORT = _env_int("WEB_PORT", _env_int("PAIR_API_PORT", 8765))
PAIR_API_PORT = WEB_PORT  # backwards compatible name
def normalize_base_url(raw: str) -> str:
    """Accept 'term.example.com', 'https://term.example.com/' etc. Bare domains get https://. Empty stays empty."""
    raw = (raw or "").strip().strip('"').strip("'").rstrip("/")
    if not raw:
        return ""
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    return raw


WEB_BASE_URL = normalize_base_url(_env("WEB_BASE_URL"))  # e.g. https://term.example.com
WEB_TOKEN_TTL = _env_int("WEB_TOKEN_TTL", 600)  # link must be opened within N seconds
WEB_IDLE_TIMEOUT = _env_int("WEB_IDLE_TIMEOUT", 1800)
WEB_MAX_SESSION = _env_int("WEB_MAX_SESSION", 4 * 3600)
PAIR_SECRET = _env("PAIR_SECRET")  # empty -> auto-generated into DATA_DIR/pair_secret

# ── Cluster ──────────────────────────────────────────────────────────────
LOCAL_NODE_NAME = _env("LOCAL_NODE_NAME", "Node-1")
SERVER_PUBLIC_IP = _env("SERVER_PUBLIC_IP")  # empty -> auto-detect (public, else LAN)

# ── Reverse-tunnel workers (nodes behind NAT / on unreachable private networks) ──
TUNNEL_USER = _env("TUNNEL_USER", "frostytunnel")
TUNNEL_HOME = _env("TUNNEL_HOME")  # empty = the real home of TUNNEL_USER (tests may override)
TUNNEL_PORT_RANGE = (_env_int("TUNNEL_PORT_START", 41000), _env_int("TUNNEL_PORT_END", 41999))

# ── Free VPS (ticket -> invites -> vouch -> auto-create) ─────────────────
# Needs in the Discord Developer Portal -> Bot: "Server Members Intent" + "Message Content Intent" ON,
# and the bot needs "Manage Server" (to read invite uses) in your server.
FREE_VPS_ENABLED = _env_bool("FREE_VPS_ENABLED", True)          # false = whole feature + invite tracking off
TICKET_CHANNEL_PREFIX = _env("TICKET_CHANNEL_PREFIX", "ticket-")  # "free vps" only works in channels named like this...
TICKET_CATEGORY_ID = _env_int("TICKET_CATEGORY_ID", 0)          # ...or inside this category (0 = unused)
VOUCH_CHANNEL_ID = _env_int("VOUCH_CHANNEL_ID", 0)              # where users must post their vouch (REQUIRED)
MINIMUM_VOUCH_LENGTH = _env_int("MINIMUM_VOUCH_LENGTH", 10)     # characters, blocks empty / "." vouches
VOUCH_HISTORY_LIMIT = _env_int("VOUCH_HISTORY_LIMIT", 300)      # how many recent vouch-channel messages to scan
FREE_VPS_NODE = _env("FREE_VPS_NODE")                           # node name for free VPS (empty = primary node)
INVITE_MIN_ACCOUNT_AGE_DAYS = _env_int("INVITE_MIN_ACCOUNT_AGE_DAYS", 3)  # invited accounts younger than this don't count (0 = off)

# Where invite counts come from:
#   falcon  = read the answer of the Falcon bot's "-i" command in the ticket (counts OLD invites too). DEFAULT.
#   builtin = this bot's own tracker (only counts joins after it was installed; needs Server Members Intent + Manage Server)
INVITE_SOURCE = _env("INVITE_SOURCE", "falcon").lower()
FALCON_BOT_ID = _env_int("FALCON_BOT_ID", 0)        # Falcon's user ID (right-click Falcon -> Copy User ID). 0 = match a bot named "Falcon"
FALCON_COMMAND = _env("FALCON_COMMAND", "-i")        # what the user types in the ticket
FALCON_INVITE_REGEX = _env("FALCON_INVITE_REGEX")    # optional: regex with ONE capture group = the number, if auto-reading fails
FALCON_WAIT_SECONDS = _env_int("FALCON_WAIT_SECONDS", 180)  # how long the bot waits for the user to run -i
FREE_VPS_ONLY_IF_NO_VPS = _env_bool("FREE_VPS_ONLY_IF_NO_VPS", True)  # users who already own a VPS cannot claim (admins exempt)

# Minimum valid invites -> VPS specs (RAM GB, vCPU, disk GB). EDIT FREELY. Disk of the 2 and 3 invite tiers is a placeholder.
INVITE_TIERS = {
    2: {"ram": 6,  "cpu": 2, "disk": 20},
    3: {"ram": 12, "cpu": 3, "disk": 30},
    4: {"ram": 16, "cpu": 4, "disk": 40},
    6: {"ram": 24, "cpu": 6, "disk": 60},
}


def free_tier_for(invites: int):
    """(min_invites, spec) of the best tier reached, or None."""
    best = None
    for need in sorted(INVITE_TIERS):
        if invites >= need:
            best = need
    return (best, INVITE_TIERS[best]) if best is not None else None


# ── Provisioning ─────────────────────────────────────────────────────────
MAX_VPS_PER_USER = _env_int("MAX_VPS_PER_USER", 3)
PORT_RANGE = (_env_int("PORT_RANGE_START", 20000), _env_int("PORT_RANGE_END", 40000))
AUTO_UPGRADE = _env_bool("AUTO_UPGRADE", True)  # apt upgrade after create
ENABLE_SSHX = _env_bool("ENABLE_SSHX", True)
# Docker inside VPS containers: auto (Sysbox if installed on the node, else privileged) | sysbox | privileged | off
# Set DOCKER_IN_VPS=off to disable.
# "privileged" works everywhere but a privileged container can take over the host: trusted users only!
DOCKER_IN_VPS = _env("DOCKER_IN_VPS", "auto").lower()
SSH_DISPLAY = _env("SSH_DISPLAY", "auto").lower()  # auto | always | never
DEPLOY_TIMEOUT = _env_int("DEPLOY_TIMEOUT", 900)
DAILY_CREDITS = _env_int("DAILY_CREDITS", 25)  # 0 disables /daily

OS_IMAGES = {
    "ubuntu-22.04": {"label": "Ubuntu 22.04 LTS (Jammy)", "image": "ubuntu:22.04"},
    "ubuntu-24.04": {"label": "Ubuntu 24.04 LTS (Noble)", "image": "ubuntu:24.04"},
    "ubuntu-26.04": {"label": "Ubuntu 26.04 LTS (Resolute)", "image": "ubuntu:26.04"},
    "debian-11": {"label": "Debian 11 (Bullseye)", "image": "debian:11"},
    "debian-12": {"label": "Debian 12 (Bookworm)", "image": "debian:12"},
    "debian-13": {"label": "Debian 13 (Trixie)", "image": "debian:13"},
    "kali-rolling": {"label": "Kali Linux (Rolling)", "image": "kalilinux/kali-rolling"},
}

VPS_PLANS = {
    "Starter": {"ram": 2, "cpu": 1, "disk": 15, "price": 100},
    "Basic": {"ram": 4, "cpu": 2, "disk": 30, "price": 200},
    "Pro": {"ram": 8, "cpu": 4, "disk": 60, "price": 400},
    "Ultra": {"ram": 16, "cpu": 6, "disk": 120, "price": 800},
}

def current_plan_price(ram: int, cores: int, disk: int) -> int:
    """Price of the biggest plan that fits inside these resources (0 if smaller than every plan / custom)."""
    best = 0
    for p in VPS_PLANS.values():
        if p["ram"] <= ram and p["cpu"] <= cores and p["disk"] <= disk:
            best = max(best, p["price"])
    return best


def upgrade_options(v: dict) -> dict:
    """Plans a user may upgrade this VPS to (nothing smaller in any dimension), with the price difference."""
    cur = current_plan_price(v["ram_gb"], v["cores"], v["disk_gb"])
    out = {}
    for name, p in VPS_PLANS.items():
        if p["ram"] >= v["ram_gb"] and p["cpu"] >= v["cores"] and p["disk"] >= v["disk_gb"] \
                and (p["ram"], p["cpu"], p["disk"]) != (v["ram_gb"], v["cores"], v["disk_gb"]):
            out[name] = {**p, "cost": max(0, p["price"] - cur)}
    return out


# ── Network helpers ──────────────────────────────────────────────────────
def is_private_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not addr.is_global  # private, loopback, link-local, CGNAT (100.64/10), reserved


def ssh_exposed(ip: str) -> bool:
    """Should raw SSH details (ssh root@ip -p port) be shown / exposed for a VPS on this node IP?
    SSH_DISPLAY=auto (default): only when the node IP is public. always / never override it."""
    if SSH_DISPLAY == "always":
        return True
    if SSH_DISPLAY == "never":
        return False
    return not is_private_ip(ip)


def _lan_ip() -> Optional[str]:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(2)
            s.connect(("10.255.255.255", 1))  # no packet is sent
            return s.getsockname()[0]
    except OSError:
        return None


def _public_ip() -> Optional[str]:
    for url in ("https://api.ipify.org", "https://ipv4.icanhazip.com"):
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                ip = r.read().decode().strip()
                ipaddress.ip_address(ip)
                return ip
        except Exception:
            continue
    return None


_resolved_ip: Optional[str] = None


def resolve_server_ip() -> str:
    """Public IP if we have one, otherwise the LAN/private IPv4. Never returns an empty string."""
    global _resolved_ip
    if _resolved_ip:
        return _resolved_ip
    _resolved_ip = SERVER_PUBLIC_IP or _public_ip() or _lan_ip() or "127.0.0.1"
    return _resolved_ip


def web_base_url_source() -> str:
    """Where the console link base comes from: 'admin' (/admin seturl), 'env' (.env) or 'auto'."""
    try:
        import storage
        if normalize_base_url(storage.get_meta("web_base_url") or ""):
            return "admin"
    except Exception:
        pass
    return "env" if WEB_BASE_URL else "auto"


def web_base_url() -> str:
    """Priority: /admin seturl (database)  >  WEB_BASE_URL in .env  >  http://<server ip>:<port>."""
    try:
        import storage
        override = normalize_base_url(storage.get_meta("web_base_url") or "")
        if override:
            return override
    except Exception:
        pass
    if WEB_BASE_URL:
        return WEB_BASE_URL
    return f"http://{resolve_server_ip()}:{WEB_PORT}"
