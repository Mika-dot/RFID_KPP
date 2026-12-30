"""One-time interactive gateway deployment. Run from a verified checkout as root."""
import getpass
import json
import os
from pathlib import Path
import subprocess
import tempfile
import urllib.request

SHA = "8e95fc6ee1091ca9b719a35a27c2048b2e784656"
root = Path("/opt/perimeter-resilience-releases") / SHA
base = Path("/etc/perimeter-resilience.env")


def quote(value):
    if not value or any(c in value for c in "\n\r\0"):
        raise SystemExit("Empty or invalid credentials")
    return '"' + value.replace(chr(92), chr(92)*2).replace('"', chr(92)+'"') + '"'


def run(*args):
    subprocess.run(args, check=True)


def main():
    if os.getuid() or base.is_symlink() or base.stat().st_uid or base.stat().st_mode & 0o077:
        raise SystemExit("Check root and private environment file")
    cfg = json.loads(Path("/etc/perimeter/gateway.json").read_text(encoding="utf-8-sig"))
    env = base.read_text(encoding="utf-8-sig")
    if "PERIMETER_HA_TOKEN=" not in env or cfg.get("port") != 5051:
        raise SystemExit("Check HA environment and port")
    if not root.exists():
        run("git", "clone", "--quiet", "--no-checkout", "--local", ".", root)
        run("git", "-C", root, "checkout", "--quiet", "--detach", SHA)
    if root.is_symlink() or root.stat().st_uid or subprocess.check_output(
            ["git", "-C", root, "rev-parse", "HEAD"], text=True).strip() != SHA:
        raise SystemExit("Unexpected release")
    os.chdir(root)
    run("/usr/bin/python3", "-B", "-c", "import gateway.reports, gateway.report_http")
    user = input("Логин сайта Периметр: ").strip()
    password = getpass.getpass("Пароль сайта: ")
    if password != getpass.getpass("Повторите пароль: ") or ":" in user:
        raise SystemExit("Check credentials")
    env += "\nKPP_WEB_AUTH_USER=" + quote(user) + "\nKPP_WEB_AUTH_PASSWORD=" + quote(password) + "\n"
    cfg["report_reserve"] = dict(directory="/var/lib/perimeter-behavior/reports", days=31, refresh_sec=900)
    with tempfile.NamedTemporaryFile(dir="/etc", prefix="perimeter-reports-", mode="w", delete=False) as f:
        f.write(env)
        private = f.name
    with tempfile.NamedTemporaryFile(dir="/etc/perimeter", prefix="gateway-reports-", mode="w", delete=False) as f:
        json.dump(cfg, f)
        config = f.name
    run("chgrp", "perimeter-observer", config)
    os.chmod(config, 0o640)
    print("Перезапуск шлюза и проверка копии, до 310 секунд.", flush=True)
    run("/usr/bin/python3", "-B", "deploy/ha/install_resilience.py", "--install", "--root", root,
        "--python", "/usr/bin/python3", "--gateway-config", config, "--env-file", private, "--release", SHA)
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            "http://127.0.0.1:5051/health/reports", timeout=5) as response:
        print(response.read().decode())


if __name__ == "__main__":
    main()
