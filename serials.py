"""Serial number issue for the factory jig (out_doc/030 §11).

    600000-600100  internal: the typed number as it is, no ledger (user, 2026-10-27).
    600101-699999  products: one serial per MAC and one MAC per serial. The operator types the
                   start number; the jig issues the lowest number from there that no MAC holds.

The ledger is an append-only CSV on the jig PC (time, serial, mac, operator). A serial is written
to the ledger before it goes to the board, so a board that fails later keeps its number: the next
run on the same MAC gets the same serial back, and no other board ever gets it.
Losing the ledger loses the uniqueness - back it up with the records.

Each jig PC has its own ledger and does not see the others. Which numbers each PC uses is up to the
production manager, through the start number (user, 2026-12-02: no range limit in the program).

2026-12-07 (production, two jig PCs): the jig issues the number only after the board has passed
every check, so a failed board has no number. The number on the board itself does not count: a
board numbered on another PC gets this PC's number (this MAC's in the ledger, or a new one), and the
jig tells the operator that it changed (user, 2026-12-07).
"""
import contextlib
import csv
import datetime
import os
import re
import time

INTERNAL = (600000, 600100)
PRODUCT = (600101, 699999)
FIELDS = ["time", "serial", "mac", "operator"]

try:
    import fcntl
except ImportError:   # Windows
    fcntl = None
    import msvcrt


class SerialError(Exception):
    pass


@contextlib.contextmanager
def locked(path, timeout=15):
    """Two jig windows on one PC take turns on the ledger. The lock is a file of its own: a Windows
    lock on the ledger itself would also block reading it."""
    with open(path + ".lock", "a+") as f:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield
            return
        end = time.time() + timeout
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.time() > end:
                    raise SerialError("다른 지그 창이 발급 대장을 쓰고 있음 — 그 창을 확인하고 다시 시작하세요")
                time.sleep(0.1)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def norm_mac(mac):
    m = re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()
    if len(m) != 12:
        raise SerialError(f"MAC '{mac}' 을 읽지 못함")
    return ":".join(m[i:i + 2] for i in range(0, 12, 2))


def is_internal(sn):
    return sn.isdigit() and len(sn) == 6 and INTERNAL[0] <= int(sn) <= INTERNAL[1]


def is_product(sn):
    return sn.isdigit() and len(sn) == 6 and PRODUCT[0] <= int(sn) <= PRODUCT[1]


class Ledger:
    def __init__(self, path):
        self.path = path

    def _load(self, f):
        by_mac, by_sn = {}, {}
        f.seek(0)
        for r in csv.DictReader(f):
            sn, mac = r["serial"], r["mac"]
            if by_mac.get(mac, sn) != sn or by_sn.get(sn, mac) != mac:
                raise SerialError(f"발급 대장이 깨짐: {sn} / {mac} 가 다른 줄과 겹침 ({self.path})")
            by_mac[mac], by_sn[sn] = sn, mac
        return by_mac, by_sn

    def lookup(self, mac):
        """The product serial already issued to this MAC, or None."""
        if not os.path.exists(self.path):
            return None
        with open(self.path, newline="", encoding="utf-8") as f:
            return self._load(f)[0].get(norm_mac(mac))

    def check(self, mac):
        """What issue() will do for this MAC, without writing: ("ledger", sn) this MAC's number here,
        or ("new", None) a new number."""
        mac = norm_mac(mac)
        if not os.path.exists(self.path):
            return "new", None
        try:
            with open(self.path, newline="", encoding="utf-8") as f:
                have = self._load(f)[0].get(mac)
        except PermissionError as e:
            raise SerialError(f"발급 대장을 열지 못함 — Excel 등에서 열려 있으면 저장하지 말고 닫으세요 ({e})")
        return ("ledger", have) if have else ("new", None)

    def issue(self, mac, operator, start=PRODUCT[0], note=""):
        """The one product serial for this MAC on this PC: the ledger's, or the lowest free one >= start,
        written now (note goes with the operator, e.g. the board's earlier number).
        Returns (serial, "ledger" | "new")."""
        mac = norm_mac(mac)
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        try:
            with locked(self.path):
                return self._issue(mac, operator, start, note)
        except PermissionError as e:   # Windows: the ledger is open in Excel
            raise SerialError(f"발급 대장을 열지 못함 — Excel 등에서 열려 있으면 저장하지 말고 닫으세요 ({e})")

    def _issue(self, mac, operator, start, note):
        with open(self.path, "a+", newline="", encoding="utf-8") as f:
            by_mac, by_sn = self._load(f)
            have = by_mac.get(mac)
            if have:
                return have, "ledger"
            if not PRODUCT[0] <= int(start) <= PRODUCT[1]:
                raise SerialError(f"제품 시작 번호 {start} 는 {PRODUCT[0]}~{PRODUCT[1]} 가 아님")
            nxt = int(start)
            while f"{nxt:06d}" in by_sn:
                nxt += 1
            if nxt > PRODUCT[1]:
                raise SerialError(f"제품 시리얼이 {start}~{PRODUCT[1]} 에서 모두 발급됨")
            sn = f"{nxt:06d}"
            if f.tell() == 0:
                f.write(",".join(FIELDS) + "\r\n")
            who = f"{operator} ({note})" if note else operator
            csv.writer(f).writerow([datetime.datetime.now().isoformat(timespec="seconds"), sn, mac, who])
            f.flush()
            os.fsync(f.fileno())
            return sn, "new"
