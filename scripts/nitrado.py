"""
Nitrado: the server side of the deploy and survivor-board workflows. The Nitrado API for
restarts and for reading the server's log folder, the FTP for uploading single files.

    python scripts/nitrado.py restart --note "deploy abc1234" --player-message "Restarting for a config update"
    python scripts/nitrado.py logs list                      # the server's ADM and RPT files: size, age of the copy
    python scripts/nitrado.py logs pull --adm nitrado-logs/adm --rpt /tmp/rpt
    python scripts/nitrado.py put remote/dayzxb_missions/dayzOffline.nasdara/db/messages.xml \\
                                  /dayzxb_missions/dayzOffline.nasdara/db/messages.xml

Credentials come from the environment, never from arguments: NITRADO_SERVICE_TOKEN (a long-life
token with the "service" scope) for the API; FTP_HOST, FTP_PORT (optional, 21), FTP_USERNAME and
FTP_PASSWORD for the FTP. The workflows pass the repository secrets. Nothing here prints a
credential or a whole API reply: the gameserver details reply carries the FTP password.

The game writes its logs into a working directory that the API's file server reads (Nitrado's
"noftp" mount, `game_specific.path` in the gameserver details) as a copy refreshed every few
minutes, with the running instance's logs under their final timestamped names from the first
second. The FTP tree is a second copy, brought up to date only when the instance stops and
missing altogether for the seconds the stop takes. So logs are read through the API, and the
running instance's admin log is a partial file that grows from one pull to the next: `logs pull`
downloads every ADM (and RPT) the local folder lacks or holds at a different size.
"""
import argparse
import ftplib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("NITRADO_API", "https://api.nitrado.net")
LOG_SUFFIXES = (".ADM", ".RPT")


def env(name):
    value = os.environ.get(name, "")
    if not value:
        sys.exit(f"{name} is not set")
    return value


# --- Nitrado API ----------------------------------------------------------------------------


def api(method, path, data=None):
    """One call; exits with the API's own message on any failure. Returns the parsed reply."""
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(
        API + path, data=body, method=method,
        headers={"Authorization": f"Bearer {env('NITRADO_SERVICE_TOKEN')}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            reply = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("message", "")
        except ValueError:
            detail = ""
        sys.exit(f"Nitrado API {method} {path}: HTTP {e.code} {detail}".rstrip())
    if reply.get("status") != "success":
        sys.exit(f"Nitrado API {method} {path}: {reply.get('status')} {reply.get('message', '')}".rstrip())
    return reply


def service_id():
    """The one gameserver on the account; anything else is a configuration error."""
    services = api("GET", "/services")["data"]["services"]
    gameservers = [s for s in services if s.get("type") == "gameserver"]
    if len(gameservers) != 1:
        found = ", ".join(f"{s.get('id')} {s.get('type')} {s.get('details', {}).get('game')}" for s in services)
        sys.exit(f"expected exactly one gameserver on the account, found: {found or 'nothing'}")
    return gameservers[0]["id"]


def log_folder(sid):
    """The game's log folder on the API's file server, from the gameserver details."""
    details = api("GET", f"/services/{sid}/gameservers")["data"]["gameserver"]
    path = (details.get("game_specific") or {}).get("path")
    if not path:
        sys.exit("the gameserver details carry no game_specific.path, so the log folder is unknown")
    return path.rstrip("/") + "/config"


def cmd_restart(args):
    reply = api("POST", f"/services/{service_id()}/gameservers/restart",
                {"message": args.note, "restart_message": args.player_message})
    print(f"restart requested: {reply.get('message', 'ok')}")


# --- logs, through the API's file server ----------------------------------------------------


def remote_logs(sid, folder):
    """{name: (bytes, modified epoch)} for every ADM and RPT file in the folder."""
    query = urllib.parse.quote(folder)
    entries = api("GET", f"/services/{sid}/gameservers/file_server/list?dir={query}")["data"]["entries"]
    return {e["name"]: (int(e["size"]), int(e["modified_at"]))
            for e in entries if e.get("name", "").upper().endswith(LOG_SUFFIXES)}


def download(sid, remote_path, target):
    """Fetch one file through the one-off URL the API hands out for it."""
    query = urllib.parse.quote(remote_path)
    url = api("GET", f"/services/{sid}/gameservers/file_server/download?file={query}")["data"]["token"]["url"]
    try:
        with urllib.request.urlopen(url, timeout=120) as r, open(target, "wb") as f:
            while chunk := r.read(1 << 16):
                f.write(chunk)
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"download of {remote_path.rsplit('/', 1)[-1]} failed: {e}")


def fmt_age(seconds):
    minutes = int(seconds) // 60
    if minutes < 120:
        return f"{minutes} min"
    if minutes < 48 * 60:
        return f"{minutes // 60} h"
    return f"{minutes // (24 * 60)} d"


def pull_logs(sid, folder, remote, suffix, into):
    """Download the files with this suffix that are missing locally or differ in size."""
    os.makedirs(into, exist_ok=True)
    pulled = []
    for name, (size, _) in sorted(remote.items()):
        if not name.upper().endswith(suffix):
            continue
        target = os.path.join(into, name)
        if os.path.exists(target) and os.path.getsize(target) == size:
            continue
        download(sid, f"{folder}/{name}", target)
        pulled.append(name)
        print(f"pulled {name} ({size} bytes)", flush=True)
    return pulled


def cmd_logs_list(args):
    sid = service_id()
    now = time.time()
    for name, (size, modified) in sorted(remote_logs(sid, log_folder(sid)).items()):
        print(f"{size:>10}  {fmt_age(now - modified):>7} old  {name}")


def cmd_logs_pull(args):
    sid = service_id()
    folder = log_folder(sid)
    remote = remote_logs(sid, folder)
    adms = {name: v for name, v in remote.items() if name.upper().endswith(".ADM")}
    if adms:
        name = max(adms)  # the names sort by start time, so this is the running instance's
        size, modified = adms[name]
        print(f"running instance's admin log: {name}, {size} bytes, copy {fmt_age(time.time() - modified)} old")
    pulled = pull_logs(sid, folder, remote, ".ADM", args.adm)
    if args.rpt:
        pulled += pull_logs(sid, folder, remote, ".RPT", args.rpt)
    print(f"{len(pulled)} file(s) pulled; the server holds {len(adms)} ADM and {len(remote) - len(adms)} RPT")


# --- FTP ------------------------------------------------------------------------------------


def ftp_connect():
    """A logged-in connection. Raises ftplib.all_errors."""
    ftp = ftplib.FTP()
    ftp.connect(env("FTP_HOST"), int(os.environ.get("FTP_PORT") or 21), timeout=60)
    ftp.login(env("FTP_USERNAME"), env("FTP_PASSWORD"))
    return ftp


def cmd_put(args):
    try:
        with ftp_connect() as ftp, open(args.local, "rb") as f:
            ftp.storbinary(f"STOR {args.remote}", f)
    except ftplib.all_errors as e:
        sys.exit(f"FTP {os.environ.get('FTP_HOST')}: {e}")  # replies never carry the password
    print(f"uploaded {args.local} -> {args.remote}")


# --- main -----------------------------------------------------------------------------------


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("restart", help="restart the game server through the Nitrado API")
    p.add_argument("--note", default="restart", help="line for Nitrado's restart.log")
    p.add_argument("--player-message", default="Restarting", help="shown to players before the restart")
    p.set_defaults(func=cmd_restart)

    logs = sub.add_parser("logs", help="the server's ADM and RPT files").add_subparsers(dest="action", required=True)
    p = logs.add_parser("list", help="print size, age of the copy and name, one file per line")
    p.set_defaults(func=cmd_logs_list)
    p = logs.add_parser("pull", help="download what the local folders lack or hold at another size")
    p.add_argument("--adm", required=True, help="folder for the admin logs")
    p.add_argument("--rpt", help="folder for the RPT logs (not pulled without it)")
    p.set_defaults(func=cmd_logs_pull)

    p = sub.add_parser("put", help="upload one file over FTP")
    p.add_argument("local")
    p.add_argument("remote", help="absolute path on the server")
    p.set_defaults(func=cmd_put)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
