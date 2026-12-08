"""Run one isolated salon, its MCPX OAuth provider and optional HTTPS tunnel."""

import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import time

from gateway import Gateway
from salon_store import ROOT, Store

RUNTIME = ROOT / "runtime"
STATE = RUNTIME / "status.json"
CONFIG = RUNTIME / "mcpx" / "config.yaml"
AUDIT = RUNTIME / "audit.jsonl"
DEFAULT_BIN = Path.home() / "Library/Application Support/ArrowMcpxSource/bin"
TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def dump(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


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


def serve(local):
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with (RUNTIME / "service.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        STATE.unlink(missing_ok=True)
        store = Store(ROOT / "data" / "salon.sqlite3")
        store.seed()
        server = Gateway(("127.0.0.1", 0), store, RUNTIME)
        children = []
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
                tunnel_log = RUNTIME / "tunnel.log"
                tunnel = spawn(Path(os.environ.get("SALON_CLOUDFLARED_BIN", DEFAULT_BIN / "cloudflared")), [
                    "tunnel", "--url", issuer, "--no-autoupdate", "--protocol", "http2",
                    "--metrics", "127.0.0.1:0",
                ], tunnel_log)
                children.append(tunnel)

                def public_url():
                    ensure_running(tunnel, "Cloudflare quick tunnel")
                    content = tunnel_log.read_text(encoding="utf-8", errors="replace")
                    match = TUNNEL_URL.search(content)
                    if match and "Registered tunnel connection" in content:
                        return match.group()

                issuer = wait_until(public_url, 42, "Tunnel did not register. See runtime/tunnel.log.")

            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                upstream_port = sock.getsockname()[1]
            CONFIG.parent.mkdir(mode=0o700, exist_ok=True)
            dump(CONFIG, {
                "server": {
                    "host": "127.0.0.1", "port": upstream_port, "allowed_origins": [issuer],
                },
                "auth": {"mode": "oauth", "oauth": {
                    "server_url": issuer, "password": secrets.token_urlsafe(24),
                    "token_secret": secrets.token_hex(32), "token_ttl": 28800,
                }},
                "security": {
                    "commands": {"default": "deny", "deny": [".*"]},
                    "files": {"deny": [".*"]},
                },
                "workspaces": [], "terminal": {"enabled": False}, "file_watch": {"enabled": False},
                "discovery": {"mcp": {"enabled": False}, "skills": {"enabled": False}},
            })
            env = {key: val for key, val in os.environ.items() if not key.startswith("MCPX_")}
            env["MCPX_HOME"] = str(CONFIG.parent)
            mcpx = spawn(Path(os.environ.get("SALON_MCPX_BIN", DEFAULT_BIN / "mcpx")),
                         ["-log-level", "warn"], RUNTIME / "mcpx.log", env)
            children.append(mcpx)
            server.configure(issuer, upstream_port, audit)

            def ready():
                ensure_running(mcpx, "MCPX")
                try:
                    code, _, data = server.upstream("GET", "/.well-known/oauth-authorization-server")
                    return code == 200 and json.loads(data)["issuer"] == issuer
                except OSError:
                    return False

            wait_until(ready, 8, "MCPX OAuth did not become ready. See runtime/mcpx.log.")
            dump(STATE, {
                "pid": os.getpid(), "identity": identity(os.getpid()), "mode": "local" if local else "https",
                "url": issuer + "/mcp", "local_url": f"http://127.0.0.1:{gateway_port}/mcp",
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


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="AI Salon service control")
    parser.add_argument("action", choices=["start", "supervise", "stop", "status", "audit", "access-code"])
    parser.add_argument("--local", action="store_true", help="Use loopback only, without Cloudflare")
    args = parser.parse_args()
    try:
        active = status()
        if args.action == "supervise":
            serve(args.local)
        elif args.action == "start":
            mode = "local" if args.local else "https"
            if active is None:
                RUNTIME.mkdir(mode=0o700, exist_ok=True)
                with (RUNTIME / "service.log").open("ab") as stream:
                    child = subprocess.Popen([
                        sys.executable, str(Path(__file__).resolve()), "supervise",
                        *(["--local"] if args.local else []),
                    ], stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, start_new_session=True, cwd=ROOT)

                def started():
                    if value := status():
                        return value
                    ensure_running(child, "AI Salon")
                    return None

                active = wait_until(started, 52, "Salon startup timed out. See runtime/service.log.")
            if active["mode"] != mode:
                raise RuntimeError(f"Active mode is {active['mode']}. Stop it before changing mode.")
            print(active["url"])
        elif args.action == "stop":
            if active:
                os.kill(active["pid"], signal.SIGTERM)
                wait_until(lambda: status() is None, 12, "Salon did not stop. See runtime/service.log.")
            print("AI Salon stopped.")
        elif args.action == "status":
            if active:
                print(json.dumps({key: val for key, val in active.items() if key != "identity"}, indent=2))
            else:
                print("AI Salon is stopped.")
        elif args.action == "audit":
            if AUDIT.is_file():
                print(AUDIT.read_text(encoding="utf-8"), end="")
        elif args.action == "access-code":
            if not active:
                raise RuntimeError("Start AI Salon first.")
            if not sys.stdout.isatty():
                raise RuntimeError("Run access-code from your Terminal.")
            print(json.loads(CONFIG.read_text())["auth"]["oauth"]["password"])
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
