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
every check, so a failed board has no number. A board numbered on another PC that this ledger does
not know gets a new number of this PC, and the jig tells the operator that it changed (user,
2026-12-07).

Keep rule (user, 2026-12-07): when this ledger has another number for the MAC than the board holds,
and no other MAC has the board's number here, the board keeps its number (the PC that passed it
last) and this ledger takes it as the MAC's number from now on - a board does not flip between two
PCs' numbers. The old row stays; for a MAC the latest row counts, and no number is ever issued to a
second MAC.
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
        """by_mac: each MAC's number now (its latest row). by_sn: every number ever written, and its MAC."""
        by_mac, by_sn = {}, {}
        f.seek(0)
        for r in csv.DictReader(f):
            sn, mac = r["serial"], r["mac"]
            if by_sn.get(sn, mac) != mac:
                raise SerialError(f"발급 대장이 깨짐: {sn} 이 두 MAC({by_sn[sn]}, {mac})에 있음 ({self.path})")
            by_mac[mac], by_sn[sn] = sn, mac
        return by_mac, by_sn

    @staticmethod
    def _plan(mac, board_sn, by_mac, by_sn):
        have = by_mac.get(mac)
        if have and is_product(board_sn or "") and board_sn != have and by_sn.get(board_sn, mac) == mac:
            return "keep", board_sn
        return ("ledger", have) if have else ("new", None)

    def lookup(self, mac):
        """The product serial already issued to this MAC, or None."""
        if not os.path.exists(self.path):
            return None
        with open(self.path, newline="", encoding="utf-8") as f:
            return self._load(f)[0].get(norm_mac(mac))

    def check(self, mac, board_sn=None):
        """What issue() will do, without writing: ("ledger", sn) this MAC's number here, ("keep", sn)
        the board's own number (keep rule), or ("new", None) a new number."""
        mac = norm_mac(mac)
        if not os.path.exists(self.path):
            return "new", None
        try:
            with open(self.path, newline="", encoding="utf-8") as f:
                by_mac, by_sn = self._load(f)
        except PermissionError as e:
            raise SerialError(f"발급 대장을 열지 못함 — Excel 등에서 열려 있으면 저장하지 말고 닫으세요 ({e})")
        return self._plan(mac, board_sn, by_mac, by_sn)

    def issue(self, mac, operator, start=PRODUCT[0], note="", board_sn=None):
        """The product serial for this MAC, as check() said: the ledger's; the board's own (keep rule),
        written now as this MAC's; or the lowest free one >= start, written now. note goes with the
        operator (e.g. the board's earlier number). Returns (serial, "ledger" | "keep" | "new")."""
        mac = norm_mac(mac)
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        try:
            with locked(self.path):
                return self._issue(mac, operator, start, note, board_sn)
        except PermissionError as e:   # Windows: the ledger is open in Excel
            raise SerialError(f"발급 대장을 열지 못함 — Excel 등에서 열려 있으면 저장하지 말고 닫으세요 ({e})")

    def _issue(self, mac, operator, start, note, board_sn):
        with open(self.path, "a+", newline="", encoding="utf-8") as f:
            by_mac, by_sn = self._load(f)
            how, sn = self._plan(mac, board_sn, by_mac, by_sn)
            if how == "ledger":
                return sn, how
            if how == "new":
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
            if how == "keep":   # the note says which number of this PC is given up
                note = f"보드의 번호 유지, 이 PC 의 이전 번호 {by_mac[mac]} 버림"
            who = f"{operator} ({note})" if note else operator
            csv.writer(f).writerow([datetime.datetime.now().isoformat(timespec="seconds"), sn, mac, who])
            f.flush()
            os.fsync(f.fileno())
            return sn, how
