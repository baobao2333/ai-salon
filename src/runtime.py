"""Run one isolated salon, its MCPX OAuth provider and optional HTTPS tunnel."""

import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import plistlib
import re
import secrets
import signal
import socket
import subprocess
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Thread
import time
from urllib.parse import urlsplit

from admin_api import AdminServer
from gateway import DEFAULT_REFRESH_TTL, DEFAULT_TOKEN_TTL, Gateway
from moderator import TIMEOUT_SEC as MODERATOR_TIMEOUT_SEC
from orchestrator import Orchestrator, positive_interval
from salon_store import ROOT, Store

RUNTIME = ROOT / "runtime"
STATE = RUNTIME / "status.json"
CONFIG = RUNTIME / "mcpx" / "config.yaml"
OAUTH_SECRETS = CONFIG.with_name("secrets.json")
ADMIN_TOKEN = RUNTIME / "admin-token"
TUNNEL_CONFIG = RUNTIME / "tunnel.json"
AUDIT = RUNTIME / "audit.jsonl"
DEFAULT_BIN = Path.home() / "Library/Application Support/ArrowMcpxSource/bin"
TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
LAUNCHD_LABEL = "com.local.ai-salon"


def atomic_write(path, text):
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def dump(path, value):
    atomic_write(path, json.dumps(value, indent=2) + "\n")


def load_oauth_secrets():
    if OAUTH_SECRETS.exists():
        OAUTH_SECRETS.chmod(0o600)
        return json.loads(OAUTH_SECRETS.read_text(encoding="utf-8"))
    value = {"password": secrets.token_urlsafe(24), "token_secret": secrets.token_hex(32)}
    dump(OAUTH_SECRETS, value)
    return value


def load_admin_token():
    if ADMIN_TOKEN.exists():
        ADMIN_TOKEN.chmod(0o600)
        return ADMIN_TOKEN.read_text(encoding="utf-8").strip()
    value = secrets.token_urlsafe(32)
    atomic_write(ADMIN_TOKEN, value + "\n")
    return value


def identity(pid):
    # Keep ps output identical in Terminal and Codex so the saved process
    # identity also matches the current supervisor, started in Shanghai time.
    env = {**os.environ, "LC_ALL": "C", "TZ": "Asia/Shanghai"}
    value = subprocess.run(
        ["/bin/ps", "-ww", "-p", str(pid), "-o", "lstart=", "-o", "command="],
        capture_output=True, text=True, check=False, env=env,
    ).stdout.strip()
    if str(Path(__file__).resolve()) + " supervise" in value:
        return value
    return None


def status():
    try:
        value = json.loads(STATE.read_text())
    except FileNotFoundError:
        return None
    if identity(value["pid"]) == value["identity"]:
        return value
    return None


def wait_until(check, timeout, message):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.15)
    raise RuntimeError(message)


def spawn(binary, args, log, env=None):
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError(f"Executable unavailable: {binary}")
    with log.open("wb") as stream:
        return subprocess.Popen([str(binary), *args], stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=stream, env=env, cwd=ROOT)


def ensure_running(child, name):
    if child.poll() is not None:
        raise RuntimeError(f"{name} exited with status {child.returncode}. See runtime logs.")


def validate_public_url(public_url):
    issuer = (public_url or "").strip().rstrip("/")
    url = urlsplit(issuer)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.path or url.query or url.fragment):
        raise RuntimeError("SALON_PUBLIC_URL must be an HTTPS origin.")
    return issuer


def load_tunnel_config():
    if not TUNNEL_CONFIG.exists():
        return {}
    return json.loads(TUNNEL_CONFIG.read_text(encoding="utf-8"))


def effective_env(env):
    merged = dict(env)
    saved = load_tunnel_config()
    if saved.get("external_tunnel") and "SALON_EXTERNAL_TUNNEL" not in merged:
        merged["SALON_EXTERNAL_TUNNEL"] = "1"
    for key, env_key in (("public_url", "SALON_PUBLIC_URL"), ("gateway_port", "SALON_GATEWAY_PORT"),
                         ("admin_port", "SALON_ADMIN_PORT")):
        if saved.get(key) is not None and env_key not in merged:
            merged[env_key] = str(saved[key])
    return merged


def oauth_ttls(env):
    def ttl(key, default, maximum=None):
        bounds = "at least 60" if maximum is None else f"between 60 and {maximum}"
        message = f"{key} must be an integer {bounds}."
        try:
            value = int(env.get(key, default))
        except ValueError as exc:
            raise RuntimeError(message) from exc
        if value < 60 or (maximum is not None and value > maximum):
            raise RuntimeError(message)
        return value

    return (ttl("SALON_TOKEN_TTL", DEFAULT_TOKEN_TTL, DEFAULT_TOKEN_TTL),
            ttl("SALON_REFRESH_TTL", DEFAULT_REFRESH_TTL))


def resolve_gateway_port(local, env):
    # Remotely managed or external tunnels (e.g. Tailscale Funnel) need a fixed origin port.
    external = not local and env.get("SALON_EXTERNAL_TUNNEL") == "1"
    token_tunnel = not local and env.get("SALON_PUBLIC_URL") and env.get("SALON_TUNNEL_TOKEN")
    fixed = external or bool(token_tunnel)
    port = int(env.get("SALON_GATEWAY_PORT", "8787" if fixed else "0"))
    if fixed and not 1 <= port <= 65535:
        raise RuntimeError("SALON_GATEWAY_PORT must be between 1 and 65535 in fixed tunnel mode.")
    return port


def tunnel_args(local_origin, env):
    public_url = env.get("SALON_PUBLIC_URL")
    if env.get("SALON_EXTERNAL_TUNNEL") == "1":
        return None, validate_public_url(public_url)
    token, name = env.get("SALON_TUNNEL_TOKEN"), env.get("SALON_TUNNEL_NAME")
    common = ["tunnel", "--no-autoupdate", "--protocol", "http2"]
    if public_url and (token or name):
        issuer = validate_public_url(public_url)
        # Pass remotely managed token via TUNNEL_TOKEN env rather than command-line argv.
        return common + ["run", *([] if token else ["--url", local_origin, name])], issuer
    return common + ["--url", local_origin, "--metrics", "127.0.0.1:0"], None


def start_tunnel(local_origin, children, env=None):
    env = dict(os.environ if env is None else env)
    args, issuer = tunnel_args(local_origin, env)
    if args is None:
        return issuer
    log = RUNTIME / "tunnel.log"
    if env.get("SALON_TUNNEL_TOKEN"):
        env["TUNNEL_TOKEN"] = env["SALON_TUNNEL_TOKEN"]
    tunnel = spawn(Path(env.get("SALON_CLOUDFLARED_BIN", DEFAULT_BIN / "cloudflared")), args, log, env)
    children.append(tunnel)

    def registered():
        ensure_running(tunnel, "Cloudflare tunnel")
        content = log.read_text(encoding="utf-8", errors="replace")
        if "Registered tunnel connection" in content:
            if issuer is not None:
                return issuer
            match = TUNNEL_URL.search(content)
            if match:
                return match.group()

    return wait_until(registered, 42, "Tunnel did not register. See runtime/tunnel.log.")


def spawn_mcpx():
    env = {key: val for key, val in os.environ.items()
           if not key.startswith("MCPX_") and key != "SALON_TUNNEL_TOKEN"}
    # spawn runs in ROOT. Keep the observer Unix socket address short even in deep checkouts.
    env["MCPX_HOME"] = str(CONFIG.parent.relative_to(ROOT))
    return spawn(Path(os.environ.get("SALON_MCPX_BIN", DEFAULT_BIN / "mcpx")),
                 ["-log-level", "warn"], RUNTIME / "mcpx.log", env)


def run_orchestrator(orchestrator, interval, stop_event):
    while not stop_event.is_set():
        try:
            orchestrator.tick()
        except Exception:
            logging.exception("Salon orchestrator tick failed")
        stop_event.wait(interval)


def serve(local):
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with (RUNTIME / "service.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        STATE.unlink(missing_ok=True)
        db_path = RUNTIME / "salon-local.sqlite3" if local else ROOT / "data" / "salon.sqlite3"
        store = Store(db_path)
        store.seed()
        env = effective_env(os.environ)
        token_ttl, refresh_ttl = oauth_ttls(env)
        mcp_write_enabled = env.get("SALON_ENABLE_MCP_WRITE") == "1"
        gateway_port = resolve_gateway_port(local, env)
        admin_port = int(env.get("SALON_ADMIN_PORT", "0"))
        if admin_port and gateway_port and admin_port == gateway_port:
            raise RuntimeError("SALON_ADMIN_PORT must differ from SALON_GATEWAY_PORT.")
        server = Gateway(("127.0.0.1", gateway_port), store, RUNTIME, enable_mcp_write=mcp_write_enabled)
        children = []
        admin = admin_thread = orchestrator_thread = None
        stop_event = Event()
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        audit = logging.getLogger("salon.audit")
        audit_path = RUNTIME / "audit-local.jsonl" if local else AUDIT
        audit.addHandler(logging.FileHandler(audit_path, encoding="utf-8"))
        audit.propagate = False
        signal.signal(signal.SIGTERM, interrupt)
        try:
            gateway_port = server.server_port
            issuer = f"http://127.0.0.1:{gateway_port}"
            if not local:
                issuer = start_tunnel(issuer, children, env)

            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                upstream_port = sock.getsockname()[1]
            CONFIG.parent.mkdir(mode=0o700, exist_ok=True)
            oauth = load_oauth_secrets()
            dump(CONFIG, {
                "server": {
                    "host": "127.0.0.1", "port": upstream_port, "allowed_origins": [issuer],
                },
                "auth": {"mode": "oauth", "oauth": {
                    "server_url": issuer, "password": oauth["password"],
                    "token_secret": oauth["token_secret"], "token_ttl": token_ttl,
                }},
                "security": {
                    "commands": {"default": "deny", "deny": [".*"]},
                    "files": {"deny": [".*"]},
                },
                "workspaces": [], "terminal": {"enabled": False}, "file_watch": {"enabled": False},
                "discovery": {"mcp": {"enabled": False}, "skills": {"enabled": False}},
            })
            mcpx = spawn_mcpx()
            children.append(mcpx)
            server.configure(issuer, upstream_port, audit, token_secret=bytes.fromhex(oauth["token_secret"]),
                             token_ttl=token_ttl, refresh_ttl=refresh_ttl)

            def ready():
                ensure_running(mcpx, "MCPX")
                try:
                    code, _, data = server.upstream("GET", "/.well-known/oauth-authorization-server")
                    return code == 200 and json.loads(data)["issuer"] == issuer
                except OSError:
                    return False

            wait_until(ready, 8, "MCPX OAuth did not become ready. See runtime/mcpx.log.")
            admin = AdminServer(admin_port, store, load_admin_token(),
                                mcp_write_enabled=mcp_write_enabled)
            admin_thread = Thread(target=admin.serve_forever, name="salon-admin", daemon=True)
            admin_thread.start()
            if os.environ.get("SALON_ORCHESTRATOR") != "0":
                interval = positive_interval(os.environ.get("SALON_ORCHESTRATOR_INTERVAL", "2.0"))
                orchestrator_thread = Thread(target=run_orchestrator, args=(Orchestrator(store), interval, stop_event),
                                             name="salon-orchestrator", daemon=True)
                orchestrator_thread.start()
            dump(STATE, {
                "pid": os.getpid(), "identity": identity(os.getpid()), "mode": "local" if local else "https",
                "url": issuer + "/mcp", "local_url": f"http://127.0.0.1:{gateway_port}/mcp",
                "admin_url": admin.url,
            })
            logging.info("AI Salon started (%s)", "local" if local else "https")
            server.timeout = 0.5
            while True:
                server.handle_request()
                for child in children:
                    ensure_running(child, "Salon service component")
        except KeyboardInterrupt:
            logging.info("AI Salon stopping")
        finally:
            stop_event.set()
            if orchestrator_thread is not None and orchestrator_thread.is_alive():
                orchestrator_thread.join()
            if admin is not None:
                if admin_thread is not None and admin_thread.is_alive():
                    admin.shutdown()
                    admin_thread.join()
                admin.server_close()
            for child in reversed(children):
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
            server.server_close()
            STATE.unlink(missing_ok=True)


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def stop_supervisor(active):
    if active:
        os.kill(active["pid"], signal.SIGTERM)
        wait_until(lambda: status() is None, MODERATOR_TIMEOUT_SEC + 12,
                   "Salon did not stop. See runtime/service.log.")


def launch_agent_plist():
    path = dict.fromkeys((str(Path(sys.executable).parent), "/usr/local/bin", "/opt/homebrew/bin",
                          "/usr/bin", "/bin", "/usr/sbin", "/sbin"))
    log = str(RUNTIME / "service.log")
    return {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "supervise"],
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 5,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {"PATH": ":".join(path)},
    }


def launch_agent_path():
    default = Path.home() / "Library/LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    return Path(os.environ.get("SALON_LAUNCHD_PLIST", default)).expanduser().absolute()


def launchctl(*args, quiet=False):
    output = subprocess.DEVNULL if quiet else None
    return subprocess.run(["/bin/launchctl", *args], check=False, stdout=output, stderr=output).returncode


def start_supervisor(local):
    message = "Salon startup timed out. See runtime/service.log."
    if not local:
        plist = launch_agent_path()
        target = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
        if (plist.is_file() and plistlib.loads(plist.read_bytes()).get("WorkingDirectory") == str(ROOT)
                and launchctl("print", target, quiet=True) == 0):
            if launchctl("kickstart", target):
                raise RuntimeError(f"Could not start {LAUNCHD_LABEL}.")
            return wait_until(status, 52, message)

    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with (RUNTIME / "service.log").open("ab") as stream:
        child = subprocess.Popen([
            sys.executable, str(Path(__file__).resolve()), "supervise", *(["--local"] if local else []),
        ], stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, start_new_session=True, cwd=ROOT)

    def started():
        if value := status():
            return value
        ensure_running(child, "AI Salon")
        return None

    return wait_until(started, 52, message)


def autostart(action):
    plist = launch_agent_path()
    domain = f"gui/{os.getuid()}"

    def loaded():
        return launchctl("print", f"{domain}/{LAUNCHD_LABEL}", quiet=True) == 0

    if action == "install":
        RUNTIME.mkdir(mode=0o700, exist_ok=True)
        plist.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(plist, plistlib.dumps(launch_agent_plist()).decode("utf-8"))
        # Release the service lock before launchd starts a new supervisor.
        stop_supervisor(status())
    if action in ("install", "uninstall"):
        if launchctl("bootout", domain, str(plist), quiet=True) and loaded():
            raise RuntimeError(f"Could not unload {LAUNCHD_LABEL}.")
    if action == "install":
        if launchctl("bootstrap", domain, str(plist)):
            raise RuntimeError(f"Could not load {LAUNCHD_LABEL}. Run from a macOS GUI login session.")
        wait_until(status, 52, "Salon startup timed out. See runtime/service.log.")
    elif action == "uninstall":
        plist.unlink(missing_ok=True)
    print(json.dumps({"label": LAUNCHD_LABEL, "plist_path": str(plist), "installed": plist.is_file(),
                      "loaded": loaded(), "running": status() is not None}))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="AI Salon service control")
    parser.add_argument("action", choices=["start", "supervise", "stop", "status", "audit",
                                           "access-code", "admin-token", "config-tunnel", "autostart"])
    parser.add_argument("autostart_action", nargs="?", choices=["install", "uninstall", "status"])
    parser.add_argument("--local", action="store_true", help="Use loopback only, without Cloudflare")
    parser.add_argument("--public-url", help="Fixed HTTPS origin for external tunnel (e.g. Tailscale Funnel)")
    parser.add_argument("--gateway-port", type=int, default=8787, help="Local gateway port for fixed tunnel (default 8787)")
    parser.add_argument("--admin-port", type=int, default=49832, help="Local admin console port (default 49832)")
    parser.add_argument("--clear", action="store_true", help="Remove saved external tunnel configuration")
    args = parser.parse_args()
    if (args.action == "autostart") != (args.autostart_action is not None):
        parser.error("Use 'autostart {install,uninstall,status}' to manage the LaunchAgent.")
    try:
        if args.action == "autostart":
            autostart(args.autostart_action)
            return
        active = status()
        if args.action == "supervise":
            serve(args.local)
        elif args.action == "start":
            mode = "local" if args.local else "https"
            if active is None:
                active = start_supervisor(args.local)
            if active["mode"] != mode:
                raise RuntimeError(f"Active mode is {active['mode']}. Stop it before changing mode.")
            print(active["url"])
        elif args.action == "stop":
            stop_supervisor(active)
            print("AI Salon stopped.")
        elif args.action == "status":
            if active:
                print(json.dumps({key: val for key, val in active.items() if key != "identity"}, indent=2))
            else:
                print("AI Salon is stopped.")
        elif args.action == "audit":
            if AUDIT.is_file():
                print(AUDIT.read_text(encoding="utf-8"), end="")
        elif args.action == "config-tunnel":
            RUNTIME.mkdir(mode=0o700, exist_ok=True)
            if args.clear:
                TUNNEL_CONFIG.unlink(missing_ok=True)
                print("已清除固定隧道配置，恢复默认临时隧道。")
                return
            if not args.public_url:
                saved = load_tunnel_config()
                print(json.dumps(saved, indent=2) if saved else "当前未配置固定外部隧道（使用默认临时隧道）。")
                return
            issuer = validate_public_url(args.public_url)
            if not 1 <= args.gateway_port <= 65535 or not 1 <= args.admin_port <= 65535:
                raise RuntimeError("Ports must be between 1 and 65535.")
            if args.gateway_port == args.admin_port:
                raise RuntimeError("gateway-port and admin-port must be different.")
            cfg = {"external_tunnel": True, "public_url": issuer,
                   "gateway_port": args.gateway_port, "admin_port": args.admin_port}
            dump(TUNNEL_CONFIG, cfg)
            TUNNEL_CONFIG.chmod(0o600)
            print(json.dumps(cfg, indent=2))
        elif args.action in ("access-code", "admin-token"):
            if not active:
                raise RuntimeError("Start AI Salon first.")
            if not sys.stdout.isatty():
                raise RuntimeError(f"Run {args.action} from your Terminal.")
            if args.action == "admin-token":
                print(ADMIN_TOKEN.read_text(encoding="utf-8").strip())
            else:
                print(json.loads(CONFIG.read_text())["auth"]["oauth"]["password"])
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
