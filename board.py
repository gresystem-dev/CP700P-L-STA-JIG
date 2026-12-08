"""CP700P-L Standalone factory jig - the board side (out_doc/030 §3).

Serial protocol of the firmware's factory mode (idf/main/factory_mode.cpp):
  - entry: the line "FACTORY CP700PL" (any time without a serial number, else within 10 s of boot)
  - answers: lines "#F OK ..." / "#F NG ...", mixed into the normal log
  - arguments: space separated; a space, '%' or a non-ASCII byte inside one is sent as %XX
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse

import serial  # pyserial
from serial.tools import list_ports

WINDOWS = sys.platform == "win32"
ENTRY = "FACTORY CP700PL"
BAUD = 115200


def ports():
    """USB serial ports, CH9102 (the board cable) first."""
    # Linux lists every legacy UART (/dev/ttyS0..31, hwid "n/a") too: only ports with a USB id.
    found = [p for p in list_ports.comports() if p.vid is not None]
    found.sort(key=lambda p: (0 if "1a86" in (p.hwid or "").lower() else 1, p.device))
    return [p.device for p in found]


def port_users(port):
    """Other processes that hold `port` open, as ["pid 123 serlog.py (endurance test)", ...].

    Linux lets two programs open one tty; esptool then loses bytes to the other reader and fails
    with "multiple access on port?" (2026-10-28: the endurance tool's serlog kept /dev/ttyACM0).
    Windows refuses the second open by itself, so this looks only at /proc. Processes of other
    users are not visible without root - the jig and the endurance tool run as the same user."""
    if not os.path.isdir("/proc"):
        return []
    try:
        target = os.path.realpath(port)
    except OSError:
        return []
    users = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == os.getpid():
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            held = any(os.path.realpath(os.path.join(fd_dir, fd)) == target for fd in os.listdir(fd_dir))
        except OSError:  # gone, or not ours
            continue
        if not held:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            argv = []
        name = next((os.path.basename(a) for a in argv if a.endswith(".py")), os.path.basename(argv[0]) if argv else "?")
        what = " (내구 시험)" if any("endurance" in a for a in argv) or name == "serlog.py" else ""
        users.append(f"pid {pid} {name}{what}")
    return users


def check_port_free(port):
    users = port_users(port)
    if users:
        raise JigError(f"{port} 를 다른 프로그램이 쓰고 있습니다: {', '.join(users)}. "
                       "내구 시험이면 내구 시험 도구에서 [중지] 후 다시 하세요.")


def encode(arg):
    return urllib.parse.quote(str(arg), safe="")


def parse_kv(text):
    """'INFO ver=1.1.1 serial=600010 ...' -> {'ver': '1.1.1', 'serial': '600010', ...}"""
    return dict(m.groups() for m in re.finditer(r"(\w+)=(\S*)", text))


class JigError(Exception):
    pass


class Cancelled(JigError):
    """cmd(cancel=...) gave up waiting at the operator's stop."""


class Board:
    """One board on one serial port. Every log line goes to `log(line)`."""

    def __init__(self, port, log):
        self.port = port
        self.log = log
        self.ser = None
        self.lines = []
        self.times = []   # time.monotonic() at which each of `lines` arrived
        self.cv = threading.Condition()
        self.reader = None
        self.stop = False

    # ---- port ---------------------------------------------------------------------------------
    def open(self):
        check_port_free(self.port)
        s = serial.Serial()
        s.port = self.port
        s.baudrate = BAUD
        s.timeout = 0.1
        s.dtr = False  # the auto-reset circuit stays idle (scripts/serlog.py)
        s.rts = False
        try:
            s.open()
        except serial.SerialException as e:   # Windows: one program per port
            raise JigError(f"{self.port} 를 열지 못함 — 케이블을 확인하고, 포트를 쓰는 다른 프로그램을 닫으세요 ({e})")
        self.ser = s
        self.stop = False
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def close(self):
        self.stop = True
        if self.reader:
            self.reader.join(1)
        if self.ser:
            self.ser.close()
        self.ser = None

    def _read(self):
        buf = b""
        while not self.stop:
            try:
                chunk = self.ser.read(256)
            except (serial.SerialException, OSError) as e:
                self.log(f"[jig] serial read error: {e}")
                return
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", "replace").rstrip("\r")
                line = re.sub(r"\x1b\[[0-9;]*m", "", line)  # ESP_LOG colours
                self.log(line)
                with self.cv:
                    self.lines.append(line)
                    self.times.append(time.monotonic())
                    self.cv.notify_all()

    def reset(self):
        """Hard reset into the application (EN pulse through RTS, IO0 high through DTR)."""
        with self.cv:
            self.lines.clear()
            self.times.clear()
        self.ser.dtr = False
        # Windows' own driver (usbser.sys) sends an RTS change only with the next DTR one: setting
        # DTR to the same value again pushes it out (esptool does the same). Harmless elsewhere.
        self.ser.rts = True
        self.ser.dtr = False
        time.sleep(0.12)
        self.ser.rts = False
        self.ser.dtr = False

    def send(self, line):
        self.ser.write((line + "\r\n").encode())

    def wait_line(self, pred, timeout):
        """First line (seen after the call) for which pred(line) is true, else None."""
        end = time.time() + timeout
        with self.cv:
            start = len(self.lines)
            while True:
                for line in self.lines[start:]:
                    if pred(line):
                        return line
                start = len(self.lines)
                left = end - time.time()
                if left <= 0:
                    return None
                self.cv.wait(left)

    # ---- factory mode -------------------------------------------------------------------------
    def enter_factory(self, reset=True, send_s=9, timeout=30):
        """Reset (optional), send the entry line for send_s (with a serial number set the firmware
        takes it only in the first 10 s after boot) and wait for the answer, which comes once the
        whole system is up (~14 s after boot)."""
        if reset:
            self.reset()
        start = time.time()
        is_ans = lambda l: re.search(r"#F (OK|NG) FACTORY", l)
        while time.time() - start < timeout:
            if time.time() - start < send_s:
                self.send(ENTRY)
            ans = self.wait_line(is_ans, 0.3)
            if ans:
                ans = ans[is_ans(ans).start():]
                if ans.startswith("#F OK"):
                    return ans
                raise JigError(ans)
        raise JigError("no answer to the factory entry (board running? right port? reset?)")

    def cmd(self, *args, timeout=8, expect_ok=True, skip=None, cancel=None):
        """Sends one command, returns (ok, text after OK/NG). Raises on no answer or (expect_ok) NG.
        skip: answers starting with "<name> <skip>" are progress lines, not the result.
        cancel: checked every 0.2 s while waiting; truthy -> Cancelled, without the answer (the
        board goes on with the command - the operator stopped a long wait such as CARDREG)."""
        name = str(args[0])
        line = " ".join([name] + [encode(a) for a in args[1:]])
        with self.cv:
            mark = len(self.lines)
        self.send(line)
        end = time.time() + timeout
        with self.cv:
            while True:
                for l in self.lines[mark:]:
                    m = re.search(r"#F (OK|NG) (.*)", l)  # a library log may precede it on the line
                    if m and skip and m.group(2).startswith(f"{name} {skip}"):
                        continue
                    if m and (m.group(2).startswith(name + " ") or m.group(2) == name
                              or m.group(2) == f"unknown {name}"):
                        ok = m.group(1) == "OK"
                        if expect_ok and not ok:
                            raise JigError(f"{name}: {m.group(2)}")
                        return ok, m.group(2)
                mark = len(self.lines)
                left = end - time.time()
                if left <= 0:
                    raise JigError(f"{name}: no answer in {timeout} s")
                if cancel is None:
                    self.cv.wait(left)
                    continue
                self.cv.wait(min(left, 0.2))
                if cancel():
                    raise Cancelled(f"{name}: stopped while waiting")

    def kv(self, *args, timeout=8):
        _, text = self.cmd(*args, timeout=timeout)
        return parse_kv(text)


# ---- firmware -------------------------------------------------------------------------------------
def firmware_info(fw_dir):
    """package.json written by pack_firmware.py, checked against the files."""
    import hashlib

    pkg = json.load(open(os.path.join(fw_dir, "package.json"), encoding="utf-8"))
    for off, f in pkg["files"].items():
        data = open(os.path.join(fw_dir, f["file"]), "rb").read()
        if hashlib.sha256(data).hexdigest() != f["sha256"]:
            raise JigError(f"{f['file']}: SHA-256 does not match package.json")
    return pkg


# ---- firmware from GitHub Releases (030 §2, 2026-10-28) -------------------------------------------
# tools/release_standalone.py publishes  cp700pl-standalone-v<version>  with the app
# (cp700pl-standalone-v<version>.bin), bootloader.bin, partition-table.bin, ota_data_initial.bin and
# manifest.json, whose "factory" key lists the four with their flash offsets and SHA-256. The board's
# remote update reads the same manifest. The jig downloads a release once into
# <fw_root>/<tag>/ with a package.json, then flashes from there like a pack_firmware.py folder.
RELEASE_REPO = "gresystem-dev/firmware-released"
RELEASE_PREFIX = "cp700pl-standalone-v"
RELEASE_PRODUCT = "cp700pl-standalone"
PARTITION_MD5 = "801ba716"   # CLAUDE.md §1
FACTORY_OFFSETS = ["0x0", "0x8000", "0xe000", "0x10000"]
API_URL = "https://api.github.com/repos/{repo}/releases?per_page=100"
ASSET_URL = "https://github.com/{repo}/releases/download/{tag}/{name}"


def _version_key(tag):
    return tuple(int(x) for x in tag[len(RELEASE_PREFIX):].split("."))


def _valid_tag(tag):
    return bool(re.fullmatch(re.escape(RELEASE_PREFIX) + r"\d+(\.\d+)*", tag or ""))


def _ssl_context():
    """The system's certificates plus certifi's: a fresh Windows fetches root certificates only when
    its own programs need them, so Python may not find GitHub's there."""
    import ssl

    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    return ctx


def _get(url, timeout=20):
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "cp700pl-jig", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:   # follows the redirect to the asset store
        return r.read()


def release_list():
    """Published release tags of this product, newest first. Drafts and pre-releases are left out,
    and so are releases without the factory files (an app-only release cannot load a new board)."""
    try:
        rel = json.loads(_get(API_URL.format(repo=RELEASE_REPO)))
    except Exception as e:  # noqa: BLE001 - offline, rate limit (60/h without a token), ...
        raise JigError(f"GitHub 릴리스 목록을 받지 못함: {e}")
    tags = []
    for r in rel:
        names = {a.get("name") for a in r.get("assets", [])}
        t = r.get("tag_name", "")
        if (_valid_tag(t) and not r.get("draft") and not r.get("prerelease")
                and {"manifest.json", t + ".bin", "bootloader.bin", "partition-table.bin", "ota_data_initial.bin"} <= names):
            tags.append(t)
    return sorted(tags, key=_version_key, reverse=True)


def cached_releases(fw_root):
    """Tags already downloaded into fw_root, newest first."""
    try:
        names = os.listdir(fw_root)
    except OSError:
        return []
    tags = [n for n in names if _valid_tag(n) and os.path.isfile(os.path.join(fw_root, n, "package.json"))]
    return sorted(tags, key=_version_key, reverse=True)


def fetch_release(tag, fw_root, log):
    """<fw_root>/<tag>/ ready to flash: from the cache when it checks out, else downloaded.
    Returns (folder, "cache" | "downloaded")."""
    import hashlib
    import shutil
    import tempfile

    if not _valid_tag(tag):
        raise JigError(f"릴리스 이름이 아님: {tag!r} (예 {RELEASE_PREFIX}1.1.1)")
    dest = os.path.join(fw_root, tag)
    if os.path.isfile(os.path.join(dest, "package.json")):
        try:
            firmware_info(dest)
            return dest, "cache"
        except (OSError, ValueError, KeyError, JigError) as e:
            log(f"[jig] cache {dest} is broken ({e}) - downloading again")
    version = tag[len(RELEASE_PREFIX):]
    url = ASSET_URL.format(repo=RELEASE_REPO, tag=tag, name="manifest.json")
    log(f"[jig] GET {url}")
    try:
        m = json.loads(_get(url))
    except Exception as e:  # noqa: BLE001
        raise JigError(f"{tag} manifest.json 을 받지 못함: {e}")
    fac = m.get("factory") or {}
    files = fac.get("files") or {}
    if m.get("product") != RELEASE_PRODUCT or m.get("version") != version:
        raise JigError(f"{tag}: manifest 의 제품·버전이 다름 ({m.get('product')} {m.get('version')})")
    if not str(fac.get("partition_md5", "")).startswith(PARTITION_MD5):
        raise JigError(f"{tag}: 파티션 표 md5 {fac.get('partition_md5')} ≠ {PARTITION_MD5}… (적재하지 않음)")
    if sorted(files, key=lambda o: int(o, 16)) != FACTORY_OFFSETS or files["0x10000"].get("file") != m.get("file"):
        raise JigError(f"{tag}: manifest 에 양산 파일 4 개(0x0, 0x8000, 0xe000, 0x10000)가 없음")
    os.makedirs(fw_root, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".dl-", dir=fw_root)
    try:
        for off in FACTORY_OFFSETS:
            f = files[off]
            name = f.get("file", "")
            if not name or "/" in name or "\\" in name or name.startswith("."):
                raise JigError(f"{tag}: 파일 이름이 이상함 {name!r}")
            url = ASSET_URL.format(repo=RELEASE_REPO, tag=tag, name=name)
            log(f"[jig] GET {url}")
            try:
                data = _get(url, timeout=120)
            except Exception as e:  # noqa: BLE001
                raise JigError(f"{name} 을 받지 못함: {e}")
            if len(data) != f.get("size") or hashlib.sha256(data).hexdigest() != f.get("sha256"):
                raise JigError(f"{name}: 크기·SHA-256 이 manifest 와 다름 (받은 {len(data)} B)")
            with open(os.path.join(tmp, name), "wb") as out:
                out.write(data)
        pkg = {"product": RELEASE_PRODUCT, "version": version, "commit": str(m.get("commit", ""))[:7],
               "built": m.get("built", ""), "partition_md5": fac["partition_md5"], "files": files,
               "release": tag, "source": f"https://github.com/{RELEASE_REPO}/releases/tag/{tag}"}
        with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as out:
            json.dump(pkg, out, indent=2)
        firmware_info(tmp)
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        for left in range(9, -1, -1):
            try:
                os.replace(tmp, dest)
                break
            except PermissionError:   # Windows: the virus scanner still holds the new files
                if not left:
                    raise
                time.sleep(0.5)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    log(f"[jig] {tag} -> {dest}")
    return dest, "downloaded"


def flash(port, fw_dir, log):
    """esptool write_flash of the four images at the offsets in package.json."""
    pkg = firmware_info(fw_dir)
    check_port_free(port)
    exe = sys.executable
    if WINDOWS and os.path.basename(exe).lower() == "pythonw.exe":   # the desktop icon's, no console
        exe = os.path.join(os.path.dirname(exe), "python.exe")
    args = [exe, "-m", "esptool", "--chip", "esp32s3", "--port", port, "--baud", "921600",
            "--before", "default_reset", "--after", "hard_reset", "write_flash", "--flash_mode", "dio",
            "--flash_size", "8MB", "--flash_freq", "80m"]
    for off, f in sorted(pkg["files"].items(), key=lambda kv: int(kv[0], 16)):
        args += [off, os.path.join(fw_dir, f["file"])]
    log("[jig] " + " ".join(args))
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                         errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                         creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0)
    unopened = False
    for line in p.stdout:
        log(line.rstrip())
        unopened = unopened or "could not open" in line.lower()
    if p.wait() != 0:
        if unopened:
            raise JigError(f"{port} 를 열지 못함 — 케이블을 확인하고, 포트를 쓰는 다른 프로그램을 닫으세요")
        raise JigError(f"esptool failed (exit {p.returncode})")
    return pkg
