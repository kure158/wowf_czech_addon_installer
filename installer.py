import base64
import ctypes
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

PROFILE = "https://www.curseforge.com/members/fejac/projects"
PROJECTS = {
    **{f"wowf-cz-voicepack-{i}": (f"Český dabing {i}", "WowfCZ" if i == 1 else f"WowfCZ_Dabing_{i}") for i in range(1, 8)},
    **{f"wowf-cz-chronicle-{'part-' if i > 3 else ''}{i}": (f"Kronika {i}", "WowfCZ_Kronika" + (f"_{i}" if i > 1 else "")) for i in range(1, 6)},
    "wowf-cz-bestiary": ("Bestiář", "WowfCZ_Bestiar"),
}
WIDGET_IDS = {
    "wowf-cz-voicepack-6": 1750356,
    "wowf-cz-chronicle-1": 1747837,
    "wowf-cz-chronicle-2": 1747838,
    "wowf-cz-chronicle-3": 1748510,
}
RECEIPT = ".wowf-installer.json"
BUFFER = 1024 * 1024
TOKEN = secrets.token_urlsafe(32)
STATE = {"phase": "idle", "message": "", "rows": [], "progress": 0}
TARGET = None
LOCK = threading.Lock()
TRANSFER = threading.Condition()


class Cancelled(Exception):
    pass


def checkpoint():
    with TRANSFER:
        TRANSFER.wait_for(lambda: not STATE.get("paused") or STATE.get("cancel_requested"))
        if STATE.get("cancel_requested"):
            raise Cancelled


def settings_path():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WoWF-Installer" / "settings.json"


def remembered_path():
    try:
        return json.loads(settings_path().read_text(encoding="utf-8")).get("path", "")
    except (OSError, ValueError):
        return ""


def remember_path(raw):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as pending:
        json.dump({"path": raw}, pending, ensure_ascii=False)
    try:
        Path(pending.name).replace(path)
    finally:
        Path(pending.name).unlink(missing_ok=True)


def fetch(url, headers=None):
    return urlopen(Request(url, headers={"User-Agent": "WoWF-Local-Installer/1.0", **(headers or {})}), timeout=30)


def downloads_folder():
    folder_id = (ctypes.c_ubyte * 16).from_buffer_copy(
        uuid.UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le
    )
    result = ctypes.c_wchar_p()
    status = ctypes.windll.shell32.SHGetKnownFolderPath(
        ctypes.byref(folder_id), 0x4000, None, ctypes.byref(result)
    )
    if status:
        raise OSError("Windows nevrátil cestu ke složce Stažené soubory.")
    try:
        return Path(result.value)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(result, ctypes.c_void_p))


def pick_folder():
    script = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -ReferencedAssemblies System.Windows.Forms @'
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;
public static class FolderWindow {
    private delegate bool EnumWindow(IntPtr window, IntPtr data);
    [DllImport("user32.dll")]
    private static extern bool EnumThreadWindows(uint thread, EnumWindow callback, IntPtr data);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetClassName(IntPtr window, StringBuilder name, int capacity);
    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")]
    private static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, IntPtr process);
    [DllImport("user32.dll")]
    private static extern bool AttachThreadInput(uint first, uint second, bool attach);
    [DllImport("kernel32.dll")]
    private static extern uint GetCurrentThreadId();

    public static string Pick(string description) {
        using (var dialog = new FolderBrowserDialog())
        using (var timer = new Timer()) {
            dialog.Description = description;
            timer.Interval = 50;
            timer.Tick += (sender, args) => {
                uint current = GetCurrentThreadId();
                EnumThreadWindows(current, (window, data) => {
                    var name = new StringBuilder(32);
                    GetClassName(window, name, name.Capacity);
                    if (name.ToString() != "#32770" || !IsWindowVisible(window)) return true;

                    uint foreground = GetWindowThreadProcessId(GetForegroundWindow(), IntPtr.Zero);
                    bool attached = foreground != 0 && foreground != current && AttachThreadInput(current, foreground, true);
                    try {
                        // HWND_TOPMOST, SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
                        SetWindowPos(window, new IntPtr(-1), 0, 0, 0, 0, 0x43);
                        SetForegroundWindow(window);
                    } finally {
                        if (attached) AttachThreadInput(current, foreground, false);
                    }
                    timer.Stop();
                    return false;
                }, IntPtr.Zero);
            };
            timer.Start();
            return dialog.ShowDialog() == DialogResult.OK ? dialog.SelectedPath : "";
        }
    }
}
'@
[System.Windows.Forms.Application]::EnableVisualStyles()
[FolderWindow]::Pick('Vyber složku WoW Forever nebo přímo Interface\AddOns')
"""
    encoded = base64.b64encode(("[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + script).encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-EncodedCommand", encoded],
        capture_output=True, encoding="utf-8", check=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return result.stdout.strip()


def addon_folder(raw):
    target = Path(raw).expanduser()
    if not target.is_absolute() or not target.is_dir():
        raise ValueError("Vyber existující složku s absolutní cestou.")
    target = target.resolve()
    if (target / "_forever_").is_dir():
        return target / "_forever_" / "Interface" / "AddOns"
    if target.name.lower() == "_forever_":
        return target / "Interface" / "AddOns"
    if target.name.lower() == "interface":
        return target / "AddOns"
    return target


def read_receipt(target):
    path = target / RECEIPT
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def toc_versions(root, paths):
    versions = {}
    for path in sorted(paths, key=str.casefold):
        toc = root / path
        if toc.is_file():
            lines = toc.read_text(encoding="utf-8-sig", errors="replace")
            version = re.search(r"^##[ \t]*Version:[ \t]*([^\r\n]+)", lines, re.M | re.I)
            versions[path] = version[1].strip() if version else ""
    return versions


def format_versions(versions):
    values = list(dict.fromkeys(version for version in versions.values() if version))
    return ", ".join(values) or ("Verze v .toc chybí" if versions else "Soubor .toc nenalezen")


def local_version(target, record, folder, archive_name):
    if record:
        inventory = record["files"]
        versions = toc_versions(target, [name for name in inventory if name.lower().endswith(".toc")])
        label = f"{format_versions(versions)} · #{record['id']}"
        complete = inventory and all((target / name).is_file() and (target / name).stat().st_size == size
                                     for name, size in inventory.items())
        if not complete or ("toc" in record and record["toc"] != versions):
            return f"{label} · změněná nebo neúplná instalace", None
        return label, record["id"]

    for name in dict.fromkeys((folder, Path(archive_name).stem)):
        if not name:
            continue
        root = target / name
        if not root.is_dir():
            continue
        versions = toc_versions(target, [toc.relative_to(target).as_posix() for toc in root.glob("*.toc")])
        return f"{format_versions(versions)} · ruční instalace", None
    return "Nenalezeno", None


def catalog():
    projects = dict(PROJECTS)
    try:
        with fetch(PROFILE) as response:
            slugs = re.findall(r'/wow/addons/([a-z0-9-]+)', response.read().decode("utf-8"))
        for slug in slugs:
            if slug.startswith("wowf-cz-"):
                projects.setdefault(slug, (slug, ""))
    except OSError:
        pass
    return projects


def latest_file(slug):
    project = WIDGET_IDS.get(slug, f"wow/addons/{slug}")
    with fetch(f"https://api.cfwidget.com/{project}") as response:
        meta = json.load(response)
    files = [
        file for file in meta["files"]
        if file["type"] == "release" and file["name"].lower().endswith(".zip")
        and any(str(version).lower() == "forever" or re.fullmatch(r"1\.60\.\d+", str(version))
                for version in [file["version"], *file["versions"]])
    ]
    if not files:
        raise ValueError("Pro WoW Forever nebyl nalezen stabilní ZIP.")
    return max(files, key=lambda file: (file["uploaded_at"], file["id"]))


def scan(target):
    global TARGET
    TARGET = target
    receipt = read_receipt(target)
    rows = []
    projects = catalog()
    for index, (slug, (label, folder)) in enumerate(projects.items(), 1):
        STATE.update(message=f"Kontroluji {index}/{len(projects)} · {label}", progress=(index - 1) / len(projects))
        row = dict(slug=slug, label=label)
        try:
            file = latest_file(slug)
            installed, installed_id = local_version(target, receipt.get(slug), folder, file["name"])
            action = "Stáhnout"
            if installed_id == file["id"]:
                action = "Aktuální"
            elif installed_id and installed_id > file["id"]:
                action = "Novější nainstalovaná verze"
            elif installed != "Nenalezeno":
                action = "Aktualizovat / opravit"
            row.update(file=file, installed=installed, action=action, pending=action in {"Stáhnout", "Aktualizovat / opravit"})
        except (OSError, ValueError, KeyError) as error:
            row.update(installed="—", action=f"Kontrola selhala: {error}", pending=False)
        rows.append(row)
        STATE["rows"] = list(rows)
    STATE.update(phase="ready", message="Kontrola dokončena. Prohlédni souhrn a potvrď instalaci.", progress=1)


def download(file, folder, report):
    name = file["name"]
    if not re.fullmatch(r"[\w .()+-]+\.zip", name, re.I):
        raise ValueError("Neplatný název archivu.")
    file_id = int(file["id"])
    path = f"{file_id // 1000}/{file_id % 1000}/{quote(name)}"
    url = f"https://mediafilez.forgecdn.net/files/{path}"
    archive = folder / name
    partial = archive.with_suffix(".zip.part")
    size = int(file["filesize"])
    if shutil.disk_usage(folder).free < size:
        raise OSError("Ve Stažených souborech není dost místa pro ZIP.")
    try:
        received = 0
        with partial.open("xb") as output:
            while received < size:
                checkpoint()
                headers = {"Range": f"bytes={received}-"} if received else {}
                with fetch(url, headers) as response:
                    if received and response.status == 200:
                        output.seek(0)
                        output.truncate()
                        received = 0
                        report("Stahuji", received, size)
                    elif received:
                        expected = f"bytes {received}-{size - 1}/{size}"
                        if response.status != 206 or response.headers.get("Content-Range") != expected:
                            raise OSError("Server vrátil neplatnou odpověď při pokračování stahování.")
                    while received < size and not (STATE.get("paused") or STATE.get("cancel_requested")):
                        chunk = response.read(BUFFER)
                        if not chunk:
                            raise OSError(f"Staženo {received} B, očekáváno {size} B.")
                        output.write(chunk)
                        received += len(chunk)
                        report("Stahuji", received, size)
        checkpoint()
        if received != size:
            raise OSError(f"Staženo {received} B, očekáváno {size} B.")
        partial.replace(archive)
        return archive
    finally:
        partial.unlink(missing_ok=True)


def safe_path(root, relative):
    parts = relative.split("/")
    reserved = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)
    path = root
    for part in parts:
        if (not part or part in {".", ".."} or part.endswith((".", " "))
                or re.search(r'[<>:"\\|?*\x00-\x1f]', part) or reserved.match(part)):
            raise ValueError(f"Nepovolená cesta v ZIP: {relative}")
        path /= part
        try:
            if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(f"Cesta vede přes odkaz: {path}")
        except FileNotFoundError:
            pass
    return path


def install(archive, target, stage, receipt, row, report):
    extracted = stage / "new"
    backup = stage / "backup"
    inventory = {}
    seen = set()
    with zipfile.ZipFile(archive) as source:
        entries = [entry for entry in source.infolist() if not entry.is_dir()]
        total = sum(entry.file_size for entry in entries)
        if not entries or shutil.disk_usage(target).free < total:
            raise OSError("ZIP je prázdný nebo v cíli chybí místo pro rozbalení.")
        done = 0
        for entry in entries:
            checkpoint()
            name = entry.filename
            if ("/" not in name or not name.lower().startswith("wowfcz")
                    or name.casefold() in seen or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError(f"Neočekávaná položka v ZIP: {name}")
            seen.add(name.casefold())
            destination = safe_path(extracted, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with source.open(entry) as data, destination.open("xb") as output:
                while chunk := data.read(BUFFER):
                    checkpoint()
                    output.write(chunk)
                    done += len(chunk)
                    report("Rozbaluji", done, total)
            inventory[name] = entry.file_size

    versions = toc_versions(extracted, [name for name in inventory if name.lower().endswith(".toc")])
    changed = []
    try:
        for index, name in enumerate(inventory, 1):
            checkpoint()
            destination = safe_path(target, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            saved = None
            if destination.exists():
                if not destination.is_file():
                    raise OSError(f"V cíli je složka místo souboru: {destination}")
                saved = backup / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                destination.replace(saved)
            changed.append((destination, saved))
            (extracted / name).replace(destination)
            report("Instaluji", index, len(inventory))
        checkpoint()
        next_receipt = {**receipt, row["slug"]: {"id": row["file"]["id"], "files": inventory, "toc": versions}}
        pending = stage / "receipt.json"
        pending.write_text(json.dumps(next_receipt, ensure_ascii=False), encoding="utf-8")
        pending.replace(target / RECEIPT)
        receipt.update(next_receipt)
    except Exception:
        for destination, saved in reversed(changed):
            if saved:
                saved.replace(destination)
            else:
                destination.unlink(missing_ok=True)
        raise
    return format_versions(versions)


def install_queue(target, rows, keep):
    downloads = downloads_folder() / "WoWF-Installer"
    downloads.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    receipt = read_receipt(target)
    for index, row in enumerate(rows, 1):
        last_update = 0
        last_phase = None

        def report(phase, done, total):
            nonlocal last_update, last_phase
            now = time.monotonic()
            if phase != last_phase or done == total or now - last_update >= 0.12:
                last_update, last_phase = now, phase
                STATE.update(message=f"{index}/{len(rows)} · {phase} · {row['label']}", step=phase,
                             progress=done / max(total, 1), units="soubory" if phase == "Instaluji" else "bytes",
                             processed=done, total=total)

        with tempfile.TemporaryDirectory(prefix=".wowf-work-", dir=target) as work:
            with tempfile.TemporaryDirectory(prefix="balik-", dir=downloads) as cache:
                report("Připravuji", 0, row["file"]["filesize"])
                archive = download(row["file"], Path(cache), report)
                version = install(archive, target, Path(work), receipt, row, report)
                if keep:
                    archive.replace(downloads / f"{row['file']['id']}-{archive.name}")
        row.update(installed=f"{version} · #{row['file']['id']}", downloaded_version=version,
                   action="Nainstalováno", pending=False)
        checkpoint()
    STATE.update(phase="done", message="Instalace dokončena. Pokud hra běží, úplně ji restartuj.", progress=1)


def run(job, *args):
    try:
        job(*args)
    except Cancelled:
        STATE.update(phase="cancelled", paused=False, cancel_requested=False,
                     message="Fronta zrušena. Dokončené balíčky zůstaly nainstalované.")
    except Exception as error:
        STATE.update(phase="error", message=f"Operace se zastavila: {error}")


class Handler(BaseHTTPRequestHandler):
    def send(self, data, status=200, mime="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def valid_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if not self.valid_host():
            self.send({}, 403)
        elif self.path == "/":
            page = Path(__file__).with_name("index.html").read_bytes().replace(b"__TOKEN__", TOKEN.encode())
            self.send(page, mime="text/html; charset=utf-8")
        elif self.path == "/state":
            self.send({**STATE, "saved_path": remembered_path()})
        else:
            self.send({}, 404)

    def do_POST(self):
        if not self.valid_host() or not hmac.compare_digest(self.headers.get("X-Local-Token", ""), TOKEN):
            self.send({"error": "Neplatný požadavek."}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length < 16384:
                raise ValueError("Neplatná délka požadavku.")
            data = json.loads(self.rfile.read(length))
            with LOCK:
                if self.path in {"/pause", "/resume", "/cancel"} and STATE["phase"] == "installing":
                    with TRANSFER:
                        if self.path == "/cancel":
                            STATE.update(cancel_requested=True, paused=False)
                        elif not STATE.get("cancel_requested"):
                            STATE["paused"] = self.path == "/pause"
                        TRANSFER.notify_all()
                    self.send({"ok": True})
                    return
                if STATE["phase"] in {"scanning", "installing"}:
                    raise ValueError("Probíhá jiná operace.")
                if self.path == "/pick":
                    self.send({"path": pick_folder()})
                    return
                if self.path == "/scan":
                    target = addon_folder(data["path"])
                    remember_path(data["path"])
                    STATE.update(phase="scanning", rows=[], message="Načítám seznam projektů…",
                                 target=str(target), progress=0, total=0)
                    job, args = scan, (target,)
                elif self.path == "/install" and STATE["phase"] == "ready":
                    selection = set(data["selection"])
                    rows = [row for row in STATE["rows"] if row.get("file") and row["slug"] in selection]
                    if not rows:
                        raise ValueError("Žádné balíčky k instalaci.")
                    STATE.update(phase="installing", message="Připravuji instalaci…", progress=0, total=0,
                                 paused=False, cancel_requested=False, step="")
                    job, args = install_queue, (TARGET, rows, data.get("keep") is True)
                else:
                    raise ValueError("Nejprve dokonči kontrolu.")
                threading.Thread(target=run, args=(job, *args), daemon=True).start()
            self.send({"ok": True})
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            self.send({"error": str(error)}, 400)

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"WoWF Installer: {url}", flush=True)
        webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
