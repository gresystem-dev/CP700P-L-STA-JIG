#!/usr/bin/env python3
"""CP700P-L Standalone factory jig - operator GUI (Ubuntu or Windows desktop, out_doc/030).

    python3 tools/factory_jig/jig.py

One board at a time on the USB serial cable. The sequence: firmware (optional) -> factory mode ->
serial number (serials.py), current, clock, web account, network defaults -> inspection (board
resources, LCD, buzzer, RFID, meter, CP A/B/C with the relay, RCD leakage by the jig's test button, emergency
stop, Wi-Fi scan and join) -> shipping clean-up -> two cards ->
reboot check -> one CSV line. Passwords and full card numbers are never written to the record.
"""
import calendar
import csv
import datetime
import json
import os
import queue
import re
import threading
import time
import tkinter as tk
import urllib.parse
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter import font as tkfont

import board as B
import serials as SN

CONF_DIR = os.path.expanduser("~/.config/cp700pl_jig")
CONF = os.path.join(CONF_DIR, "settings.json")
DEFAULTS = {
    # firmware: a release from GitHub firmware-released (downloaded once into fw_root/<tag>/) or a
    # local pack_firmware.py folder (fw_dir) - 2026-10-28
    # The version a new PC starts with, also when a higher one is released (user, 2026-12-02).
    "fw_source": "github", "fw_tag": "cp700pl-standalone-v1.1.2", "fw_root": os.path.expanduser("~/cp700pl_jig/firmware"),
    "fw_dir": "", "flash": True, "operator": "", "sn_mode": "product", "serial": "600000",
    # No default start: a new PC has an empty ledger and would issue numbers another jig PC has
    # already shipped. The production manager decides the number (2026-12-02).
    "sn_start": "",
    # Typed once on each PC (settings.json): this program is in a public repository, so it carries
    # no password or default network of the shipped chargers (2026-12-02).
    "web_user": "admin", "web_pass": "", "ap_pass": "",
    "def_ssid": "", "def_pass": "",
    # CS5490 calibration injected into a board without CALI-DAT (factory CAL, 2026-11-06); empty =
    # not injected, only recorded. A board that has a block keeps it (re-calibrated boards).
    # 2026-11-10 user: one common value for every board = the REV04 standard (CAL_STD).
    "cal_vgain": "0x3BCB63", "cal_igain": "0x40F38D",
    "records": os.path.expanduser("~/cp700pl_jig/records.csv"),
    "ledger": os.path.expanduser("~/cp700pl_jig/serials.csv"),   # product serial <-> MAC, never edit
}
# SW1-2 at boot sets the rating and the model name (firmware standalone_apply_rating_switch, Kconfig
# CP700PL_MODEL_NAME_32A / _23A; user 2026-11-09). INFO sw2 -> (A, model name).
SW2_RATING = {"0": ("32", "JY-070-P1"), "1": ("23", "JY-070-P2")}
# REV04 standard calibration (GF102 self check of 600002/600004/600005, PF 1.0, 2026-11-09).
# A settings.json saved before it (empty = nothing injected, or the old 2026-11-06 average that reads
# about +3 % high) is moved to it once; "cal_std" marks that, so a value set afterwards stays.
CAL_STD = ("0x3BCB63", "0x40F38D")
CAL_OLD = {("", ""), ("0x3C075F", "0x42F081")}
VOLT_RANGE = (176.0, 264.0)   # the firmware's under / over voltage limits (ICFG defaults)
TEMP_RANGE = (-20.0, 80.0)    # CS5490 die temperature; 80 C is the charging limit (029)
FLASH_SIZE = 8 * 1024 * 1024
FS_PART_SIZE = 0x180000       # "spiffs" in partitions.csv
BAD_RESETS = ("PANIC", "INT_WDT", "TASK_WDT", "WDT", "BROWNOUT")
WIFI_RSSI_MIN = -75           # dBm at the test AP, jig bench distance
SLOW_HINT_S = 30              # a wait for the operator has no limit; after this the prompt says how to stop
# cs5490_v111.cpp: the meter came up only through the 19200-baud SW reset, i.e. the RESET line
# (MCP23009 GP1 -> R188 -> R32 -> CS5490 /RST) is open. The firmware runs on, the jig fails the
# board (600003, 2026-10-30: open CS5490_RST trace). Only an ESP-only reset shows it, never the
# first boot after AC power: both the factory entry and the reboot check are ESP-only resets.
# RTC (BM8563) against the PC's own elapsed time, never against the board's system clock: the board's
# SNTP moves that clock by the jig PC's own error (7-8 s on 2026-12-07) and failed good boards (6 of
# them, 2026-12-05..07), while a stopped RTC read -2 s against it and passed (600127, 600204, 600339),
# so did RTCs 2-3x too fast (600303, 600611). Reads are whole seconds: +-1 s at each end.
RTC_WINDOW_S = 3        # "시각": the RTC's advance over this much PC time
RTC_WINDOW_TOL = 1.5    # stopped: 0 for 3, twice as fast: 6 for 3
RTC_LONG_TOL = 2.0      # "재부팅 확인": the same RTC minutes later (a good crystal: well under 0.1 s)
SNTP_STEP = "SNTP: RTC was"   # the firmware set the RTC from NTP (more than ~30 s off); "within" = left as is
BOARD_UTC_OFFSET = 9 * 3600   # the firmware logs RTC times in its TZ, KST-9 (not the PC's)
METER_RESCUED = "chip answered only after the SW reset"
METER_FAILED = "CS5490 did not start"


def cal_value(text):
    """A CS5490 gain as the firmware takes it ($SCAL: 0x200000..0x5FFFFF) -> '0x3C075F', or None."""
    try:
        v = int(text, 16)
    except ValueError:
        return None
    return f"0x{v:06X}" if 0x200000 <= v <= 0x5FFFFF else None


class Abort(Exception):
    pass


def removable_drives():
    """Mounted USB sticks, for the result export."""
    if B.WINDOWS:
        import ctypes
        import string
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        roots = [f"{c}:/" for i, c in enumerate(string.ascii_uppercase) if mask >> i & 1]
        return [r for r in roots if k32.GetDriveTypeW(r) == 2 and os.path.isdir(r)]   # DRIVE_REMOVABLE
    return [os.path.join(r, d) for r in ("/media/" + os.environ.get("USER", ""), "/media", "/mnt")
            if os.path.isdir(r) for d in sorted(os.listdir(r)) if os.path.isdir(os.path.join(r, d))]


class Jig(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("CP700P-L Standalone 양산 지그")
        # HiDPI desktops (Xft.dpi 192 on the test PC) double the font but not ttk's row height or
        # pixel widths: size those from the font, and start maximized.
        self.k = max(1.0, tkfont.nametofont("TkDefaultFont").metrics("linespace") / 18)
        self.geometry(f"{int(1100 * self.k)}x{int(800 * self.k)}")
        try:
            self.attributes("-zoomed", True)
        except tk.TclError:
            self.state("zoomed")
        self.events = queue.Queue()
        self.answer = queue.Queue()
        self.worker = None
        self.board = None
        self.cancel = threading.Event()
        self.logfile = None   # every serial line of the current run (~/cp700pl_jig/logs/)
        self.conf = dict(DEFAULTS)
        try:
            self.conf.update(json.load(open(CONF, encoding="utf-8")))
        except (OSError, ValueError):
            pass
        if self.conf.get("cal_std") != "/".join(CAL_STD):
            if (self.conf["cal_vgain"].upper().replace("0X", "0x"),
                    self.conf["cal_igain"].upper().replace("0X", "0x")) in CAL_OLD:
                self.conf["cal_vgain"], self.conf["cal_igain"] = CAL_STD
            self.conf["cal_std"] = "/".join(CAL_STD)
        self._build()
        self.after(100, self._pump)

    # ---- layout -------------------------------------------------------------------------------
    def _build(self):
        top = ttk.Frame(self, padding=6)
        top.pack(fill="x")
        self.v = {k: tk.StringVar(value=str(self.conf[k])) for k in DEFAULTS if k != "flash"}
        self.v_flash = tk.BooleanVar(value=bool(self.conf["flash"]))
        self.v_port = tk.StringVar()
        self.v_cust_ssid = tk.StringVar()
        self.v_cust_pass = tk.StringVar()

        def row(r, c, label, widget):
            ttk.Label(top, text=label).grid(row=r, column=c, sticky="e", padx=3, pady=2)
            widget.grid(row=r, column=c + 1, sticky="we", padx=3, pady=2)

        self.cb_port = ttk.Combobox(top, textvariable=self.v_port, width=18, values=B.ports())
        row(0, 0, "포트", self.cb_port)
        ttk.Button(top, text="새로고침", command=lambda: self.cb_port.configure(values=B.ports())).grid(row=0, column=2)
        if self.cb_port["values"]:
            self.cb_port.current(0)
        # Two lines: on one line the jig PC's 1280 px screen squeezed the folder box and [...] to
        # nothing (2026-10-29). Buttons are packed first: when the row is short, pack takes the
        # space from the boxes packed last, not from the buttons.
        fw = ttk.Frame(top)
        gh = ttk.Frame(fw)
        gh.pack(fill="x")
        ttk.Radiobutton(gh, text="GitHub", value="github", variable=self.v["fw_source"], width=9).pack(side="left")
        self.b_tags = ttk.Button(gh, text="목록", command=self._load_tags)
        self.b_tags.pack(side="right")
        # The box shows the version only ("v1.1.4"): every tag starts with RELEASE_PREFIX and on the
        # jig PC the squeezed box showed "cp700" for each (2026-11-10). v["fw_tag"] keeps the full tag.
        self.v_tag_show = tk.StringVar(value=self._tag_label(self.conf["fw_tag"]))
        self.cb_tag = ttk.Combobox(gh, textvariable=self.v_tag_show, width=12, state="readonly",
                                   values=[self._tag_label(t) for t in B.cached_releases(self.conf["fw_root"])],
                                   postcommand=lambda: self.after_idle(self._widen_popdown, self.cb_tag))
        self.cb_tag.bind("<<ComboboxSelected>>",
                         lambda _e: self.v["fw_tag"].set(B.RELEASE_PREFIX + self.v_tag_show.get()[1:]))
        self.cb_tag.pack(side="left", fill="x", expand=True)
        loc = ttk.Frame(fw)
        loc.pack(fill="x")
        ttk.Radiobutton(loc, text="로컬 폴더", value="local", variable=self.v["fw_source"], width=9).pack(side="left")
        ttk.Button(loc, text="...", width=3, command=self._pick_fw).pack(side="right")
        ttk.Entry(loc, textvariable=self.v["fw_dir"], width=24).pack(side="left", fill="x", expand=True)
        row(0, 3, "펌웨어", fw)
        ttk.Checkbutton(top, text="펌웨어 적재", variable=self.v_flash).grid(row=0, column=5, sticky="w")

        row(1, 0, "작업자", ttk.Entry(top, textvariable=self.v["operator"], width=20))
        sn = ttk.Frame(top)
        ttk.Radiobutton(sn, text="제품(자동 발급)", value="product", variable=self.v["sn_mode"]).pack(side="left")
        ttk.Radiobutton(sn, text="내부용", value="internal", variable=self.v["sn_mode"]).pack(side="left")
        # One box, two meanings: internal = the number itself, product = the start number (the
        # jig issues the lowest free one from there). The note says which (2026-10-27: 600011 was
        # typed in the internal box while the mode was product).
        sn_entry = ttk.Entry(sn, width=8)
        sn_entry.pack(side="left")
        sn_note = ttk.Label(sn)
        sn_note.pack(side="left", padx=4)

        def sn_mode_changed(*_):
            internal = self.v["sn_mode"].get() == "internal"
            sn_entry.configure(textvariable=self.v["serial" if internal else "sn_start"])
            sn_note.configure(text=f"이 번호 그대로 ({SN.INTERNAL[0]}~{SN.INTERNAL[1]}, 대장 안 씀)" if internal
                              else "시작 번호 — 이 번호부터 빈 번호를 MAC 에 발급")
        self.v["sn_mode"].trace_add("write", sn_mode_changed)
        sn_mode_changed()
        row(1, 3, "시리얼 번호", sn)

        row(2, 0, "웹 계정", ttk.Entry(top, textvariable=self.v["web_user"], width=20))
        row(2, 3, "웹 비밀번호", ttk.Entry(top, textvariable=self.v["web_pass"], width=20, show="*"))
        row(2, 5, "SoftAP 비밀번호", ttk.Entry(top, textvariable=self.v["ap_pass"], width=16, show="*"))
        row(3, 0, "기본 SSID", ttk.Entry(top, textvariable=self.v["def_ssid"], width=20))
        row(3, 3, "기본 SSID 비밀번호", ttk.Entry(top, textvariable=self.v["def_pass"], width=20, show="*"))
        row(4, 0, "고객 Wi-Fi SSID", ttk.Entry(top, textvariable=self.v_cust_ssid, width=20))
        row(4, 3, "고객 Wi-Fi 비밀번호", ttk.Entry(top, textvariable=self.v_cust_pass, width=20, show="*"))
        ttk.Label(top, text="(고객 요청 없으면 비움 → 기본 SSID 로 시험 후 지움)").grid(row=4, column=5, columnspan=2, sticky="w")
        ttk.Label(top, text="정격·모델명: 보드의 SW1-2 로 정해짐 — OFF 32 A JY-070-P1, ON 23 A JY-070-P2 (지그는 읽어서 기록)"
                  ).grid(row=5, column=0, columnspan=7, sticky="w")
        row(6, 0, "교정값 vgain", ttk.Entry(top, textvariable=self.v["cal_vgain"], width=20))
        row(6, 3, "교정값 igain", ttk.Entry(top, textvariable=self.v["cal_igain"], width=20))
        ttk.Label(top, text="(16진, 공통 표준값 0x3BCB63 / 0x40F38D. 비우면 주입 안 함. 이미 있는 보드는 유지)").grid(row=6, column=5, columnspan=2, sticky="w")
        top.columnconfigure(4, weight=1)

        # The prompt and buttons are packed before the step table: on a short screen the table
        # shrinks, the [시작] button stays visible.
        bot = ttk.Frame(self, padding=6)
        bot.pack(side="bottom", fill="x")
        mid = ttk.Frame(self, padding=6)
        mid.pack(fill="both", expand=True)
        line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style(self).configure("Treeview", rowheight=line + 4)
        self.tree = ttk.Treeview(mid, columns=("result", "value"), height=8)   # grows with the window
        self.tree.heading("#0", text="단계")
        self.tree.heading("result", text="결과")
        self.tree.heading("value", text="값")
        self.tree.column("#0", width=int(230 * self.k))
        self.tree.column("result", width=int(70 * self.k), anchor="center")
        self.tree.column("value", width=int(330 * self.k))
        self.tree.tag_configure("OK", background="#d8f5d0")
        self.tree.tag_configure("NG", background="#f8d0d0")
        self.tree.tag_configure("RUN", background="#fff3c0")
        self.tree.pack(side="left", fill="both")
        self.logbox = tk.Text(mid, height=8, font=("Consolas" if B.WINDOWS else "monospace", 9), wrap="none")
        sb = ttk.Scrollbar(mid, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.logbox.pack(side="left", fill="both", expand=True)

        # End of the day: the operator saves that day's results as a CSV for the report (2026-11-10).
        self.b_export = ttk.Button(bot, text="결과 저장\n(CSV)", command=self.export_records)
        self.b_export.pack(side="left", padx=4, ipadx=6, ipady=4)
        self.prompt = tk.Label(bot, text="설정을 확인하고 [시작] 을 누르세요.", font=("Malgun Gothic" if B.WINDOWS else "sans", 16, "bold"),
                               anchor="w", justify="left", wraplength=int(760 * self.k))
        self.prompt.pack(side="left", fill="x", expand=True)
        self.b_ng = ttk.Button(bot, text="불합격", command=lambda: self.answer.put("NG"), state="disabled")
        self.b_ok = ttk.Button(bot, text="확인 / 합격", command=lambda: self.answer.put("OK"), state="disabled")
        self.b_start = ttk.Button(bot, text="시작", command=self.start)
        for b in (self.b_ng, self.b_ok, self.b_start):
            b.pack(side="right", padx=4, ipadx=10, ipady=8)

    def _pick_fw(self):
        d = filedialog.askdirectory(initialdir=self.v["fw_dir"].get() or os.path.expanduser("~"))
        if d:
            self.v["fw_dir"].set(d)
            self.v["fw_source"].set("local")

    def _load_tags(self):
        """GitHub release list (off the GUI thread); downloaded ones are offered when offline."""
        self.b_tags.configure(state="disabled")
        root = self.v["fw_root"].get()

        def work():
            try:
                tags, err = B.release_list(), None
            except B.JigError as e:
                tags, err = [], str(e)
            self.events.put(("tags", tags, B.cached_releases(root), err))
        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _tag_label(tag):
        """cp700pl-standalone-v1.1.4 -> v1.1.4 (empty stays empty)."""
        return tag[len(B.RELEASE_PREFIX) - 1:] if tag.startswith(B.RELEASE_PREFIX) else tag

    def _widen_popdown(self, cb):
        """ttk sizes a combobox's drop-down list to the box; make it as wide as its longest item."""
        try:
            pd = self.tk.call("ttk::combobox::PopdownWindow", cb)
            f = tkfont.nametofont("TkDefaultFont")
            w = max([cb.winfo_width()] + [f.measure(v) + int(40 * self.k) for v in cb["values"]])
            self.tk.call("wm", "geometry", pd, f"{w}x{self.tk.call('winfo', 'height', pd)}")
        except tk.TclError:
            pass

    def _show_tags(self, remote, cached, err):
        self.b_tags.configure(state="normal")
        tags = sorted(set(remote) | set(cached), key=B._version_key, reverse=True)
        self.cb_tag.configure(values=[self._tag_label(t) for t in tags])
        if tags and self.v["fw_tag"].get() not in tags:
            self.v["fw_tag"].set(tags[0])
        self.v_tag_show.set(self._tag_label(self.v["fw_tag"].get()))
        self.v["fw_source"].set("github")
        if err:
            messagebox.showwarning("펌웨어 목록", err + ("\n\n이미 받아 둔 버전만 보입니다." if cached else ""))
        elif not tags:
            messagebox.showwarning("펌웨어 목록", f"{B.RELEASE_REPO} 에 양산용 릴리스({B.RELEASE_PREFIX}…)가 없습니다.")

    # ---- worker <-> GUI -------------------------------------------------------------------------
    def _pump(self):
        try:
            while True:
                kind, *a = self.events.get_nowait()
                if kind == "log":
                    self.logbox.insert("end", a[0] + "\n")
                    if int(self.logbox.index("end-1c").split(".")[0]) > 5000:
                        self.logbox.delete("1.0", "1000.0")
                    self.logbox.see("end")
                elif kind == "add":
                    self.tree.insert("", "end", iid=a[0], text=a[1], values=("…", ""))
                elif kind == "step":
                    iid, result, value = a
                    self.tree.item(iid, values=(result, value), tags=(result,))
                    self.tree.see(iid)
                elif kind == "prompt":
                    text, ok, ng = a
                    self.prompt.configure(text=text)
                    self.b_ok.configure(state="normal" if ok else "disabled", text=ok or "확인 / 합격")
                    self.b_ng.configure(state="normal" if ng else "disabled", text=ng or "불합격")
                elif kind == "tags":
                    self._show_tags(*a)
                elif kind == "done":
                    self.b_start.configure(state="normal")
                    self.b_ok.configure(state="disabled")
                    self.b_ng.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def log(self, line):
        self.events.put(("log", line))
        f = self.logfile
        if f:
            try:
                f.write(line + "\n")
            except (OSError, ValueError):
                pass

    def say(self, text, ok=None, ng=None):
        self.said = text
        self.events.put(("prompt", text, ok, ng))

    def ask(self, text, ok="합격", ng="불합격"):
        while not self.answer.empty():
            self.answer.get()
        self.say(text, ok, ng)
        a = self.answer.get()
        self.say("…")
        return a == "OK"

    def wait_for(self, text, poll, timeout=None, every=0.5, hint_after=SLOW_HINT_S):
        """Shows `text`, polls `poll()` (truthy = done) until timeout or the operator gives up.
        timeout None: no limit - a step that waits for the operator keeps waiting while they are
        called away (production, 2026-12-07); after hint_after s the prompt says how to stop."""
        while not self.answer.empty():
            self.answer.get()
        self.say(text, None, "불합격(중지)")
        t0 = time.time()
        hinted = False
        while timeout is None or time.time() < t0 + timeout:
            r = poll()
            if r:
                self.say("…")
                return r
            if timeout is None and not hinted and time.time() > t0 + hint_after:
                hinted = True
                self.say(f"{text}\n({hint_after} 초 넘게 기다리는 중 — 조작을 확인하고, 안 되면 [불합격(중지)])",
                         None, "불합격(중지)")
            try:
                if self.answer.get(timeout=every) == "NG":
                    break
            except queue.Empty:
                pass
        self.say("…")
        return None

    # ---- run ----------------------------------------------------------------------------------
    def start(self):
        for k, var in self.v.items():
            self.conf[k] = var.get().strip()
        self.conf["flash"] = self.v_flash.get()
        if self.conf["sn_mode"] == "internal" and not SN.is_internal(self.conf["serial"]):
            return messagebox.showerror("시리얼", f"내부용 시리얼은 {SN.INTERNAL[0]}~{SN.INTERNAL[1]} 입니다. "
                                                 "제품은 '제품(자동 발급)' 을 고르세요.")
        if self.conf["sn_mode"] == "product" and not SN.is_product(self.conf["sn_start"]):
            return messagebox.showerror("시리얼", f"제품 시작 번호는 {SN.PRODUCT[0]}~{SN.PRODUCT[1]} 입니다. "
                                                 "양산 담당자가 정한 번호를 넣으세요.")
        if not self.v_port.get():
            return messagebox.showerror("포트", "포트를 고르세요.")
        users = B.port_users(self.v_port.get())
        if users:
            return messagebox.showerror("포트", f"{self.v_port.get()} 를 다른 프로그램이 쓰고 있습니다.\n\n"
                                              + "\n".join(users)
                                              + "\n\n내구 시험이면 내구 시험 도구에서 [중지] 후 다시 시작하세요.")
        if not self.conf["operator"]:
            return messagebox.showerror("작업자", "작업자를 입력하세요.")
        if not (self.conf["web_user"] and self.conf["web_pass"] and self.conf["def_ssid"]):
            return messagebox.showerror("설정", "웹 계정·웹 비밀번호·기본 SSID 를 넣으세요(담당자에게 받은 값).")
        for k in ("ap_pass", "def_pass"):
            if not 8 <= len(self.conf[k]) <= 63:
                return messagebox.showerror("비밀번호", "SoftAP·기본 SSID 비밀번호는 8~63 자입니다.")
        cal = (self.conf["cal_vgain"], self.conf["cal_igain"])
        if any(cal):
            if not all(cal_value(x) for x in cal):
                return messagebox.showerror("교정값", "vgain·igain 은 둘 다 16진 0x200000~0x5FFFFF 이거나 둘 다 비워야 합니다.")
            self.conf["cal_vgain"], self.conf["cal_igain"] = (cal_value(x) for x in cal)
            self.v["cal_vgain"].set(self.conf["cal_vgain"])
            self.v["cal_igain"].set(self.conf["cal_igain"])
        if self.conf["fw_source"] == "github" and not self.conf["fw_tag"]:
            return messagebox.showerror("펌웨어", "[목록] 을 눌러 펌웨어 버전을 고르세요.")
        if self.conf["fw_source"] == "local" and self.conf["flash"] and not self.conf["fw_dir"]:
            return messagebox.showerror("펌웨어", "펌웨어 폴더를 고르세요(pack_firmware.py 결과).")
        os.makedirs(CONF_DIR, exist_ok=True)
        json.dump(self.conf, open(CONF, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
        self.tree.delete(*self.tree.get_children())
        self.logbox.delete("1.0", "end")
        self.b_start.configure(state="disabled")
        self.worker = threading.Thread(target=self.run, args=(self.v_port.get(), self.v_cust_ssid.get(),
                                                              self.v_cust_pass.get()), daemon=True)
        self.worker.start()

    def run(self, port, cust_ssid, cust_pass):
        c = self.conf
        rec = {"time": datetime.datetime.now().isoformat(timespec="seconds"), "operator": c["operator"],
               "serial": "", "current": "", "model": "", "wifi": cust_ssid or "-",
               "result": "NG"}
        steps = Steps(self, rec)
        log_dir = os.path.join(os.path.dirname(c["records"]), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".log")
        self.logfile = open(log_path, "w", encoding="utf-8", buffering=1)
        try:
            pkg = None
            fw_dir = c["fw_dir"]
            if c["fw_source"] == "github":
                fw_dir = steps.run("펌웨어 받기", lambda: self.s_fetch(c["fw_tag"], c["fw_root"]))
            if fw_dir:
                pkg = steps.run("펌웨어 확인", lambda: self.s_package(fw_dir))
                name = pkg.get("release") or os.path.basename(os.path.normpath(fw_dir))
                rec["firmware"] = f"{name} {pkg['commit']} {pkg['files']['0x10000']['sha256'][:16]}"
            if c["flash"]:
                steps.run("펌웨어 적재", lambda: self.s_flash(port, fw_dir))
            self.board = B.Board(port, self.log)
            self.board.open()
            info = steps.run("공장 모드 진입", lambda: self.s_enter(pkg))
            rec["mac"] = info.get("mac", "")
            rec["version"] = info.get("ver", "")
            b = self.board
            # The number is only checked here and issued after every check has passed (production,
            # 2026-12-07): the labels for the board's two cards are printed after a pass, and a board
            # that fails keeps no new number.
            plan = steps.run("시리얼 확인", lambda: self.s_serial_check(info))
            steps.run("정격·모델명(SW1-2)", lambda: self.s_rating(rec))
            steps.run("시각", self.s_time)
            steps.run("웹 계정", lambda: b.cmd("ADMIN", c["web_user"], c["web_pass"])[1] and c["web_user"])
            steps.run("SoftAP 비밀번호", lambda: b.cmd("APPASS", c["ap_pass"])[1] and "설정")
            defnet_new = steps.run("기본 SSID", self.s_defnet)
            steps.run("보드 자원", self.s_hw)
            rec["cali"] = steps.run("교정값(CALI-DAT)", self.s_cali)
            steps.run("스위치 위치", self.s_switch)
            steps.run("LCD", self.s_lcd)
            steps.run("부저", self.s_buzzer)
            steps.run("RFID", self.s_rfid)
            steps.run("계량(CS5490)", self.s_meter)
            steps.run("CP A", lambda: self.s_pilot("A", "CP 시뮬레이터를 A(케이블 분리)로 두세요."))
            b.cmd("CHARGE", "ARM")
            steps.run("CP B·PWM", self.s_pilot_b)
            steps.run("CP C·릴레이 닫힘", self.s_pilot_c)
            steps.run("릴레이 열림", self.s_relay_open)
            b.cmd("CHARGE", "OFF")
            steps.run("누설(RDC)", self.s_gfi)
            steps.run("비상정지", self.s_estop)
            if defnet_new:   # the board still looks for the network it booted with (DEFNET: next boot)
                steps.run("기본 SSID 적용(재부팅)", self.s_defnet_reboot)
            steps.run("Wi-Fi", lambda: self.s_wifi(cust_ssid, cust_pass))
            steps.run("출하 정리", lambda: b.cmd("CLEAN", timeout=20)[1])
            cards = [steps.run(f"카드 {n} 등록", lambda n=n: self.s_card(n)) for n in (1, 2)]
            rec["cards"] = " ".join(cards)
            # Every check, the reboot one included, before the number (user, 2026-12-07): only a
            # board that has passed everything gets one. A short second reboot then checks the number.
            steps.run("재부팅 확인", lambda: self.s_final(rec, cust_ssid))
            rec["serial"] = steps.run("시리얼 번호", lambda: self.s_serial(info, plan))
            steps.run("번호 확인(재부팅)", lambda: self.s_serial_reboot(rec["serial"]))
            rec["result"] = "OK"
            was = info.get("serial") or ""
            if SN.is_product(was) and was != rec["serial"]:
                # the board came with another PC's number: the labels must carry the new one
                self.say(f"합격 — 시리얼 {rec['serial']}\n⚠ 번호가 바뀌었습니다: 보드의 이전 번호 {was} → {rec['serial']}. "
                         f"카드 라벨은 {rec['serial']} 로 붙이세요. 케이블을 빼고 다음 보드를 연결하세요.")
            else:
                self.say(f"합격 — 시리얼 {rec['serial']}. 케이블을 빼고 다음 보드를 연결하세요.")
            if c["sn_mode"] == "internal" and int(c["serial"]) < SN.INTERNAL[1]:
                nxt = f"{int(c['serial']) + 1:06d}"
                self.v["serial"].set(nxt)
                self.conf["serial"] = nxt
                json.dump(self.conf, open(CONF, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
        except Abort as e:
            rec["fail"] = str(e)
            self.say(f"불합격 — {e}")
        except Exception as e:  # noqa: BLE001 - every failure ends this board's run
            rec["fail"] = f"{type(e).__name__}: {e}"
            self.say(f"불합격 — {e}")
        finally:
            rec["steps"] = steps.summary()
            if self.board:
                self.board.close()
                self.board = None
            self.save_record(rec)
            f, self.logfile = self.logfile, None
            f.close()
            self.log(f"[jig] serial log -> {log_path}")
            self.events.put(("done",))

    def export_records(self):
        """One day's rows of the records CSV (default today) into a CSV the operator picks (USB stick
        etc.). Same columns as records.csv; card numbers are already masked there, no passwords."""
        day = simpledialog.askstring("결과 저장", "저장할 날짜 (YYYY-MM-DD):", parent=self,
                                     initialvalue=datetime.date.today().isoformat())
        if not day:
            return
        try:
            day = datetime.date.fromisoformat(day.strip()).isoformat()
        except ValueError:
            return messagebox.showerror("결과 저장", f"날짜 형식이 아닙니다: {day}")
        try:
            with open(self.conf["records"], newline="", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                fields, rows = reader.fieldnames, [r for r in reader if (r.get("time") or "").startswith(day)]
        except OSError as e:
            return messagebox.showerror("결과 저장", f"작업 기록을 읽지 못했습니다: {e}")
        if not rows:
            return messagebox.showinfo("결과 저장", f"{day} 작업 기록이 없습니다.")
        media = removable_drives()
        path = filedialog.asksaveasfilename(
            parent=self, title="결과 저장", defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialdir=media[0] if media else os.path.expanduser("~"),
            initialfile=f"cp700pl_jig_{day.replace('-', '')}.csv")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:   # BOM: Excel reads Korean
                w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                w.writeheader()
                w.writerows(rows)
        except OSError as e:
            return messagebox.showerror("결과 저장", f"저장하지 못했습니다: {e}")
        ok = sum(r.get("result") == "OK" for r in rows)
        self.log(f"[jig] {day} records ({len(rows)}) -> {path}")
        messagebox.showinfo("결과 저장", f"{day}: {len(rows)} 건 (합격 {ok}, 불합격 {len(rows) - ok})\n\n{path}")

    def save_record(self, rec):
        """write_record, but a records.csv that is open in Excel (Windows locks it) loses nothing."""
        verdict = self.said   # shown again afterwards
        while True:
            try:
                self.write_record(rec)
                return self.say(verdict)
            except OSError as e:
                self.log(f"[jig] records: {e}")
            if not self.ask(f"{verdict}\n작업 기록(records.csv)에 쓰지 못했습니다. Excel 등에서 열려 있으면 닫고 "
                            "[다시 시도] 를 누르세요.", ok="다시 시도", ng="따로 저장"):
                break
        path = os.path.join(os.path.dirname(self.conf["records"]),
                            f"records-{datetime.datetime.now():%Y%m%d-%H%M%S}.csv")
        try:
            self.write_record(rec, path)
            self.say(f"{verdict}\n기록은 따로 저장: {path}")
        except OSError as e:
            self.say(f"{verdict}\n⚠ 기록을 저장하지 못함: {e}")

    def write_record(self, rec, path=None):
        path = path or self.conf["records"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fields = ["time", "operator", "serial", "mac", "version", "firmware", "current", "model", "wifi", "cards", "cali",
                  "result", "fail", "steps"]
        new = not os.path.exists(path)
        if not new:   # an older header (no model / firmware column, before 2026-10-28): rewrite it, rows kept
            with open(path, newline="", encoding="utf-8-sig") as f:
                old = list(csv.DictReader(f))
                header = list(old[0].keys()) if old else None
            if header and header != fields:
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                    w.writeheader()
                    w.writerows(old)
        with open(path, "a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(rec)
        self.log(f"[jig] record -> {path}")

    # ---- steps --------------------------------------------------------------------------------
    def s_fetch(self, tag, fw_root):
        self.say(f"{tag} 확인 중… (처음이면 GitHub 에서 받음)")
        d, how = B.fetch_release(tag, fw_root, self.log)
        return d, f"{tag} ({'받아 둔 것' if how == 'cache' else '새로 받음'})"

    def s_package(self, fw_dir):
        pkg = B.firmware_info(fw_dir)
        return pkg, f"{pkg['version']} ({pkg['commit']})"

    def s_flash(self, port, fw_dir):
        self.say("펌웨어 적재 중… (부저가 울리는 것은 정상)")
        pkg = B.flash(port, fw_dir, self.log)
        return pkg["version"]

    def meter_reset_check(self, mark):
        """Fails on the CS5490 RESET line warnings among the serial lines since `mark`."""
        for l in self.board.lines[mark:]:
            if METER_RESCUED in l:
                raise Abort("CS5490 하드 리셋 안 됨(SW 리셋으로만 살아남) — 리셋 선 R188·R32·패턴 점검")
            if METER_FAILED in l:
                raise Abort("CS5490 시작 안 됨(ERROR 04) — 리셋 선 R188·R32·패턴 점검")

    def s_enter(self, pkg):
        try:
            ans = self.board.enter_factory(reset=True)   # reset() clears the lines: check them all
        except B.JigError:
            self.meter_reset_check(0)
            raise
        self.meter_reset_check(0)
        info = self.board.kv("INFO")
        if pkg and info.get("ver") != pkg["version"]:
            raise Abort(f"앱 버전 {info.get('ver')} ≠ 패키지 {pkg['version']}")
        return info, f"{ans[3:]} mac {info.get('mac')}"

    def s_serial_check(self, info):
        """Before the checks: which number this board will get, and every refusal, so that a board
        that cannot be numbered stops here and not after the whole run. Nothing is written."""
        c = self.conf
        old = info.get("serial") or ""
        if c["sn_mode"] == "internal":
            sn = c["serial"]
            # A shipping serial on the board is not overwritten silently; internal numbers are
            # (user, 2026-11-13 - a retest after the +1 below renumbered 600003 to 600004).
            if SN.is_product(old) and old != sn:
                if not self.ask(f"보드에 출하용 시리얼 {old} 이 있습니다. 합격하면 내부용 번호 {sn} 로 바꿀까요?",
                                ok="바꿈", ng="중지"):
                    raise Abort(f"보드의 출하용 시리얼 {old} 유지 — 중지")
                return ("internal", sn, f"내부용, 출하용 {old} 에서 바꿈(작업자 확인)"), f"{sn} 예정 (출하용 {old} 에서 바꿈)"
            return ("internal", sn, "내부용"), f"{sn} 예정 (내부용)"
        try:
            led = SN.Ledger(c["ledger"])
            how, sn = led.check(info.get("mac"), old)
            have = led.lookup(info.get("mac")) if how == "keep" else None
        except SN.SerialError as e:
            raise Abort(str(e))
        # A board numbered on another PC that this ledger does not know gets this PC's number, and the
        # operator is told; one this PC numbered differently keeps its own (keep rule, user 2026-12-07).
        moved = SN.is_product(old) and old != sn
        if how == "keep":
            text = f"{sn} (보드의 번호 유지 — 이 PC 의 이전 번호 {have} 는 버림)"
        elif how == "ledger":
            text = f"{sn} (이 PC 에서 이 보드에 준 번호" + (f", 보드의 {old} 에서 바뀜)" if moved else ")")
        else:
            text = f"합격하면 이 PC 번호({c['sn_start']}~)로 발급" + (f" — 보드의 {old} 에서 바뀜" if moved else "")
        return ("product", sn, how), text

    def s_serial(self, info, plan):
        """After the checks: the number goes to the ledger (product) and to the board."""
        c = self.conf
        mode, sn, how = plan
        old = info.get("serial") or ""
        if mode == "product":
            moved = SN.is_product(old)
            try:
                led = SN.Ledger(c["ledger"])
                have = led.lookup(info.get("mac"))
                sn, how = led.issue(info.get("mac"), c["operator"], c["sn_start"], board_sn=old,
                                    note=f"이전 번호 {old}" if moved else "")   # keep: the ledger writes its own
            except SN.SerialError as e:
                raise Abort(str(e))
            if how == "keep":
                note = f"보드의 번호 유지, 이 PC 의 이전 번호 {have} 는 버림"
                self.log(f"[jig] serial {sn} kept (this PC had {have} for this MAC)")
            how = {"ledger": "이 PC 의 기존 번호", "new": "새로 발급", "keep": None}[how] or note
            if moved and old != sn:
                how += f", 보드의 {old} 에서 바뀜"
                self.log(f"[jig] serial {old} -> {sn} (the board's number was not this PC's)")
        self.board.cmd("SN", sn)
        return sn, f"{sn} ({how})"

    def rtc_read(self):
        """(RTC seconds, PC monotonic time right after the answer)."""
        t = self.board.kv("TIME")
        if t.get("trusted") != "1":
            raise Abort(f"RTC 를 믿을 수 없음 (trusted {t.get('trusted')}, VL 또는 날짜 이상)")
        return int(t["rtc"]), time.monotonic()

    def rtc_window(self, secs):
        """The RTC's advance over secs of PC time -> (advance, PC seconds, last RTC, its PC time).
        The board's SNTP setting the RTC inside the window spoils it: measured once more."""
        b = self.board
        for _ in range(2):
            mark = len(b.lines)
            r0, m0 = self.rtc_read()
            time.sleep(secs)
            r1, m1 = self.rtc_read()
            if not any(SNTP_STEP in l for l in b.lines[mark:]):
                return r1 - r0, m1 - m0, r1, m1
        raise Abort("RTC 측정 중 보드의 SNTP 가 RTC 를 두 번 고침 — PC 시각(자동 맞춤)을 확인하세요")

    def s_time(self):
        """Sets the RTC to the PC time, then checks it runs at the PC's rate. Keeps the last reading
        as the anchor for the reboot check, minutes later."""
        b = self.board
        b.cmd("TIME", int(time.time()))
        adv, secs, r1, m1 = self.rtc_window(RTC_WINDOW_S)
        if abs(adv - secs) > RTC_WINDOW_TOL:
            raise Abort(f"RTC 가 {secs:.1f} s 동안 {adv} s 감 ({'멈춤' if adv < secs else '빠름'}) — "
                        f"RTC 크리스털(32.768 kHz)을 점검하세요")
        self.rtc_anchor = (r1, m1, len(b.lines))
        return f"RTC {secs:.1f} s 동안 {adv} s"

    def rtc_recheck(self):
        """The RTC set in "시각" has kept PC time until now (minutes: a slightly fast or slow RTC
        shows). Returns (problem or None, text).
        The board's SNTP sets the RTC when it is more than ~30 s from NTP. Its log line gives the RTC's
        error then; the anchor carried on by the PC gives the PC's own error at that moment: their
        difference is the RTC's drift (a good board stepped only because the PC clock is off). The
        check then goes on from the time SNTP set."""
        b = self.board
        r0, m0, mark = self.rtc_anchor
        notes = []
        for i in range(mark, len(b.lines)):
            s = re.search(r"SNTP: RTC was ([-+]?\d+) s off, set to (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", b.lines[i])
            if not s:
                continue
            ntp = calendar.timegm(time.strptime(s.group(2), "%Y-%m-%d %H:%M:%S")) - BOARD_UTC_OFFSET
            at = b.times[i]
            pc_err = r0 + (at - m0) - ntp
            drift = int(s.group(1)) - pc_err
            text = f"RTC {at - m0:.0f} s 동안 오차 {drift:+.0f} s (보드 SNTP 가 {s.group(1)} s 고침, PC 시계 {pc_err:+.0f} s)"
            if abs(drift) > RTC_LONG_TOL:
                return text, text
            notes.append(f"PC 시계 {pc_err:+.0f} s — 자동 맞춤 확인")
            r0, m0 = ntp, at
        r, m = self.rtc_read()
        err = (r - r0) - (m - m0)
        text = f"RTC {m - m0:.0f} s 동안 오차 {err:+.1f} s"
        return (text if abs(err) > RTC_LONG_TOL else None), ", ".join([text] + notes)

    def s_cali(self):
        """No CALI-DAT + values set: CAL (the CS5490 takes it at the reboot check). A block already
        there is kept (a re-calibrated board on its re-test). Returns the record's "vgain/igain"
        (what the reboot check expects) or "-"."""
        c = self.conf
        info = self.board.kv("INFO")
        if info.get("cali") == "1":
            if "vgain" not in info:   # firmware before CAL: presence only, nothing to check later
                return "-", "있음 (이 펌웨어는 값을 알려 주지 않음)"
            have = f"{info.get('vgain')}/{info.get('igain')}"
            set_ = f"{c['cal_vgain']}/{c['cal_igain']}"
            note = "" if not c["cal_vgain"] or have == set_ else f" — 설정값 {set_} 과 다름, 덮어쓰지 않음"
            return have, f"있음 {have} (유지){note}"
        if not c["cal_vgain"]:
            return "-", "없음 (주입값 미설정 — 기록만)"
        _, text = self.board.cmd("CAL", c["cal_vgain"], c["cal_igain"])
        kv = B.parse_kv(text)
        got = f"{kv.get('vgain')}/{kv.get('igain')}"
        if got != f"{c['cal_vgain']}/{c['cal_igain']}":
            raise Abort(f"교정값 주입 결과가 다름: {text}")
        return got, f"주입 {got} (재부팅 후 적용)"

    def s_hw(self):
        h = self.board.kv("HW")
        bad = []
        if int(h["flash"]) != FLASH_SIZE:
            bad.append(f"flash {int(h['flash']) // 1024} KB")
        if h["fs"] != "1" or int(h["fs_part"]) != FS_PART_SIZE:
            bad.append(f"LittleFS mount {h['fs']} part 0x{int(h['fs_part']):x}")
        if h["nvs"] != "1":
            bad.append("NVS")
        if h["at24"] != "1":
            bad.append("AT24 EEPROM")
        if h["ioexp"] != "1":
            bad.append("IO 확장기")
        if h["reset"] in BAD_RESETS:
            bad.append(f"리셋 원인 {h['reset']}")
        if bad:
            raise Abort("보드 자원: " + ", ".join(bad))
        return (f"ESP32-S3 v{h['chip']} flash {int(h['flash']) // 1048576} MB, FS {int(h['fs_used']) // 1024}/"
                f"{int(h['fs_size']) // 1024} KB, NVS {h['nvs_used']}/{h['nvs_total']}, AT24·IO 확장기 OK, "
                f"heap {int(h['heap']) // 1024} KB (최소 {int(h['heap_min']) // 1024}), reset {h['reset']}")

    def s_rating(self, rec):
        """SW1-2 as the firmware read it at this boot -> rating and model name (user 2026-11-09).
        CURRENT puts the web setting back to the rating (a re-tested board may have a lower one)."""
        info = self.board.kv("INFO")
        if info.get("sw2") not in SW2_RATING:
            raise Abort(f"SW1-2 위치를 읽지 못함 (INFO sw2={info.get('sw2')})")
        amps, model = SW2_RATING[info["sw2"]]
        name = urllib.parse.unquote(info.get("model_name", ""))
        if info.get("rated") != amps or name != model:
            raise Abort(f"SW1-2 {'ON' if info['sw2'] == '1' else 'OFF'} 인데 정격 {info.get('rated')} A, 모델명 {name}"
                        f" (기대 {amps} A {model}) — 스위치를 검사 중에 바꿨으면 보드를 리셋하고 다시 검사")
        ok, text = self.board.cmd("CURRENT", amps, expect_ok=False)
        if not ok:
            raise Abort(f"웹 최대 전류를 정격으로 맞추지 못함: {text}")
        rec["current"], rec["model"] = amps, model
        return f"SW1-2 {'ON' if info['sw2'] == '1' else 'OFF'} → {amps} A, {model}"

    def s_switch(self):
        info = self.board.kv("INFO")
        return f"SW1-1 {'ON' if info['sw1'] == '1' else 'OFF'}, SW1-2 {'ON' if info['sw2'] == '1' else 'OFF'} (기록)"

    def s_lcd(self):
        for n, name in ((0, "빨강"), (1, "초록"), (2, "파랑"), (3, "흰색")):
            self.say(f"LCD: {name}")
            self.board.cmd("LCD", n)
            time.sleep(1.2)
        self.board.cmd("LCD", "BANNER")
        if not self.ask("LCD 가 빨강 → 초록 → 파랑 → 흰색으로 바뀌고 지금 FACTORY MODE 가 보이나요? (깨진 점·줄 없음)"):
            raise Abort("LCD 불량")
        return "작업자 확인"

    def s_buzzer(self):
        self.board.cmd("BUZZER", timeout=5)
        if not self.ask("부저가 세 번 울렸나요?"):
            raise Abort("부저 불량")
        return "작업자 확인"

    def s_rfid(self):
        seq0 = int(self.board.kv("RFID")["seq"])
        got = self.wait_for("아무 카드나 리더에 대세요.", lambda: (lambda r: r if int(r["seq"]) > seq0 else None)(
            self.board.kv("RFID")))
        if not got:
            raise Abort("카드를 읽지 못함(작업자 중지)")
        return got["tag"]

    def s_meter(self):
        # the first samples after boot read 0 V / 0 C until the averages fill
        d = self.wait_for("계량 값을 읽는 중…", lambda: (lambda d: d if float(d["volt"]) > 0 and float(d["temp"]) != 0
                                                         else None)(self.board.kv("DIAG")), 15) or self.board.kv("DIAG")
        v, t = float(d["volt"]), float(d["temp"])
        if not VOLT_RANGE[0] <= v <= VOLT_RANGE[1]:
            raise Abort(f"전압 {v} V (범위 {VOLT_RANGE})")
        if t == 0 or not TEMP_RANGE[0] <= t <= TEMP_RANGE[1]:
            raise Abort(f"온도 {t} °C")
        return f"{v} V, {t} °C"

    def diag_until(self, text, cond, timeout=None):
        got = self.wait_for(text, lambda: (lambda d: d if cond(d) else None)(self.board.kv("DIAG")), timeout)
        if not got:
            d = self.board.kv("DIAG")
            raise Abort(f"{'작업자 중지' if timeout is None else '시간 초과'} — pilot {d['pilot']} relay {d['relay']} acline {d['acline']} tx {d['tx']}")
        return got

    def s_pilot(self, state, text):
        d = self.diag_until(text, lambda d: d["pilot"] == state)
        return f"pilot {d['pilot']} high {d['high']} low {d['low']}"

    def s_pilot_b(self):
        # B: authorized (free-mode test tag), PWM on. The transaction id comes at C, as v1.1.1
        # (WAIT_AUTHORIZATION -> startTransaction on STATE_C) - not here.
        d = self.diag_until("CP 시뮬레이터를 B(차량 연결)로 두세요.",
                            lambda d: d["pilot"] == "B" and d["out"] == "PWM")
        amps = int(d["amps"])
        duty = amps / 0.6
        if not self.ask(f"시뮬레이터의 PWM 듀티가 약 {duty:.1f} % ({amps} A) 인가요?"):
            raise Abort("PWM 듀티 불일치")
        return f"PWM {amps} A ({duty:.1f} %)"

    def s_pilot_c(self):
        d = self.diag_until("CP 시뮬레이터를 C(충전 요청)로 두세요.",
                            lambda d: d["pilot"] == "C" and int(d["tx"]) >= 0 and d["relay"] == "1"
                            and d["acline"] == "0x02")
        return f"tx {d['tx']}, relay 닫힘 acline {d['acline']}, {d['volt']} V {d['amp']} A"

    def s_relay_open(self):
        d = self.diag_until("CP 시뮬레이터를 A(케이블 분리)로 두세요.",
                            lambda d: d["pilot"] == "A" and d["relay"] == "0" and d["acline"] == "0x00" and int(d["tx"]) < 0)
        return f"relay 열림 acline {d['acline']}"

    def s_gfi(self):
        # The jig passes a DC test current through the RCD window while its button is held
        # (user, 2026-11-13). gfi = the firmware's GFI flag: set on the IO48 rising edge, cleared
        # 1 s after the line is low again.
        if self.board.kv("DIAG")["gfi"] != "0":
            raise Abort("버튼을 누르기 전부터 누설 감지(gfi=1)")
        d = self.diag_until("지그의 누설 시험 버튼을 누르세요.", lambda d: d["gfi"] == "1")
        self.diag_until("누설 시험 버튼을 놓으세요.", lambda d: d["gfi"] == "0")
        return f"감지(relay {d['relay']}), 해제"

    def s_estop(self):
        self.diag_until("비상정지 버튼을 누르세요.", lambda d: d["estop"] == "1")
        self.diag_until("비상정지 버튼을 풀어 주세요.", lambda d: d["estop"] == "0")
        return "눌림·해제 감지"

    def s_defnet(self):
        """DEFNET is saved now and used from the next boot (firmware). Returns whether the board booted
        with another default SSID: then it reboots before the Wi-Fi step (user, 2026-12-07), or it would
        look for the old network there. Only the SSID is compared (INFO does not show the password)."""
        b, c = self.board, self.conf
        _, t = b.cmd("INFO")
        m = re.search(r" default_ssid=(.*?) web_user=", t)   # an SSID may hold spaces
        was = m.group(1) if m else None
        b.cmd("DEFNET", c["def_ssid"], c["def_pass"])
        if was == c["def_ssid"]:
            return False, c["def_ssid"]
        return True, f"{c['def_ssid']} (보드는 {was or '?'} 로 부팅함 — Wi-Fi 전에 재부팅)"

    def s_defnet_reboot(self):
        self.reboot_factory(f"기본 SSID '{self.conf['def_ssid']}' 적용 — 재부팅 중…")
        return "재부팅"

    def s_wifi(self, ssid, password):
        b = self.board
        if ssid:
            b.cmd("WIFI", "SET", ssid, password)
            want = lambda w: w["connected"] == "1" and w["default"] == "0"
            text = f"고객 Wi-Fi '{ssid}' 접속 대기… (시험 AP 를 켜 두세요)"
        else:
            b.cmd("WIFI", "CLEAR")
            want = lambda w: w["connected"] == "1" and w["default"] == "1"
            text = f"기본 SSID '{self.conf['def_ssid']}' 접속 대기… (시험 AP 를 켜 두세요)"
        # no limit either: the operator may have to switch the test AP on (2026-12-07)
        w = self.wait_for(text, lambda: (lambda w: w if want(w) else None)(b.kv("WIFI", "STATUS")), every=2,
                          hint_after=90)
        if not w:
            raise Abort("Wi-Fi 접속 실패(작업자 중지)")
        # Radio check once joined: the scan is refused while the station joins or in SoftAP-only mode.
        target = ssid or self.conf["def_ssid"]
        n = 0
        for _ in range(3):
            ok, t = b.cmd("WIFI", "SCAN", target, timeout=15, expect_ok=False)
            n = int(B.parse_kv(t).get("n", 0))
            if ok and n > 0:
                break
            time.sleep(2)
        rssi = int(w["rssi"])
        if not ssid:
            b.cmd("WIFI", "CLEAR")   # the user network stays empty for shipping
        if n == 0:
            raise Abort("Wi-Fi 스캔: 주변 AP 를 찾지 못함 (안테나·RF 확인)")
        if rssi < WIFI_RSSI_MIN:
            raise Abort(f"Wi-Fi 신호 약함: '{target}' {rssi} dBm < {WIFI_RSSI_MIN} dBm (안테나 확인)")
        return f"{w['ssid']} {w['ip']} {rssi} dBm, 스캔 AP {n} 개"

    def s_card(self, n):
        """The firmware waits 30 s for a card (CARDREG). With no card the jig opens the wait again,
        until a card or [불합격(중지)] (production, 2026-12-07). The stop takes effect at once: the
        jig stops waiting for the answer (the firmware has no command to cut its wait short; the
        board is failed and closed, and a retest clears its cards at CLEAN)."""
        while not self.answer.empty():
            self.answer.get()
        stopped = []

        def stop():
            while not self.answer.empty():
                if self.answer.get() == "NG":
                    stopped.append(True)
            return bool(stopped)

        text = f"제품에 넣을 카드 {n} 을 리더에 대세요."
        t0 = time.time()
        while True:
            self.say(text if time.time() < t0 + SLOW_HINT_S else
                     f"{text}\n({SLOW_HINT_S} 초 넘게 기다리는 중 — 멈추려면 [불합격(중지)])", None, "불합격(중지)")
            try:
                # the first answer "CARDREG WAIT" only says the wait is open
                ok, ans = self.board.cmd("CARDREG", timeout=45, expect_ok=False, skip="WAIT", cancel=stop)
            except B.Cancelled:
                self.say("…")
                raise Abort(f"카드 {n} 등록: 작업자 중지")
            if stop():   # pressed as the answer came: the stop wins
                self.say("…")
                raise Abort(f"카드 {n} 등록: 작업자 중지 ({ans})")
            if ok:
                self.say("…")
                return B.parse_kv(ans).get("tag", "?")
            if ans.startswith("CARDREG Timeout") or ans.startswith("CARDREG no answer"):
                continue
            if ans.startswith("CARDREG AlreadyRegistered"):
                text = f"이미 등록된 카드입니다. 제품에 넣을 다른 카드 {n} 을 리더에 대세요."
                continue
            self.say("…")
            raise Abort(f"카드 {n} 등록 실패: {ans}")

    def reboot_factory(self, text):
        """EXIT, the ESP-ROM banner, back into factory mode; fails on the CS5490 reset warnings.
        Returns (INFO, index of the first line of this boot)."""
        b = self.board
        mark = len(b.lines)
        b.cmd("EXIT", timeout=5)
        self.say(text)
        if not b.wait_line(lambda l: "ESP-ROM" in l, 10):
            raise Abort("재부팅 배너(ESP-ROM)가 보이지 않음")
        try:
            b.enter_factory(reset=False)
        except B.JigError:
            self.meter_reset_check(mark)
            raise
        self.meter_reset_check(mark)
        return b.kv("INFO"), mark

    def s_final(self, rec, cust_ssid):
        """Everything but the serial survives a reboot (the number comes after this, 2026-12-07).
        Stays in factory mode for SN."""
        cali = rec["cali"]
        b = self.board
        info, mark = self.reboot_factory("재부팅 확인 중…")
        c = self.conf
        problems = []
        if info.get("current") != rec["current"] or info.get("rated") != rec["current"]:
            problems.append(f"current {info.get('current')} / rated {info.get('rated')}")
        model = rec["model"]
        if urllib.parse.unquote(info.get("model_name", "")) != model:
            problems.append(f"model {urllib.parse.unquote(info.get('model_name', ''))}")
        if info.get("cards") != "2":
            problems.append(f"cards {info.get('cards')}")
        if info.get("history") != "0":
            problems.append(f"history {info.get('history')}")
        if info.get("free") != "0":
            problems.append("free mode")
        if info.get("web_user") != c["web_user"]:
            problems.append(f"web user {info.get('web_user')}")
        # INFO prints the SSID as it is: only its first word survives the key=value split
        if info.get("user_ssid") != (cust_ssid.split(" ")[0] if cust_ssid else "-"):
            problems.append(f"Wi-Fi {info.get('user_ssid')}")
        if cali != "-":
            # AT24 kept it, and the CS5490 got it at this boot: cs5490_v111.cpp reads the gains back
            # ("Igain 0x.. Vgain 0x.. ...", "<- readback differs" on a mismatch).
            if f"{info.get('vgain')}/{info.get('igain')}" != cali:
                problems.append(f"CALI-DAT {info.get('vgain')}/{info.get('igain')}")
            v, i = cali.split("/")
            meter = [l for l in b.lines[mark:] if "cs5490: Igain" in l]
            if not meter or f"Igain {i} Vgain {v}" not in meter[-1] or "readback differs" in meter[-1]:
                problems.append("CS5490 교정값 " + (meter[-1].split("cs5490: ")[-1] if meter else "로그 없음"))
        rtc_bad, rtc_text = self.rtc_recheck()
        if rtc_bad:
            problems.append(rtc_bad + " — RTC 크리스털(32.768 kHz)을 점검하세요")
        if problems:
            raise Abort("재부팅 후 값이 다름: " + ", ".join(problems))
        return f"{info['current']} A, {model}, cards 2, history 0, {rtc_text}"

    def s_serial_reboot(self, sn):
        """The number survives a reboot; then the board restarts in normal mode."""
        info, _ = self.reboot_factory("번호 확인 중…")
        if info.get("serial") != sn:
            raise Abort(f"재부팅 후 시리얼 {info.get('serial')} ≠ {sn}")
        self.board.cmd("EXIT", timeout=5)
        return f"serial {sn}, 일반 모드로 재부팅"


class Steps:
    """Runs one step: tree row, OK/NG, the value shown. A step returns its value (or (data, value))."""

    def __init__(self, jig, rec):
        self.jig = jig
        self.rec = rec
        self.done = []

    def run(self, name, fn):
        iid = f"s{len(self.done)}"
        self.jig.events.put(("add", iid, name))   # the tree belongs to the GUI thread
        self.jig.events.put(("step", iid, "RUN", ""))
        try:
            r = fn()
        except Exception as e:
            self.jig.events.put(("step", iid, "NG", str(e)))
            self.done.append(f"{name}:NG")
            raise
        data, value = r if isinstance(r, tuple) else (r, r)
        self.jig.events.put(("step", iid, "OK", str(value)))
        self.done.append(f"{name}:OK")
        return data

    def summary(self):
        return "; ".join(self.done)


if __name__ == "__main__":
    if B.WINDOWS:   # sharp text on a scaled display
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    Jig().mainloop()
