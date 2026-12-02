"""Serial number issue for the factory jig (out_doc/030 §11).

    600000-600100  internal: the typed number as it is, no ledger (user, 2026-10-27).
    600101-699999  products: one serial per MAC and one MAC per serial. The operator types the
                   start number; the jig issues the lowest number from there that no MAC holds.

The ledger is an append-only CSV on the jig PC (time, serial, mac, operator). A serial is written
to the ledger before it goes to the board, so a board that fails later keeps its number: the next
run on the same MAC gets the same serial back, and no other board ever gets it.
Losing the ledger loses the uniqueness - back it up with the records.

Each jig PC has its own ledger and does not see the others: every PC must issue from its own,
non-overlapping range (start..end). Two PCs on the same range hand out the same numbers.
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

    def issue(self, mac, operator, board_sn=None, start=PRODUCT[0], end=PRODUCT[1]):
        """The one product serial for this MAC: the ledger's, or the lowest free one in start..end
        (this PC's range), written now.

        board_sn is what the board holds now. A product serial on the board must be the ledger's
        for this MAC - otherwise the board was numbered somewhere else and is refused."""
        mac = norm_mac(mac)
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        try:
            with locked(self.path):
                return self._issue(mac, operator, board_sn, start, end)
        except PermissionError as e:   # Windows: the ledger is open in Excel
            raise SerialError(f"발급 대장을 열지 못함 — Excel 등에서 열려 있으면 저장하지 말고 닫으세요 ({e})")

    def _issue(self, mac, operator, board_sn, start, end):
        with open(self.path, "a+", newline="", encoding="utf-8") as f:
            by_mac, by_sn = self._load(f)
            have = by_mac.get(mac)
            if board_sn and is_product(board_sn) and board_sn != have:
                owner = by_sn.get(board_sn)
                why = f"대장에서는 {owner} 의 번호" if owner else "대장에 없는 번호"
                raise SerialError(f"보드에 이미 시리얼 {board_sn} 이 있음({why}) — 확인 전에는 발급하지 않음")
            if have:
                return have, False
            if not PRODUCT[0] <= int(start) <= int(end) <= PRODUCT[1]:
                raise SerialError(f"제품 번호 범위 {start}~{end} 가 {PRODUCT[0]}~{PRODUCT[1]} 안이 아님")
            nxt = int(start)
            while f"{nxt:06d}" in by_sn:
                nxt += 1
            if nxt > int(end):
                raise SerialError(f"제품 시리얼이 {start}~{end} 에서 모두 발급됨")
            sn = f"{nxt:06d}"
            if f.tell() == 0:
                f.write(",".join(FIELDS) + "\r\n")
            csv.writer(f).writerow([datetime.datetime.now().isoformat(timespec="seconds"), sn, mac, operator])
            f.flush()
            os.fsync(f.fileno())
            return sn, True
