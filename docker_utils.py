"""Node + container operations. All commands are argv lists (no shell injection)."""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import shlex
import string
import time
from typing import Any, Dict, List, Optional, Tuple

import storage
from config import (
    AUTO_UPGRADE, DEPLOY_TIMEOUT, DOCKER_IN_VPS, ENABLE_SSHX, OS_IMAGES, PORT_RANGE,
    SSH_KEY_PATH, SSH_PUB_KEY_PATH, ssh_exposed,
)

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_ALPHABET = string.ascii_letters + string.digits
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean_text(text: str) -> str:
    """Strip ANSI codes and backticks so output can never break a Discord code block."""
    return _ANSI.sub("", text or "").replace("`", "'").strip()


def gen_password(n: int = 16) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(n))


# ── ssh key ──────────────────────────────────────────────────────────────
def ensure_ssh_key() -> str:
    SSH_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not SSH_KEY_PATH.exists():
        os.system(f'ssh-keygen -t ed25519 -f {shlex.quote(str(SSH_KEY_PATH))} -N "" -C frosty-bot-node >/dev/null 2>&1')
    try:
        os.chmod(SSH_KEY_PATH, 0o600)
    except OSError:
        pass
    try:
        return SSH_PUB_KEY_PATH.read_text().strip()
    except OSError:
        return ""


# ── command runner ───────────────────────────────────────────────────────
def ssh_base(node: Dict[str, Any], tty: bool = False) -> List[str]:
    args = [
        "ssh", "-i", str(SSH_KEY_PATH), "-p", str(int(node.get("ssh_port", 22))),
        "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={SSH_KEY_PATH.parent / 'known_hosts'}",
        "-o", "IdentitiesOnly=yes", "-o", "LogLevel=ERROR", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12",
        "-o", "ServerAliveInterval=15",
    ]
    if tty:
        args.append("-tt")
    args.append(f"{node.get('user', 'root')}@{node['ip']}")
    return args


def wrap_for_node(node: Dict[str, Any], argv: List[str], tty: bool = False) -> List[str]:
    """argv that runs `argv` on the node (locally, or through ssh)."""
    if node.get("is_local"):
        return argv
    ensure_ssh_key()
    return ssh_base(node, tty=tty) + [shlex.join(argv)]


async def run(node_name: str, argv: List[str], timeout: int = 60, stdin: Optional[str] = None) -> Tuple[int, str, str]:
    node = storage.get_node(node_name) or storage.local_node()
    full = wrap_for_node(node, argv)
    try:
        proc = await asyncio.create_subprocess_exec(
            *full,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as e:
        return 127, "", f"Missing binary on bot host: {e.filename}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin is not None else None), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return 124, "", f"Timed out after {timeout}s"
    return proc.returncode or 0, out.decode(errors="ignore").strip(), err.decode(errors="ignore").strip()


# ── connectivity diagnosis ───────────────────────────────────────────────
OPTIONS_HINT = (
    "How to fix: (1) put the bot host and the worker on the same network/VPN (e.g. install Tailscale on both and use the "
    "100.x address), or (2) set the worker up with the installer's 'Private / NAT worker (reverse tunnel)' option — the worker "
    "dials out to the bot, so no inbound route is needed."
)


async def probe_tcp(ip: str, port: int, timeout: float = 6.0) -> Tuple[bool, str]:
    """Can the BOT HOST open a TCP connection to ip:port? Returns (ok, human explanation)."""
    import errno
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, int(port)), timeout)
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return True, "reachable"
    except ConnectionRefusedError:
        return False, (f"{ip}:{port} refused the connection — the host is reachable, but nothing is listening on that port "
                       f"(wrong SSH port, or sshd is stopped).")
    except asyncio.TimeoutError:
        return False, (f"{ip}:{port} timed out — a firewall/NAT is dropping packets, or {ip} is a private address on a network "
                       f"the bot host is not connected to. {OPTIONS_HINT}")
    except OSError as e:
        if e.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH):
            return False, (f"No route to {ip} — the bot host has no path to that address (different private network, "
                           f"wrong IP, or the host firewall is rejecting it). {OPTIONS_HINT}")
        return False, f"Could not connect to {ip}:{port}: {e.strerror or e}"


# ── node pairing / stats ─────────────────────────────────────────────────
async def pair_remote_node(name: str, ip: str, port: int, secret: str = "") -> Tuple[bool, str]:
    """Install the bot key on a worker. `secret` = root password (needs sshpass on the bot host) or empty if the
    key is already authorised. Only authorized_keys is modified; sshd config is never touched."""
    pub = ensure_ssh_key()
    if not pub:
        return False, "Could not create the bot SSH key (is openssh-client installed?)"
    reachable, why = await probe_tcp(ip, int(port))
    if not reachable:
        return False, why
    secret = (secret or "").strip()
    if secret and secret.upper() != "KEY_ONLY" and not secret.startswith("ssh-"):
        script = (
            "umask 077; mkdir -p ~/.ssh && touch ~/.ssh/authorized_keys && "
            f"(grep -qxF {shlex.quote(pub)} ~/.ssh/authorized_keys || echo {shlex.quote(pub)} >> ~/.ssh/authorized_keys)"
        )
        env = {**os.environ, "SSHPASS": secret}
        try:
            proc = await asyncio.create_subprocess_exec(
                "sshpass", "-e", "ssh", "-p", str(int(port)), "-o", "StrictHostKeyChecking=accept-new",
                "-o", f"UserKnownHostsFile={SSH_KEY_PATH.parent / 'known_hosts'}",
                "-o", "PubkeyAuthentication=no", "-o", "ConnectTimeout=15", "-o", "LogLevel=ERROR",
                f"root@{ip}", script, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(proc.communicate(), 40)
        except FileNotFoundError:
            return False, "sshpass is not installed on the bot host (apt install sshpass), or add the key manually."
        except asyncio.TimeoutError:
            return False, "SSH password login timed out."
        if proc.returncode != 0:
            return False, err.decode(errors="ignore").strip() or "SSH password login failed (is root login by password allowed?)"
    node = {"name": name, "ip": ip, "ssh_port": int(port), "user": "root", "is_local": False}
    try:
        proc = await asyncio.create_subprocess_exec(
            *wrap_for_node(node, ["docker", "info", "--format", "{{.ServerVersion}}"]),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), 30)
    except asyncio.TimeoutError:
        return False, "Key login timed out."
    if proc.returncode != 0:
        msg = err.decode(errors="ignore").strip()
        return False, msg or "Key login failed - add the key shown by /node key to the worker's authorized_keys."
    return True, out.decode().strip() or "unknown"


async def node_stats(node_name: str) -> Dict[str, Any]:
    script = (
        "echo \"$(nproc)|$(free -m | awk '/Mem:/ {print $3\"/\"$2\" MB\"}')|"
        "$(uptime -p 2>/dev/null || echo up)|$(docker ps -q 2>/dev/null | wc -l)|"
        "$(df -h / | awk 'NR==2 {print $3\"/\"$2}')\""
    )
    rc, out, err = await run(node_name, ["bash", "-c", script], timeout=15)
    if rc != 0 or "|" not in out:
        return {"online": False, "error": err or out or "Unreachable"}
    p = out.splitlines()[-1].split("|")
    p += ["?"] * (5 - len(p))
    return {"online": True, "cores": p[0], "ram": p[1], "uptime": p[2], "containers": p[3], "disk": p[4]}


# ── provisioning ─────────────────────────────────────────────────────────
def _stage1_script() -> str:
    """Post-boot setup, part 1: package index + full upgrade + base tools."""
    upgrade = ("apt-get -o Dpkg::Options::=--force-confold -y upgrade >/dev/null 2>&1 || true\n"
               if AUTO_UPGRADE else "")
    return f"""set -e
export DEBIAN_FRONTEND=noninteractive
mkdir -p /run/sshd
apt-get update -y >/dev/null
{upgrade}apt-get install -y --no-install-recommends openssh-server sudo curl wget nano ca-certificates procps iproute2 iputils-ping >/dev/null
"""


def _stage2_script(root_pass: str, plan_text: str) -> str:
    """Post-boot setup, part 2: system-info tool (fastfetch > neofetch > screenfetch), login hooks, sshd, SSHX."""
    sshx = "(curl -fsSL https://sshx.io/get | sh >/dev/null 2>&1 || true)\n" if ENABLE_SSHX else ""
    return f"""set -e
export DEBIAN_FRONTEND=noninteractive
FETCH_TOOL=""
for pkg in fastfetch neofetch screenfetch; do
  if apt-get install -y --no-install-recommends "$pkg" >/dev/null 2>&1; then FETCH_TOOL="$pkg"; break; fi
done
echo "$FETCH_TOOL" > /etc/apex-fetch-tool
printf '%s\\n' {shlex.quote(plan_text)} > /etc/apex-plan

cat > /usr/local/bin/apex-fetch <<'EOF_FETCH'
#!/bin/bash
# Shows system info with whichever tool is installed (fastfetch, neofetch, screenfetch) + a built-in fallback.
shown=0
for t in fastfetch neofetch screenfetch; do
  if command -v "$t" >/dev/null 2>&1; then "$t" 2>/dev/null && shown=1; break; fi
done
if [ "$shown" = 0 ]; then
  . /etc/os-release 2>/dev/null
  echo "OS:      ${{PRETTY_NAME:-Linux}}"
  echo "Kernel:  $(uname -r)"
  echo "CPU:     $(grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2 | sed 's/^ //')"
  echo "Uptime:  $(uptime -p 2>/dev/null)"
fi
[ -r /etc/apex-plan ] && echo "Plan:    $(cat /etc/apex-plan)"
echo
EOF_FETCH
chmod +x /usr/local/bin/apex-fetch

cat > /etc/profile.d/99-apex-fetch.sh <<'EOF_PROFILE'
# Auto system-info on interactive logins (SSH, web console, SSHX). Runs once per session.
case "$-" in *i*) ;; *) return 0 2>/dev/null ;; esac
[ -t 1 ] || return 0
[ -n "$APEX_FETCH_DONE" ] && return 0
export APEX_FETCH_DONE=1
command -v apex-fetch >/dev/null 2>&1 && apex-fetch
EOF_PROFILE
# non-login interactive shells (SSHX, `bash`) read bashrc instead of profile.d
for rc in /etc/bash.bashrc /root/.bashrc; do
  [ -f "$rc" ] && ! grep -q 99-apex-fetch "$rc" && echo '[ -r /etc/profile.d/99-apex-fetch.sh ] && . /etc/profile.d/99-apex-fetch.sh' >> "$rc"
done
# keep the stock motd/last-login noise out of the way of the fetch output
touch /root/.hushlogin

{sshx}printf 'root:%s\\n' {shlex.quote(root_pass)} | chpasswd
sed -i '1i PermitRootLogin yes\\nPasswordAuthentication yes' /etc/ssh/sshd_config
cat > /usr/local/bin/frosty-init <<'EOF_INIT'
#!/bin/bash
mkdir -p /run/sshd
ssh-keygen -A >/dev/null 2>&1
pgrep -x sshd >/dev/null || /usr/sbin/sshd
EOF_INIT
chmod +x /usr/local/bin/frosty-init
/usr/local/bin/frosty-init
echo "FETCH_TOOL=$FETCH_TOOL"
"""


# ── Docker inside the VPS ────────────────────────────────────────────────
DOCKER_OFF_MSG = ("Docker-in-VPS is off on this node. Best fix: install Sysbox on the node (safe, no privileges). "
                  "Quick fix: put DOCKER_IN_VPS=privileged in the bot's .env and restart (trusted users only — a privileged "
                  "container can take over the host).")

DOCKER_SETUP_SCRIPT = r"""set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -y >/dev/null 2>&1 || true
apt-get install -y --no-install-recommends docker.io iptables ca-certificates >/dev/null
(apt-get install -y --no-install-recommends docker-compose-v2 >/dev/null 2>&1 || apt-get install -y --no-install-recommends docker-compose >/dev/null 2>&1 || true)
# dockerd inside a container needs the legacy iptables backend
update-alternatives --set iptables /usr/sbin/iptables-legacy >/dev/null 2>&1 || true
update-alternatives --set ip6tables /usr/sbin/ip6tables-legacy >/dev/null 2>&1 || true
touch /usr/local/bin/frosty-init
if ! grep -q frosty-dockerd /usr/local/bin/frosty-init; then
cat >> /usr/local/bin/frosty-init <<'EOF_DOCKERINIT'
# frosty-dockerd: start the nested Docker daemon
if command -v dockerd >/dev/null 2>&1 && ! pgrep -x dockerd >/dev/null 2>&1; then
  # cgroup v2: move our processes into a sub-cgroup so dockerd can manage the root cgroup
  if [ -f /sys/fs/cgroup/cgroup.controllers ] && [ -w /sys/fs/cgroup/cgroup.subtree_control ]; then
    mkdir -p /sys/fs/cgroup/init 2>/dev/null
    xargs -rn1 < /sys/fs/cgroup/cgroup.procs > /sys/fs/cgroup/init/cgroup.procs 2>/dev/null || true
    sed -e 's/ / +/g' -e 's/^/+/' < /sys/fs/cgroup/cgroup.controllers > /sys/fs/cgroup/cgroup.subtree_control 2>/dev/null || true
  fi
  rm -f /var/run/docker.pid
  nohup dockerd > /var/log/dockerd.log 2>&1 &
fi
EOF_DOCKERINIT
fi
/usr/local/bin/frosty-init
"""


async def pick_docker_mode(node_name: str) -> str:
    """'sysbox' | 'privileged' | 'off' for new containers on this node (see DOCKER_IN_VPS)."""
    mode = DOCKER_IN_VPS
    if mode in ("off", "0", "false", "no", ""):
        return "off"
    if mode == "privileged":
        return "privileged"
    if mode in ("auto", "sysbox"):
        rc, out, _ = await run(node_name, ["docker", "info", "--format", "{{json .Runtimes}}"], timeout=20)
        if rc == 0 and "sysbox-runc" in out:
            return "sysbox"
        if mode == "auto":
            return "privileged"  # auto: Sysbox if installed, otherwise privileged so Docker always works
    return "off"


def docker_run_args(mode: str) -> List[str]:
    if mode == "sysbox":
        return ["--runtime=sysbox-runc"]
    if mode == "privileged":
        return ["--privileged", "-v", "/var/lib/docker"]  # volume so nested overlay2 works (rm -v cleans it up)
    return []


async def wait_docker(node: str, name: str, secs: int = 25) -> bool:
    rc, _, _ = await run(node, ["docker", "exec", name, "bash", "-c",
                                f"for i in $(seq 1 {secs}); do docker info >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1"],
                         timeout=secs + 20)
    return rc == 0


async def install_docker_inside(node: str, name: str, progress=None) -> Tuple[bool, str]:
    if progress:
        try:
            await progress("🐳 Installing Docker inside the VPS…")
        except Exception:
            pass
    rc, out, err = await run(node, ["docker", "exec", "-i", name, "bash", "-s"], timeout=DEPLOY_TIMEOUT, stdin=DOCKER_SETUP_SCRIPT)
    if rc != 0:
        return False, f"Docker install failed: {(err or out)[-300:]}"
    if not await wait_docker(node, name):
        _, log_tail, _ = await run(node, ["docker", "exec", name, "bash", "-c", "tail -n 5 /var/log/dockerd.log 2>&1"], timeout=15)
        return False, f"Docker installed but the daemon did not start: {clean_text(log_tail)[-300:]}"
    return True, ""



async def _ensure_image(node_name: str, image: str) -> Tuple[bool, str]:
    rc, _, _ = await run(node_name, ["docker", "image", "inspect", image], timeout=20)
    if rc == 0:
        return True, ""
    last = ""
    prefix = "" if "/" in image else "library/"  # official images live under library/, user images (kali) do not
    for src in (image, f"mirror.gcr.io/{prefix}{image}", f"docker.m.daocloud.io/{prefix}{image}"):
        rc, _, err = await run(node_name, ["docker", "pull", src], timeout=600)
        if rc == 0:
            if src != image:
                await run(node_name, ["docker", "tag", src, image], timeout=20)
            return True, ""
        last = err
    return False, f"Could not pull {image}: {last[-300:]}"


async def create_vps(node_name: str, owner_id: int, ram_gb: int, cores: int, disk_gb: int,
                     os_key: str, progress=None) -> Tuple[bool, Dict[str, Any], str]:
    node = storage.get_node(node_name)
    if not node:
        return False, {}, f"Unknown node '{node_name}'"
    node_name = node["name"]
    os_info = OS_IMAGES.get(os_key) or OS_IMAGES["ubuntu-22.04"]
    image = os_info["image"]

    async def step(msg: str):
        if progress:
            try:
                await progress(msg)
            except Exception:
                pass

    rc, _, err = await run(node_name, ["docker", "version", "--format", "{{.Server.Version}}"], timeout=20)
    if rc != 0:
        return False, {}, f"Docker not available on {node_name}: {err[-200:] or 'daemon not running'}"

    await step(f"📥 Pulling `{image}` (first time only)…")
    ok, err = await _ensure_image(node_name, image)
    if not ok:
        return False, {}, err

    # Cap CPUs to what the host really has (otherwise docker refuses to start).
    _, nproc, _ = await run(node_name, ["nproc"], timeout=10)
    host_cpus = int(nproc) if nproc.isdigit() else 1
    use_cpus = max(1, min(cores, host_cpus))

    dmode = await pick_docker_mode(node_name)
    root_pass = gen_password()
    container = f"vps-{owner_id}-{secrets.token_hex(2)}"
    boot = "[ -x /usr/local/bin/frosty-init ] && /usr/local/bin/frosty-init; exec sleep infinity"

    taken = storage.used_ports(node_name)
    exposed = ssh_exposed(node["ip"])
    # Private/NAT'd node: SSH is not offered to users, so do not publish it on the LAN either.
    bind_prefix = "" if exposed else "127.0.0.1:"
    created = False
    ssh_port = 0
    disk_enforced = True
    last_err = ""
    await step("🧱 Creating container…")
    for attempt in range(8):
        ssh_port = secrets.randbelow(PORT_RANGE[1] - PORT_RANGE[0]) + PORT_RANGE[0]
        if ssh_port in taken:
            continue
        argv = [
            "docker", "run", "-d", "--name", container, "--hostname", container.replace("_", "-")[:63],
            "--memory", f"{ram_gb}g", "--memory-swap", f"{ram_gb}g", "--cpus", str(use_cpus),
            "--pids-limit", "4096", "--dns", "1.1.1.1", "--dns", "8.8.8.8",
            "-p", f"{bind_prefix}{ssh_port}:22", "--restart", "unless-stopped",
            "--label", "frosty.vps=1", "--label", f"frosty.owner={owner_id}",
        ]
        argv += docker_run_args(dmode)
        if disk_enforced:
            argv += ["--storage-opt", f"size={disk_gb}g"]
        argv += [image, "bash", "-c", boot]
        rc, _, err = await run(node_name, argv, timeout=120)
        if rc == 0:
            created = True
            break
        last_err = err
        low = err.lower()
        if "storage-opt" in low or "quota" in low or "backing filesystem" in low:
            disk_enforced = False  # overlay2 without pquota: run without a hard disk limit
            await run(node_name, ["docker", "rm", "-f", container], timeout=30)
            continue
        if "already allocated" in low or "address already in use" in low:
            taken.add(ssh_port)
            await run(node_name, ["docker", "rm", "-f", container], timeout=30)
            continue
        break
    if not created:
        await run(node_name, ["docker", "rm", "-f", container], timeout=30)
        return False, {}, last_err[-400:] or "docker run failed"

    await step("📦 Post-boot setup 1/2 — `apt update` + `apt upgrade` (a minute or two)…")
    rc, out, err = await run(node_name, ["docker", "exec", "-i", container, "bash", "-s"],
                             timeout=DEPLOY_TIMEOUT, stdin=_stage1_script())
    if rc != 0:
        await run(node_name, ["docker", "rm", "-f", "-v", container], timeout=30)
        return False, {}, f"Package setup failed: {(err or out)[-400:]}"

    await step("🧰 Post-boot setup 2/2 — installing system-info tool, login banner, SSH & SSHX…")
    plan_text = f"{ram_gb} GB RAM · {cores} vCPU · {disk_gb} GB disk"
    rc, out, err = await run(node_name, ["docker", "exec", "-i", container, "bash", "-s"],
                             timeout=DEPLOY_TIMEOUT, stdin=_stage2_script(root_pass, plan_text))
    if rc != 0:
        await run(node_name, ["docker", "rm", "-f", "-v", container], timeout=30)
        return False, {}, f"Provisioning failed: {(err or out)[-400:]}"
    docker_line = "off (admin has not enabled it on this node)"
    if dmode != "off":
        ok_d, derr = await install_docker_inside(node_name, container, progress)
        docker_line = f"ready ({dmode})" if ok_d else f"FAILED - {derr[:120]}"
    m = re.search(r"FETCH_TOOL=(\S*)", out)
    fetch_tool = (m.group(1) if m else "") or "built-in"

    _, kernel, _ = await run(node_name, ["docker", "exec", container, "uname", "-r"], timeout=15)
    _, cpu, _ = await run(node_name, ["docker", "exec", container, "bash", "-c",
                                      "grep -m1 'model name' /proc/cpuinfo | cut -d: -f2"], timeout=15)
    fetch = clean_text("\n".join([
        f"OS:        {os_info['label']}",
        f"Kernel:    {kernel.strip() or 'n/a'}",
        f"CPU:       {cpu.strip() or 'n/a'} ({cores} vCPU allocated)",
        f"Memory:    {ram_gb} GB",
        f"Disk:      {disk_gb} GB",
        "Shell:     bash",
        f"Fetch:     {fetch_tool} (auto-runs on web console, SSH and SSHX)",
        f"Docker:    {docker_line}",
    ]))
    if not disk_enforced:
        fetch += f"\n(note: {disk_gb}GB disk quota not enforced on this host's filesystem)"

    info = {
        "container_name": container, "node": node_name, "ip": node["ip"], "ssh_port": ssh_port,
        "root_password": root_pass, "ram_gb": ram_gb, "cores": cores, "disk_gb": disk_gb,
        "os_key": os_key, "os_label": os_info["label"], "fetch_output": fetch,
    }
    return True, info, ""


# ── container actions ────────────────────────────────────────────────────
async def container_status(node: str, name: str) -> str:
    rc, out, _ = await run(node, ["docker", "inspect", "-f", "{{.State.Status}}", name], timeout=15)
    return out if rc == 0 else "missing"


async def container_stats(node: str, name: str) -> Optional[Dict[str, str]]:
    rc, out, _ = await run(
        node, ["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}|{{.NetIO}}|{{.PIDs}}", name],
        timeout=25)
    if rc != 0 or out.count("|") < 4:
        return None
    cpu, mem, memp, net, pids = out.splitlines()[-1].split("|")[:5]
    return {"cpu": cpu, "mem": mem, "mem_pct": memp, "net": net, "pids": pids}


async def power(node: str, name: str, action: str) -> Tuple[bool, str]:
    if action not in ("start", "stop", "restart", "delete"):
        return False, "Invalid action"
    if action == "delete":
        _, img, _ = await run(node, ["docker", "inspect", "-f", "{{.Config.Image}}", name], timeout=15)
        rc, out, err = await run(node, ["docker", "rm", "-f", "-v", name], timeout=60)
        if rc == 0 and img.startswith("frosty-resize/"):
            await run(node, ["docker", "rmi", img], timeout=60)  # image left behind by a disk resize
    else:
        rc, out, err = await run(node, ["docker", action, name], timeout=60)
        if rc == 0 and action in ("start", "restart"):
            await run(node, ["docker", "exec", name, "/usr/local/bin/frosty-init"], timeout=15)
    return rc == 0, out if rc == 0 else (err or out or "failed")


async def resize_vps(vps: Dict[str, Any], ram_gb: int, cores: int, disk_gb: int, progress=None,
                     enable_docker: bool = False) -> Tuple[bool, str]:
    """Change RAM / CPU / disk of an existing VPS without losing its files (and optionally turn on Docker-in-VPS).
    RAM + CPU: live `docker update` (no restart). Disk quota / Docker mode cannot change live, so then the container
    is committed to an image and re-created under the same name + SSH port (files, users, packages and the nested
    Docker data survive; running processes restart). On any failure the old container is put back."""
    node, name = vps["node"], vps["container_name"]

    async def step(msg: str):
        if progress:
            try:
                await progress(msg)
            except Exception:
                pass

    status = await container_status(node, name)
    if status == "missing":
        return False, "Container no longer exists on the node."
    _, nproc, _ = await run(node, ["nproc"], timeout=10)
    host_cpus = int(nproc) if nproc.isdigit() else 1
    use_cpus = max(1, min(cores, host_cpus))
    plan_text = f"{ram_gb} GB RAM · {cores} vCPU · {disk_gb} GB disk"

    _, sopt, _ = await run(node, ["docker", "inspect", "-f", "{{.HostConfig.StorageOpt}}", name], timeout=15)
    disk_enforced = "size" in sopt
    _, flags, _ = await run(node, ["docker", "inspect", "-f",
                                   "{{.HostConfig.Privileged}}|{{.HostConfig.Runtime}}|{{range .Mounts}}{{.Destination}};{{end}}|"
                                   "{{range $p,$c := .HostConfig.PortBindings}}{{(index $c 0).HostIp}}{{end}}", name], timeout=15)
    parts = (flags.strip().splitlines() or [""])[-1].split("|") + ["", "", "", ""]
    cur_priv, cur_runtime, mounts, hostip = parts[0] == "true", parts[1], parts[2], parts[3].strip()
    has_docker_mode = cur_priv or cur_runtime.startswith("sysbox")

    add_mode: Optional[str] = None
    if enable_docker and not has_docker_mode:
        add_mode = await pick_docker_mode(node)
        if add_mode == "off":
            return False, DOCKER_OFF_MSG

    recreate = (disk_enforced and int(vps["disk_gb"]) != int(disk_gb)) or add_mode is not None

    if not recreate:
        await step("⚙️ Applying new RAM / CPU limits live…")
        rc, _, err = await run(node, ["docker", "update", "--memory", f"{ram_gb}g", "--memory-swap", f"{ram_gb}g",
                                      "--cpus", str(use_cpus), name], timeout=60)
        if rc != 0:
            return False, (err or "docker update failed")[-400:]
    else:
        was_running = status == "running"
        bind_prefix = f"{hostip}:" if hostip else ""
        old_name = f"{name}-old"
        tmp_img = f"frosty-resize/{name}:{int(time.time())}"
        await step("💾 Saving the VPS filesystem (can take a few minutes for big disks)…")
        rc, _, err = await run(node, ["docker", "commit", name, tmp_img], timeout=DEPLOY_TIMEOUT)
        if rc != 0:
            return False, f"Could not snapshot the VPS: {err[-300:]}"
        await step("🔁 Re-creating the VPS…")
        await run(node, ["docker", "stop", "-t", "10", name], timeout=60)
        rc, _, err = await run(node, ["docker", "rename", name, old_name], timeout=20)
        if rc != 0:
            await run(node, ["docker", "start", name], timeout=30)
            await run(node, ["docker", "rmi", tmp_img], timeout=60)
            return False, f"Could not prepare the swap: {err[-300:]}"
        boot = "[ -x /usr/local/bin/frosty-init ] && /usr/local/bin/frosty-init; exec sleep infinity"
        extra: List[str] = []
        if cur_runtime.startswith("sysbox"):
            extra += [f"--runtime={cur_runtime}"]
        elif add_mode == "sysbox":
            extra += ["--runtime=sysbox-runc"]
        if cur_priv or add_mode == "privileged":
            extra += ["--privileged"]
        reuse_volume = "/var/lib/docker" in mounts
        if reuse_volume:
            extra += ["--volumes-from", old_name]  # keeps images/containers of the nested Docker
        elif add_mode == "privileged":
            extra += ["-v", "/var/lib/docker"]
        argv = [
            "docker", "run", "-d", "--name", name, "--hostname", name.replace("_", "-")[:63],
            "--memory", f"{ram_gb}g", "--memory-swap", f"{ram_gb}g", "--cpus", str(use_cpus),
            "--pids-limit", "4096", "--dns", "1.1.1.1", "--dns", "8.8.8.8",
            "-p", f"{bind_prefix}{int(vps['ssh_port'])}:22", "--restart", "unless-stopped",
            "--label", "frosty.vps=1", "--label", f"frosty.owner={vps['owner_id']}", *extra,
        ]
        if disk_enforced:
            argv += ["--storage-opt", f"size={disk_gb}g"]
        argv += [tmp_img, "bash", "-c", boot]
        rc, _, err = await run(node, argv, timeout=120)
        if rc != 0:  # roll back: old container comes back untouched
            await run(node, ["docker", "rm", "-f", name], timeout=30)
            await run(node, ["docker", "rename", old_name, name], timeout=20)
            if was_running:
                await run(node, ["docker", "start", name], timeout=30)
                await run(node, ["docker", "exec", name, "/usr/local/bin/frosty-init"], timeout=15)
            await run(node, ["docker", "rmi", tmp_img], timeout=60)
            return False, f"Re-create failed (your old VPS was restored): {err[-300:]}"
        # keep the nested-docker volume (it now belongs to the new container) -> no -v when it was reused
        await run(node, ["docker", "rm", "-f", *([] if reuse_volume else ["-v"]), old_name], timeout=60)
        if not was_running and not enable_docker:
            await run(node, ["docker", "stop", name], timeout=30)

    if enable_docker:
        await run(node, ["docker", "start", name], timeout=30)
        ok, err = await install_docker_inside(node, name, progress)
        if not ok:
            return False, err
    if await container_status(node, name) == "running":
        await run(node, ["docker", "exec", name, "bash", "-c", 'printf "%s\\n" "$1" > /etc/apex-plan', "_", plan_text], timeout=15)
    return True, ""


async def reset_password(node: str, name: str) -> Tuple[bool, str]:
    new = gen_password()
    await run(node, ["docker", "start", name], timeout=30)
    rc, out, err = await run(node, ["docker", "exec", "-i", name, "chpasswd"], timeout=20, stdin=f"root:{new}\n")
    if rc != 0:
        return False, err or out or "Failed to reset password"
    await run(node, ["docker", "exec", name, "/usr/local/bin/frosty-init"], timeout=15)
    return True, new


SSHX_SCRIPT = r"""
export PATH=$PATH:/usr/local/bin:/root/.local/bin
LOG=/tmp/sshx.log; INST=/tmp/sshx_install.log
# 1) can this container reach sshx.io at all?
if ! curl -sS -m 10 -o /dev/null https://sshx.io 2>/tmp/sshx_net.log; then
  echo "ERR:NET:$(tr '\n' ' ' </tmp/sshx_net.log | cut -c1-220)"; exit 3
fi
# 2) install the client if needed
if ! command -v sshx >/dev/null 2>&1; then
  command -v curl >/dev/null 2>&1 || { apt-get update -y >/dev/null 2>&1; apt-get install -y --no-install-recommends curl ca-certificates tar gzip >/dev/null 2>&1; }
  curl -fsSL -m 60 https://sshx.io/get -o /tmp/sshx_get.sh >"$INST" 2>&1 && sh /tmp/sshx_get.sh >>"$INST" 2>&1
  command -v sshx >/dev/null 2>&1 || { echo "ERR:INSTALL:$(tail -n 3 "$INST" | tr '\n' ' ' | cut -c1-250)"; exit 4; }
fi
# 3) start it and wait for the link (NOTE: capture into a variable — `pipeline && exit 0` would exit on an EMPTY result)
pkill -x sshx 2>/dev/null; rm -f "$LOG"
SHELL=/bin/bash nohup sshx --quiet >"$LOG" 2>&1 &
for i in $(seq 1 30); do
  url="$(sed 's/\x1b\[[0-9;]*[A-Za-z]//g' "$LOG" 2>/dev/null | grep -oE 'https://sshx\.io/s/[A-Za-z0-9_#/-]+' | head -n1)"
  if [ -n "$url" ]; then echo "URL:$url"; exit 0; fi
  if ! pgrep -x sshx >/dev/null 2>&1; then echo "ERR:RUN:$(tail -n 3 "$LOG" | tr '\n' ' ' | cut -c1-250)"; exit 5; fi
  sleep 1
done
echo "ERR:TIMEOUT:$(tail -n 3 "$LOG" | tr '\n' ' ' | cut -c1-250)"; exit 6
"""


def parse_sshx_output(out: str, err: str = "") -> Tuple[bool, str]:
    """Turns the SSHX script output into (ok, link-or-explanation)."""
    out = _ANSI.sub("", out or "")
    m = re.search(r"^URL:(https://sshx\.io/s/\S+)", out, re.M)
    if m:
        return True, m.group(1)
    m = re.search(r"^ERR:(NET|INSTALL|RUN|TIMEOUT):(.*)$", out, re.M)
    if m:
        kind, detail = m.group(1), m.group(2).strip()
        text = {
            "NET": "This VPS cannot reach sshx.io (DNS or outbound firewall on the node). Check the node's internet/DNS",
            "INSTALL": "Could not install the SSHX client",
            "RUN": "SSHX started but exited immediately",
            "TIMEOUT": "SSHX did not produce a link within 30 seconds",
        }[kind]
        return False, f"{text}{(': ' + detail) if detail else ''}"
    return False, (err or out.strip() or "SSHX script produced no output")[:300]


async def get_sshx(node: str, name: str) -> Tuple[bool, str]:
    if not ENABLE_SSHX:
        return False, "SSHX is disabled by the administrator."
    await run(node, ["docker", "start", name], timeout=30)
    rc, out, err = await run(node, ["docker", "exec", name, "bash", "-c", SSHX_SCRIPT], timeout=120)
    return parse_sshx_output(out, err)


def console_argv(vps: Dict[str, Any]) -> List[str]:
    """argv for an interactive shell inside the container, executed on whichever node hosts it.
    Goes through `docker exec` on the node, so it works with private IPs / NAT / closed SSH ports."""
    node = storage.get_node(vps["node"]) or storage.local_node()
    inner = ["docker", "exec", "-it", "-e", "TERM=xterm-256color", vps["container_name"],
             "/bin/sh", "-c", "command -v bash >/dev/null 2>&1 && exec bash -l || exec sh"]
    return wrap_for_node(node, inner, tty=True)
