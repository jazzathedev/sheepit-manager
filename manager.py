#!/usr/bin/env python3
"""SheepIt Manager: runs the official SheepIt client and exposes a small web UI.

Python standard library only. Listens on localhost; Caddy provides HTTPS.
"""

import collections
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import re
import secrets
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from http.cookies import CookieError, SimpleCookie

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("SHEEPIT_DATA", "/var/lib/sheepit-manager")
PORT = int(os.environ.get("SHEEPIT_LISTEN_PORT", "8377"))
JAVA = os.environ.get("SHEEPIT_JAVA", "java")
JAR_URL = "https://www.sheepit-renderfarm.com/media/applet/client-latest.php"
COOKIE = "__Host-sheepit"
SESSION_SECONDS = 30 * 24 * 3600
MIN_PASSWORD = 12

DEFAULT_CONFIG = {
    "login": "",
    "key": "",
    "cores": 0,
    "ram_mb": 0,
    "max_minutes": 0,
    "skip_large": False,
    "schedule": "",
    "hostname": "",
}

TIMESTAMP = r"[A-Z][a-z]{2} \d{2} \d{2}:\d{2}:\d{2} "
RE_SPLIT = re.compile(
    r"(?=ERROR: " + TIMESTAMP + r")|(?<!ERROR: )(?=" + TIMESTAMP + ")"
)
RE_LINE = re.compile(r"^(ERROR: )?" + TIMESTAMP + r"(.*)$")
RE_BAR = re.compile(r"^(.*?)\s+(\d+)% \[[^\]]*\](?:\s+ETA (.+))?$")
RE_DOWNLOAD = re.compile(r"^(Downloading .*?)\s+(\d+) ?%$")
RE_PROJECTS = re.compile(r"^@projects (\d+) (\d+)$")  # printed by shim/
RE_SCHEDULE = re.compile(
    r"^\d{1,2}:\d{2}-\d{1,2}:\d{2}(,\d{1,2}:\d{2}-\d{1,2}:\d{2})*$"
)
# Retrying cannot fix these, and hammering the server with a bad login is rude.
FATAL = ("Failed to authenticate", "is not supported", "Denoising is not supported")
SELF_TESTS = ("Can Blender be launched?", "Check computer strength.")
IDLE = ("No job available", "Waiting until", "Will try")


class UserError(Exception):
    pass


def path(name):
    return os.path.join(DATA_DIR, name)


def read_json(name, default):
    try:
        with open(path(name), encoding="utf-8") as f:
            return {**default, **json.load(f)}
    except (OSError, ValueError):
        return dict(default)


def write_json(name, value):
    tmp = path(name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path(name))


def client_launch_args(jar):
    """Put shim/ ahead of the client, but only if its Stats class matches the client's."""
    plain = ["-jar", jar]
    shim = os.path.join(APP_DIR, "shim")
    name = "com/sheepit/client/ui/Stats.class"
    try:
        with zipfile.ZipFile(jar) as z:
            theirs = z.read(name)
            manifest = z.read("META-INF/MANIFEST.MF").decode()
        with open(os.path.join(shim, name), "rb") as f:
            ours = f.read()
        main_class = re.search(r"^Main-Class: *(\S+)", manifest, re.M).group(1)
    except (OSError, KeyError, AttributeError, zipfile.BadZipFile):
        return plain

    def shape(data):
        return set(re.findall(rb"get[A-Z]\w+|\([A-Z]{2,}\)V", data))

    if shape(theirs) != shape(ours):
        return plain
    return ["-cp", shim + os.pathsep + jar, main_class]


def total_ram_mb():
    with open("/proc/meminfo") as f:
        return int(f.readline().split()[1]) // 1024


# --- SheepIt client -----------------------------------------------------------


class Client:
    """Supervises the java process. Every field is guarded by self.lock."""

    def __init__(self):
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.config = read_json("config.json", DEFAULT_CONFIG)
        self.saved = read_json(
            "state.json",
            {"desired": "stopped", "total_frames": 0, "total_points": 0, "history": []},
        )
        self.proc = None
        self.state = "stopped"
        self.restart_after = False
        self.running_config = None
        self.quitting = False
        self.version = ""
        self.error = ""
        self.retry_at = 0
        self.failures = 0
        self.log = collections.deque(maxlen=400)
        self.reset_session()

    def reset_session(self):
        self.project = ""
        self.phase = ""
        self.percent = None
        self.eta = ""
        self.render_started = 0
        self.last_duration = 0
        self.session_started = 0
        self.session_frames = 0
        self.session_points = 0
        self.remaining = None
        self.projects = None
        self.traffic = ""

    def save(self):
        write_json("state.json", self.saved)

    def note(self, text):
        self.log.append([int(time.time()), text])

    # Actions ------------------------------------------------------------------

    def action(self, name):
        handler = {
            "start": self.start,
            "pause": self.pause,
            "resume": self.resume,
            "stop": self.stop,
            "kill": self.kill,
            "cancel": self.cancel,
            "restart": self.restart,
            "block": self.block,
        }.get(name)
        if handler is None:
            raise UserError("Unknown action")
        with self.lock:
            handler()
            self.save()

    def need(self, *states):
        if self.state not in states:
            raise UserError("Not possible while the client is " + self.state)

    def start(self):
        self.need("stopped", "error", "retrying")
        if not self.config["login"] or not self.config["key"]:
            raise UserError("Enter your SheepIt username and render key first")
        self.saved["desired"] = "running"
        self.state = "starting"
        self.failures = 0
        self.error = ""
        self.wake.set()

    def pause(self):
        self.need("running")
        self.send("pause")
        self.saved["desired"] = "paused"
        self.state = "pausing"

    def resume(self):
        self.need("pausing", "paused")
        self.send("resume")
        self.saved["desired"] = "running"
        self.state = "running"

    def stop(self):
        """Finish the current frame, then exit."""
        self.need("running", "pausing", "paused")
        self.saved["desired"] = "stopped"
        # A paused or idle client never reaches the end of a frame, so just quit.
        if self.state == "paused" or self.phase.startswith(IDLE):
            self.quit_now()
        else:
            if self.state == "pausing":
                self.send("resume")
            self.send("stop")
            self.state = "stopping"

    def cancel(self):
        self.need("stopping")
        self.send("cancel")
        self.restart_after = False
        self.saved["desired"] = "running"
        self.state = "running"

    def restart(self):
        self.stop()
        self.saved["desired"] = "running"
        self.restart_after = True

    def kill(self):
        self.need("starting", "running", "pausing", "paused", "stopping", "retrying")
        self.saved["desired"] = "stopped"
        self.restart_after = False
        if self.proc:
            self.quit_now()
        else:
            self.state = "stopped"
            self.wake.set()

    def block(self):
        self.need("running", "pausing", "stopping")
        if not self.render_started:
            raise UserError("No project is rendering right now")
        self.send("block")

    def send(self, command):
        if not self.proc:
            raise UserError("The client is still starting, try again in a moment")
        try:
            self.proc.stdin.write(command.encode() + b"\n")
            self.proc.stdin.flush()
        except OSError:
            raise UserError("The client is not responding")

    def quit_now(self):
        proc = self.proc
        self.state = "stopping"
        try:
            self.send("quit")
        except UserError:
            pass
        timer = threading.Timer(15, self.kill_group, [proc])
        timer.daemon = True
        timer.start()

    @staticmethod
    def kill_group(proc):
        # The group outlives java if blender is still running, so always signal it.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def update_config(self, new):
        config = validate_config(new, self.config)
        with self.lock:
            self.config = config
            write_json("config.json", config)

    # Process ------------------------------------------------------------------

    def supervise(self):
        with self.lock:
            if self.saved["desired"] != "stopped" and self.config["key"]:
                self.state = "starting"
        while not self.quitting:
            with self.lock:
                state, retry_at = self.state, self.retry_at
            if state == "starting" or (state == "retrying" and time.time() >= retry_at):
                try:
                    self.run_once()
                except Exception as e:  # keep supervising whatever goes wrong
                    with self.lock:
                        self.proc = None
                        self.error = "Could not run the client: %s" % e
                        self.note("ERROR: " + self.error)
                        if self.saved["desired"] == "stopped":
                            self.state = "stopped"
                        else:
                            self.schedule_retry()
            else:
                self.wake.wait(1)
                self.wake.clear()

    def run_once(self):
        with self.lock:
            self.state = "starting"
            self.reset_session()
            self.phase = "Checking for client updates"
        self.update_jar()
        with self.lock:
            if self.state != "starting":  # stopped during the download
                return
            self.phase = "Starting"
            self.running_config = dict(self.config)
            command = self.command(self.running_config)
            env = dict(os.environ, LC_ALL="C.UTF-8", HOME=DATA_DIR)
            self.proc = proc = subprocess.Popen(
                command,
                cwd=DATA_DIR,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            self.session_started = time.time()
            self.note("Client %s started" % self.version)
            self.state = "running"
            if self.saved["desired"] == "paused":
                self.send("pause")
                self.state = "pausing"
        self.read_output(proc)
        code = proc.wait()
        self.kill_group(proc)
        with self.lock:
            self.on_exit(code)

    def on_exit(self, code):
        ran_for = time.time() - self.session_started
        self.proc = None
        self.running_config = None
        self.phase = self.project = self.eta = ""
        self.percent = None
        self.render_started = 0
        self.note("Client exited (code %s)" % code)
        if self.quitting:
            return
        if self.restart_after:
            self.restart_after = False
            self.state = "starting"
        elif self.saved["desired"] == "stopped":
            self.state = "stopped"
            self.error = ""
        elif any(text in self.error for text in FATAL):
            self.state = "error"
            self.saved["desired"] = "stopped"
        else:
            if ran_for > 900:
                self.failures = 0
            self.schedule_retry()
        self.save()

    def schedule_retry(self):
        delay = min(1800, 30 * 2 ** min(self.failures, 6))
        self.failures += 1
        self.retry_at = time.time() + delay
        self.state = "retrying"

    def command(self, config):
        cache = path("cache")
        os.makedirs(cache, mode=0o700, exist_ok=True)
        total = total_ram_mb()
        ram = config["ram_mb"] or max(512, total - max(1024, total // 8))
        props = {
            "login": config["login"],
            "password": config["key"],
            "cache-dir": cache,
            "compute-method": "CPU",
            "cores": config["cores"] or os.cpu_count(),
            "ram": "%dM" % ram,
            "ui": "text",
        }
        if config["max_minutes"]:
            props["rendertime"] = config["max_minutes"]
        if config["hostname"]:
            props["hostname"] = config["hostname"]
        # A file rather than arguments, so the key never shows up in `ps`.
        fd = os.open(path("client.conf"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for name, value in props.items():
                f.write("%s=%s\n" % (name, str(value).replace("\\", "\\\\")))
        command = [
            JAVA,
            "-Duser.language=en",
            *client_launch_args(path("client.jar")),
            "-config",
            path("client.conf"),
            "-logdir",
            path("logs"),
            "-ui",
            "text",
            "--headless",
            "--no-gpu",
            "--no-systray",
        ]
        os.makedirs(path("logs"), exist_ok=True)
        if config["skip_large"]:
            command.append("--disable-large-downloads")
        if config["schedule"]:
            command += ["-request-time", config["schedule"]]
        return command

    def update_jar(self):
        jar, info = path("client.jar"), read_json("client.json", {"file": ""})
        have = os.path.exists(jar)
        try:
            request = urllib.request.Request(
                JAR_URL, headers={"User-Agent": "sheepit-manager"}
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                match = re.search(
                    r'filename="?([\w.-]+)',
                    response.headers.get("Content-Disposition", ""),
                )
                name = match.group(1) if match else ""
                if not have or not name or name != info["file"]:
                    with open(jar + ".tmp", "wb") as f:
                        shutil.copyfileobj(response, f)
                    if not zipfile.is_zipfile(jar + ".tmp"):
                        raise OSError("downloaded client is not a valid jar")
                    os.replace(jar + ".tmp", jar)
                    info["file"] = name
                    write_json("client.json", info)
                    self.note("Downloaded " + (name or "client"))
        except OSError as e:
            if not have:
                raise
            self.note("Update check failed, using the existing client: %s" % e)
        self.version = re.sub(r"^sheepit-client-|\.jar$", "", info["file"])

    def read_output(self, proc):
        """Progress bars use \\r with no newline, so flush whenever output goes quiet."""
        fd, pending = proc.stdout.fileno(), b""
        while True:
            ready = select.select([fd], [], [], 0.5)[0]
            if ready:
                data = os.read(fd, 65536)
                if not data:
                    break
                pending += data
                cut = max(pending.rfind(b"\n"), pending.rfind(b"\r")) + 1
                chunk, pending = pending[:cut], pending[cut:]
            else:
                chunk, pending = pending, b""
            self.handle_output(chunk)
        self.handle_output(pending)

    def handle_output(self, data):
        with self.lock:
            for raw in re.split(r"[\r\n]+", data.decode("utf-8", "replace")):
                for part in RE_SPLIT.split(raw):
                    if part.strip():
                        try:
                            self.handle_line(part.strip())
                        except ValueError:
                            pass

    def handle_line(self, line):
        match = RE_PROJECTS.match(line)
        if match:
            self.projects = {
                "renderable": int(match.group(1)),
                "all": int(match.group(2)),
            }
            return
        match = RE_LINE.match(line)
        if not match:
            self.note(line[:500])
            return
        failed, text = bool(match.group(1)), match.group(2).strip()
        if failed:
            self.error = text
            self.note("ERROR: " + text)
            return
        bar = RE_BAR.match(text) or RE_DOWNLOAD.match(text)
        if bar:
            self.phase, self.percent = bar.group(1), int(bar.group(2))
            self.eta = (bar.group(3) or "") if bar.re is RE_BAR else ""
            return
        if text.startswith("Session downloads:"):
            self.traffic = text
            return
        if text in ("Rendering", "Compute method:", "Rendering done", "Downloading"):
            return
        self.note(text[:500])
        if text.startswith("Compute method:"):
            self.render_started = time.time()
            self.phase, self.percent = "Rendering", 0
        elif text.startswith("Rendering project "):
            self.project = text[len("Rendering project ") :].strip('"')
            self.phase = "Preparing"
            self.error = ""
        elif text.startswith("Points earned:"):
            points = int(text.split(":")[1])
            self.saved["total_points"] += max(0, points - self.session_points)
            self.session_points = points
            self.save()
        elif text.startswith("Frames remaining:"):
            self.remaining = int(text.split(":")[1])
        elif text.startswith("Render time:"):
            if self.render_started:
                self.last_duration = int(time.time() - self.render_started)
            self.render_started = 0
        elif text.startswith(("Frames rendered:", "Queued uploads:")):
            pass
        else:
            self.phase, self.percent, self.eta = text, None, ""
            if text.startswith(("Uploading frame (", "Queuing frame")):
                self.frame_done()
            elif text == "Client paused":
                self.project = ""
                if self.state == "pausing":
                    self.state = "paused"
            elif text == "Requesting Job" or text.startswith(IDLE):
                self.project = ""
                self.render_started = 0

    def frame_done(self):
        if self.project in SELF_TESTS:
            return
        self.session_frames += 1
        self.saved["total_frames"] += 1
        self.saved["history"] = (
            [
                {
                    "project": self.project,
                    "seconds": self.last_duration,
                    "at": int(time.time()),
                }
            ]
            + self.saved["history"]
        )[:30]
        self.save()

    def shutdown(self):
        with self.lock:
            self.quitting = True
            proc = self.proc
            if proc:
                try:
                    self.send("quit")
                except UserError:
                    pass
        if proc:
            try:
                proc.wait(12)
            except subprocess.TimeoutExpired:
                pass
            self.kill_group(proc)

    def status(self):
        with self.lock:
            now = time.time()
            config = {k: v for k, v in self.config.items() if k != "key"}
            config["has_key"] = bool(self.config["key"])
            return {
                "state": self.state,
                "project": self.project,
                "phase": self.phase,
                "percent": self.percent,
                "eta": self.eta,
                "error": self.error,
                "rendering_for": (
                    int(now - self.render_started) if self.render_started else None
                ),
                "retry_in": (
                    max(0, int(self.retry_at - now))
                    if self.state == "retrying"
                    else None
                ),
                "session": {
                    "seconds": int(now - self.session_started) if self.proc else 0,
                    "frames": self.session_frames,
                    "points": self.session_points,
                    "traffic": self.traffic,
                },
                "total": {
                    "frames": self.saved["total_frames"],
                    "points": self.saved["total_points"],
                },
                "remaining": self.remaining,
                "projects": self.projects,
                "history": self.saved["history"],
                "version": self.version,
                "config": config,
                "restart_needed": bool(
                    self.running_config and self.running_config != self.config
                ),
                "system": SYSTEM.snapshot(),
            }


def validate_config(new, old):
    config = dict(old)
    if not isinstance(new, dict):
        raise UserError("Invalid settings")
    for name, limit in (
        ("login", 100),
        ("key", 200),
        ("schedule", 200),
        ("hostname", 63),
    ):
        if name in new:
            value = str(new[name]).strip()
            if len(value) > limit or not value.isprintable():
                raise UserError("Invalid value for " + name)
            if name == "key" and not value:
                continue  # blank means keep the saved key
            config[name] = value
    if (
        config["login"] != old["login"]
        and old["key"]
        and not str(new.get("key", "")).strip()
    ):
        raise UserError("Enter the render key for the new username")
    if config["schedule"] and not RE_SCHEDULE.match(config["schedule"]):
        raise UserError("Schedule must look like 22:00-06:00")
    for name, limit in (
        ("cores", os.cpu_count()),
        ("ram_mb", total_ram_mb()),
        ("max_minutes", 10000),
    ):
        if name in new:
            try:
                value = int(new[name] or 0)
            except (TypeError, ValueError):
                raise UserError("Invalid number for " + name)
            if not 0 <= value <= limit:
                raise UserError("%s must be between 0 and %d" % (name, limit))
            config[name] = value
    if "skip_large" in new:
        config["skip_large"] = bool(new["skip_large"])
    return config


class System:
    def __init__(self):
        self.cpu = 0
        self.last = (0, 0)
        self.name = os.uname().nodename

    def sample(self):
        while True:
            with open("/proc/stat") as f:
                values = [int(v) for v in f.readline().split()[1:9]]
            total, idle = sum(values), values[3] + values[4]
            if total > self.last[0]:
                self.cpu = round(
                    100 * (1 - (idle - self.last[1]) / (total - self.last[0]))
                )
            self.last = (total, idle)
            time.sleep(2)

    def snapshot(self):
        with open("/proc/meminfo") as f:
            memory = {line.split(":")[0]: int(line.split()[1]) // 1024 for line in f}
        disk = shutil.disk_usage(DATA_DIR)
        return {
            "name": self.name,
            "cpu": self.cpu,
            "cores": os.cpu_count(),
            "ram_total": memory["MemTotal"],
            "ram_used": memory["MemTotal"] - memory["MemAvailable"],
            "disk_total": disk.total >> 20,
            "disk_used": disk.used >> 20,
            "clock": time.strftime("%H:%M %Z"),
        }


# --- Authentication -----------------------------------------------------------


def hash_password(password, salt):
    return hashlib.scrypt(
        password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1
    ).hex()


def set_password(password):
    if not MIN_PASSWORD <= len(password) <= 200:
        raise UserError("Password must be at least %d characters" % MIN_PASSWORD)
    salt = secrets.token_hex(16)
    write_json("auth.json", {"salt": salt, "hash": hash_password(password, salt)})


class Auth:
    MAX_FAILURES, WINDOW = 10, 900

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.failures = {}

    def verify(self, password, address):
        with self.lock:  # also serialises scrypt, capping the memory guesses can use
            now = time.time()
            self.failures = {
                a: recent
                for a, times in self.failures.items()
                if (recent := [t for t in times if t > now - self.WINDOW])
            }
            if len(self.failures.get(address, [])) >= self.MAX_FAILURES:
                raise UserError("Too many attempts, try again in 15 minutes")
            auth = read_json("auth.json", {"salt": "", "hash": ""})
            good = (
                auth["hash"]
                and len(password) <= 200
                and hmac.compare_digest(
                    hash_password(password, auth["salt"]), auth["hash"]
                )
            )
            if not good:
                self.failures.setdefault(address, []).append(now)
                raise UserError("Wrong password")
            self.failures.pop(address, None)
            self.sessions = {k: v for k, v in self.sessions.items() if v[0] > now}
            token = secrets.token_urlsafe(32)
            self.sessions[token] = (now + SESSION_SECONDS, auth["hash"])
            return token

    def valid(self, token):
        with self.lock:
            session = self.sessions.get(token)
        # Tied to the password hash, so changing the password signs everyone out.
        return bool(
            session
            and session[0] > time.time()
            and session[1] == read_json("auth.json", {"hash": ""})["hash"]
        )

    def drop(self, token):
        with self.lock:
            self.sessions.pop(token, None)


# --- Web server ---------------------------------------------------------------

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 30
    server_version = "sheepit-manager"
    sys_version = ""

    def log_message(self, *args):
        pass

    def reply(self, status, body, kind="application/json", cookie=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'",
        )
        if cookie is not None:
            self.send_header(
                "Set-Cookie",
                "%s=%s; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=%d"
                % (COOKIE, cookie, SESSION_SECONDS if cookie else 0),
            )
        self.end_headers()
        self.wfile.write(data)

    def token(self):
        try:
            morsel = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
        except CookieError:
            return ""
        return morsel.value if morsel else ""

    def address(self):
        # Caddy overwrites this header, so the last entry can be trusted.
        text = (
            self.headers.get("X-Forwarded-For", self.client_address[0])
            .split(",")[-1]
            .strip()
        )
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            return text
        return (
            str(ipaddress.ip_network((ip, 64), strict=False))
            if ip.version == 6
            else text
        )

    def do_GET(self):
        if self.path in STATIC:
            name, kind = STATIC[self.path]
            with open(os.path.join(APP_DIR, "web", name), "rb") as f:
                self.reply(200, f.read(), kind)
        elif not AUTH.valid(self.token()):
            self.reply(401, {"error": "Not signed in"})
        elif self.path == "/api/status":
            self.reply(200, CLIENT.status())
        elif self.path == "/api/log":
            with CLIENT.lock:
                lines = list(CLIENT.log)
            self.reply(200, {"lines": lines})
        else:
            self.reply(404, {"error": "Not found"})

    def do_POST(self):
        try:
            # Other sites cannot send this content type without a CORS preflight.
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise UserError("Expected JSON")
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 16384:
                raise UserError("Request too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise UserError("Expected an object")
            self.route_post(body)
        except UserError as e:
            self.reply(400, {"error": str(e)})
        except ValueError:
            self.reply(400, {"error": "Invalid request"})

    def route_post(self, body):
        if self.path == "/api/login":
            token = AUTH.verify(str(body.get("password", "")), self.address())
            return self.reply(200, {"ok": True}, cookie=token)
        if not AUTH.valid(self.token()):
            return self.reply(401, {"error": "Not signed in"})
        if self.path == "/api/logout":
            AUTH.drop(self.token())
            return self.reply(200, {"ok": True}, cookie="")
        if self.path == "/api/action":
            CLIENT.action(str(body.get("action", "")))
        elif self.path == "/api/settings":
            CLIENT.update_config(body)
        elif self.path == "/api/password":
            AUTH.verify(str(body.get("current", "")), self.address())
            set_password(str(body.get("new", "")))
            return self.reply(
                200, {"ok": True}, cookie=AUTH.verify(str(body["new"]), self.address())
            )
        else:
            return self.reply(404, {"error": "Not found"})
        self.reply(200, CLIENT.status())


def main():
    if sys.argv[1:] == ["set-password"]:
        try:
            set_password(sys.stdin.readline().rstrip("\n"))
        except UserError as e:
            sys.exit(str(e))
        return

    global CLIENT, AUTH, SYSTEM
    SYSTEM, AUTH, CLIENT = System(), Auth(), Client()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    for target in (SYSTEM.sample, CLIENT.supervise, server.serve_forever):
        threading.Thread(target=target, daemon=True).start()
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    while not stop.wait(3600):
        pass
    CLIENT.shutdown()


if __name__ == "__main__":
    main()
