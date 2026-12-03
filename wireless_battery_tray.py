"""
无线设备电量托盘 (Wireless Battery Tray)
=========================================
监控三款 2.4G 设备的电量，鼠标悬停托盘图标即可查看：
  - Akko S9 Ultra 耳机  (GTAI dongle, VID 0x36EB PID 0x1087)
  - 灵豹 K98 键盘       (Compx/BY 方案, VID 0x3554 PID 0xFA09)
  - 罗技 G304 鼠标      (LIGHTSPEED 接收器, VID 0x046D PID 0xC53F)

  协议说明：
  Akko : 发 output report [0x02,0x12,0x01,0x00...] + 校验尾 71 12，
         响应 [02 12 01 00 <电量%>] （响应尾为设备计算，无需校验）
  K98  : 走 output report 0x13（usage page 0xFF02），帧格式 [13 cmd ... checksum]，
         校验 = 前面所有字节求和取低 8 位。
         设备每约 11 秒自发推送一帧 [13 0A 01 00 04 05 <电量%> <标志> ...]，
         发 cmd 0x05 可以让它立刻补发一帧（比死等推送快得多）。
         04 05 是固定值（充电前后都不变），不是电压；第 6 字节是百分比电量，
         第 7 字节 bit4(0x10)=充电中、0x01=放电（2026-12-03 插线实测：
         充电 90 秒内电量 49%→52%，标志始终 0x10）。
         注意：feature report 0x06（0xFF04）三个 0x64 是固件固定参数，不是电量，
         照它读会永远显示 100%。
  G304 : HID++ 2.0 标准电池特性 0x1000（BATTERY_LEVEL_STATUS），
         鼠标深度休眠/关机时接收器报 UNKNOWN_DEVICE，显示为离线
"""
import ctypes
import os
import sys
import threading
import time

import hid
from PIL import Image, ImageDraw, ImageFont
import pystray

import autostart
import sakura

# WinUI3 (Microsoft.UI.Xaml) shared UI shell. The old fluent_shell.py copy
# stays in this folder as a backup but is no longer imported.
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parent.parent.parent))
from winui3_ui import FluentShell  # noqa: E402

# ----------------------------- 配置 -----------------------------
POLL_INTERVAL = 30          # 正常轮询间隔（秒）
FAST_INTERVAL = 8           # 有设备读不到时的快速重试间隔（秒）
AKKO_VID, AKKO_PID = 0x36EB, 0x1087
KB_VID, KB_PID = 0x3554, 0xFA09
LOGI_VID, LOGI_PID = 0x046D, 0xC53F

APP_NAME = "WirelessBatteryTray"

# 最近一次有效读数落盘，重启/开机后先显示「休眠 · 上次时间」而不是干巴巴的「离线」
CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                         "WirelessBatteryTray")
CACHE_PATH = os.path.join(CACHE_DIR, "last_readings.json")


# ----------------------------- 运行日志 -----------------------------
# 写到 %TEMP%\WirelessBatteryTray.log，排查「读不到/显示离线」时先看这里
LOG_PATH = os.path.join(os.environ.get("TEMP") or ".", "WirelessBatteryTray.log")


def log(msg):
    try:
        # 超过 400 KB 就重开一个，避免长期运行把日志撑爆
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 400 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def load_cache():
    try:
        import json
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return {k: (int(v[0]), float(v[1])) for k, v in raw.items()
                if isinstance(v, list) and len(v) == 2}
    except Exception:
        return {}


def save_cache(cache):
    try:
        import json
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({k: [v[0], v[1]] for k, v in cache.items()}, f)
        os.replace(tmp, CACHE_PATH)
    except Exception:
        pass


# ----------------------------- 通用 HID 工具 -----------------------------

def find_path(vid, pid, usage_page, usage):
    for d in hid.enumerate(vid, pid):
        if d["usage_page"] == usage_page and d["usage"] == usage:
            return d["path"]
    return None


def open_fresh(vid, pid, usage_page, usage):
    """每次都重新枚举并打开一个新句柄。

    刻意不长期持有句柄：设备休眠/重连/系统睡眠恢复后，旧句柄会失效，
    继续读写容易在 hidapi 的 C 层直接崩掉（Python 层捕获不到）。
    打开开销是毫秒级，30 秒一轮完全无感。
    """
    path = find_path(vid, pid, usage_page, usage)
    if not path:
        return None
    try:
        d = hid.device()
        d.open_path(path)
        d.set_nonblocking(1)
        return d
    except Exception:
        return None


def close_safe(dev):
    try:
        dev.close()
    except Exception:
        pass


def drain(dev, secs=0.05):
    out = []
    end = time.time() + secs
    while time.time() < end:
        try:
            r = dev.read(128)
        except OSError:
            break
        if r:
            out.append(bytes(r))
        else:
            time.sleep(0.002)
    return out

# ----------------------------- Akko S9 -----------------------------
AKKO_QUERY = bytes([0x02, 0x12, 0x01]) + bytes(59) + bytes.fromhex("7112")  # 64 字节


class AkkoReader:
    name = "Akko S9 耳机"

    def __init__(self):
        self.dev = None
        self.fails = 0      # 连续失败次数，超过阈值强制重连
        self.last = None    # 上次成功读数，只在这个值变化时写日志

    def read(self):
        dev = open_fresh(AKKO_VID, AKKO_PID, 0x008C, 0x0001)
        if not dev:
            self.fails += 1
            log("AKKO: 找不到接口 (fails=%d)" % self.fails)
            return None, "未连接"
        try:
            for _ in range(20):
                try:
                    dev.write(AKKO_QUERY)
                except Exception as e:
                    log("AKKO: 写入失败 %s" % e)
                    break
                for r in drain(dev, 0.08):
                    # 耳机没开/刚连上时 dongle 会先回一帧电量 0，那是「还没测出来」，
                    # 直接拿 0 会把樱花染红，所以丢掉继续等
                    if len(r) >= 5 and r[1] == 0x12 and r[2] == 0x01 and r[4] > 0:
                        self.fails = 0
                        if r[4] != self.last:
                            log("AKKO: 电量 %d%%" % r[4])
                            self.last = r[4]
                        return r[4], "电量"
            self.fails += 1
            log("AKKO: 无响应 (fails=%d)" % self.fails)
            return None, "无响应"
        finally:
            close_safe(dev)

# ----------------------------- 灵豹 K98 -----------------------------
def kb_frame(cmd):
    """构造 19 字节命令帧：13 <cmd> 00*16 <sum8>。"""
    body = bytes([0x13, cmd]) + bytes(16)
    return body + bytes([sum(body) & 0xFF])


KB_TRIGGER = kb_frame(0x05)      # 状态查询，设备收到后会顺带推一帧电量


class K98Reader:
    name = "灵豹 K98 键盘"
    TRIES = 2        # 触发轮数
    WAIT = 2.0       # 每轮等推送帧的时长（秒）；别调太长，免得白刷设备

    def __init__(self):
        self.fails = 0
        self.last = None

    def read(self):
        dev = open_fresh(KB_VID, KB_PID, 0xFF02, 0x0002)
        if not dev:
            self.fails += 1
            log("K98: 找不到接口 (fails=%d)" % self.fails)
            return None, "未连接"
        try:
            # 读写必须共用同一个句柄：两个句柄同时读会让推送帧被另一个句柄吞掉
            best = None
            charging = False
            for _ in range(self.TRIES):
                drain(dev, 0.02)        # 清掉上一轮的残留帧
                try:
                    dev.write(KB_TRIGGER)
                except Exception as e:
                    log("K98: 写入失败 %s" % e)
                    break
                for r in drain(dev, self.WAIT):
                    # 13 0A 01 00 04 <类型位> <载荷> <标志> ...
                    # r[5] 是消息类型位，必须先认它再决定 r[6] 怎么解释
                    #   (mchose.md §1.3 血泪教训)：
                    #   0x05 = 电量推送 → r[6] 是电量%，r[7] bit4 = 充电中
                    #   0x02 = 设备状态通知 → r[6] 是 payload，不是电量！
                    # 旧代码不看 r[5]，把 13 0A ... 04 02 01 的 payload 0x01
                    # 当成 1% 电量上报，2026-12-03 11:36 误报过一次。
                    if len(r) > 7 and r[0] == 0x13 and r[1] == 0x0A and r[5] == 0x05:
                        pct = r[6]
                        if 1 <= pct <= 100:
                            best = pct
                            charging = bool(r[7] & 0x10)
                            break
                if best is not None:
                    break
            if best is not None:
                self.fails = 0
                note = "充电中" if charging else "电量"
                if (best, note) != self.last:
                    log("K98: 电量 %d%% %s" % (best, note))
                    self.last = (best, note)
                return best, note
            self.fails += 1
            log("K98: 未收到电量帧 (fails=%d)" % self.fails)
            return None, "休眠"
        finally:
            close_safe(dev)

# ----------------------------- 罗技 G304 (HID++ 2.0) -----------------------------

class G304Reader:
    name = "罗技 G304 鼠标"
    SW_ID = 0x0E          # 与 G HUB 一致，避免 software_id 冲突

    def __init__(self):
        self.dev = None
        self.feat_idx = None
        self.fails = 0
        self.last = None

    def _open(self):
        # 关键：HID++ 长报文 (report 0x11, 20 字节) 只能写到 usage 0x0002 的接口
        self.dev = open_fresh(LOGI_VID, LOGI_PID, 0xFF00, 0x0002)
        return self.dev

    def _req(self, di, feature_index, function, params=b"", wait=0.3):
        """发送 20 字节长报文并等匹配的回复。"""
        body = bytes([0x11, di, feature_index, (function << 4) | self.SW_ID]) + bytes(params)
        pkt = (body + bytes(20))[:20]
        try:
            # 清掉残留
            for _ in range(20):
                if not self.dev.read(128):
                    break
            self.dev.write(pkt)
        except Exception:
            return None
        end = time.time() + wait
        while time.time() < end:
            try:
                r = self.dev.read(128)
            except OSError:
                return None
            if r:
                b = bytes(r)
                # 必须同时匹配 feature index 和 function，只认 device index 太松：
                # 鼠标移动/点击时主动推上来的 HID++ 事件帧也是 0x11 + 同一个 di，
                # 被当成查询响应就会把事件载荷误读成电量。
                if (len(b) >= 7 and b[0] == 0x11 and b[1] == di
                        and b[2] == feature_index and (b[3] >> 4) == function):
                    return b
            time.sleep(0.004)
        return None

    def read(self):
        try:
            if not self._open():
                self.fails += 1
                return None, "未连接"
            # 设备可能不在 1 号槽位，逐个探测电池特性 0x1000
            for di in list(range(1, 7)) + [0xFF]:
                if self.feat_idx is None:
                    r = self._req(di, 0x00, 0x00, (0x10, 0x00))  # root getFeature(0x1000)
                    if not r or r[3] == 0x8F or not r[4]:
                        continue
                    self.feat_idx = r[4]
                r = self._req(di, self.feat_idx, 0x00)
                if not r or r[3] == 0x8F:
                    continue
                level = r[4]
                # HID++ 2.0 0x1000 的响应是三个字节:
                #   [4] discharge_level  当前电量（粗粒度百分比）
                #   [5] next_level       下一个更低的电量阈值 —— 不是状态！
                #   [6] status           0=放电 1=充电中 2=接近充满 3=已充满
                # 原来把 r[5] 当状态：当前帧 5a 32 00 里 0x32=50 是下一档阈值，
                # 若它恰好是 1 或 2 就会被误判成「充电中」。
                status = r[6] if len(r) > 6 else 0
                if 0 <= level <= 100:
                    self.fails = 0
                    note = {0: "电量", 1: "充电中", 2: "接近充满",
                            3: "已充满", 4: "慢速充电"}.get(status, "电量")
                    if (level, note) != self.last:
                        log("G304: 电量 %d%% %s" % (level, note))
                        self.last = (level, note)
                    return level, note
            self.feat_idx = None
            self.fails += 1
            log("G304: 设备不在线 (fails=%d)" % self.fails)
            return None, "鼠标离线"
        except Exception as e:
            return None, f"错误 {e}"
        finally:
            if self.dev is not None:
                close_safe(self.dev)
                self.dev = None

# ----------------------------- 电量状态聚合 -----------------------------

READERS = [AkkoReader(), K98Reader(), G304Reader()]


def read_all():
    results = []
    for rd in READERS:
        try:
            v, s = rd.read()
        except Exception as e:
            v, s = None, f"错误 {e}"
        results.append((rd.name, v, s))
    return results

# ----------------------------- 托盘图标（樱花） -----------------------------

def make_icon(percents):
    """樱花图标；花瓣颜色随最低电量变化（粉/枯黄/红/灰）。"""
    return sakura.make_icon(percents, size=64)

# ----------------------------- 主应用 -----------------------------

class App:
    def __init__(self):
        self.state = []          # [(name, val, status)]
        self.cache = load_cache()   # name -> (val, timestamp) 最近一次成功读数（跨重启保留）
        self.lock = threading.Lock()
        self.icon = None
        self.win = None
        self.shell = None
        self.lbls = []
        self.foot = None
        self.last_update = None
        self.ui_thread = None
        self._ui_snapshot = None
        # 窗口常驻 + 按需刷新: 不再用 40ms 定时器轮询事件标志
        self._show_requested = False
        self._want_exit = False          # 托盘线程置位, 由 UI 线程心跳执行关窗
        self.window_only = "--window" in sys.argv[1:]
        self._visible = False
        self._data_version = 0
        self._rendered = {}
        self._rendered_rows = 0
        self._rendered_version = -1
        self._last_tray_state = None
        self.startup_mode = autostart.startup_mode()

        self.tray = pystray.Icon(
            APP_NAME,
            icon=make_icon([]),
            title="无线设备电量 · 正在读取…",
            menu=pystray.Menu(
                pystray.MenuItem("显示电量详情", self.show_window, default=True),
                pystray.MenuItem("立即刷新", self.request_refresh),
                pystray.MenuItem(
                    lambda _: f"开机自动启动 · {autostart.describe(self.startup_mode)}",
                    self.toggle_startup,
                    checked=lambda _: self.startup_mode is not None,
                ),
                pystray.MenuItem("退出", self.quit),
            ),
        )

    # ---- 轮询 ----
    def poll_once(self):
        res = read_all()
        now = time.time()
        changed = False
        with self.lock:
            out = []
            for name, v, s in res:
                if isinstance(v, int):
                    if self.cache.get(name, (None,))[0] != v:
                        changed = True
                    self.cache[name] = (v, now)
                    out.append((name, v, s))
                    continue
                # 这一轮没读到：6 小时内回落到最后一次真实读数，标记「休眠」
                hit = self.cache.get(name)
                if hit and now - hit[1] < 6 * 3600:
                    val, ts = hit
                    stamp = time.strftime("%H:%M", time.localtime(ts))
                    out.append((name, val, "休眠 · %s" % stamp))
                else:
                    out.append((name, None, "离线"))
            self.state = out
            self.last_update = time.strftime("%H:%M:%S")
        if changed:
            save_cache(self.cache)
        self.update_tray()

    def poll_loop(self):
        # 开机自启时先等一会儿：刚进桌面 USB 接收器可能还没枚举完，
        # 立刻读会全部显示「离线」。托盘图标已经出来了，只是稍晚出数字。
        if autostart.is_startup_launch():
            time.sleep(autostart.DELAY_SEC)
        n = 0
        while True:
            n += 1
            self.poll_once()
            # 只要有设备没读到，就用更短的间隔重试，尽快自愈
            with self.lock:
                missing = any(not isinstance(v, int) for _, v, _ in self.state)
            if missing:
                log("轮询 #%d: 有设备未读到，%d 秒后重试" % (n, FAST_INTERVAL))
            time.sleep(FAST_INTERVAL if missing else POLL_INTERVAL)
            if quit_flag:
                break

    def update_tray(self):
        with self.lock:
            res = list(self.state)
            last_update = self.last_update
            changed = res != self._last_tray_state
            if changed:
                self._last_tray_state = res
        self._ui_snapshot = (res, last_update)
        self._data_version += 1
        if not changed:
            return
        # Windows 托盘 tooltip 是单行，用短名拼接
        short = {"Akko S9 耳机": "耳机", "灵豹 K98 键盘": "键盘", "罗技 G304 鼠标": "鼠标"}
        parts = []
        for name, v, s in res:
            key = short.get(name, name)
            parts.append(f"{key} {v}%" if isinstance(v, int) else f"{key} {s}")
        title = "  |  ".join(parts)
        try:
            self.tray.title = title
            self.tray.icon = make_icon(res)
        except Exception:
            pass

    # ---- 详情窗口 (Win11 Fluent: 每设备一张卡片 + 电量条) ----
    def show_window(self, *_):
        """托盘点击: 窗口常驻, 只是隐藏/显示, 不再每次重建整个界面。"""
        self._show_requested = True
        if self.ui_thread is None or not self.ui_thread.is_alive():
            self.ui_thread = threading.Thread(
                target=self._run_window, name="BatteryWindow", daemon=True)
            self.ui_thread.start()

    def preload_window(self):
        """启动后预先建好窗口(隐藏), 第一次点托盘也能立刻出来。"""
        if self.win is not None:
            return
        if self.ui_thread is not None and self.ui_thread.is_alive():
            return
        self.ui_thread = threading.Thread(
            target=self._run_window, name="BatteryWindow", daemon=True)
        self.ui_thread.start()

    def _run_window(self):
        """WinUI3 UI 线程: 预建窗口并隐藏, 托盘线程只置标志不碰控件。"""
        try:
            icon = sakura.draw_sakura(64)
        except Exception:
            icon = None
        try:
            # Application.start() 在构造里接管当前线程, 不再返回, 所以
            # 原来放在构造之后的初始化全部挪到 on_ready 回调里。
            FluentShell(
                title="无线设备电量", app_name="电量",
                subtitle="无线设备电量详情",
                pages=[("dev", "设备电量", "每 30 秒自动刷新"),
                       ("about", "说明", "托盘菜单里可开启开机自启")],
                width=560, height=600, mode="system", icon=icon,
                builder=self._build_window,
                on_ready=self._on_window_ready,
                start_hidden=True)
        except Exception as e:
            log("窗口线程异常: %r" % (e,))
            self.win = None
            self.shell = None

    def _on_window_ready(self, shell):
        self.shell = shell
        self.win = shell.root
        self.win.protocol("WM_DELETE_WINDOW", self._hide_window)
        self._rendered.clear()
        self._rendered_rows = 0
        self._rendered_version = -1
        self._refresh_labels()        # 先填好内容再显示, 避免白屏一闪
        shell.hide_window()
        self.win.after(60, self._ui_tick)

    def _ui_tick(self):
        """低频心跳: 平时 250ms 一次只看两个标志, 点开窗口后提速到 110ms。"""
        win = self.win
        if win is None:
            return
        # 退出请求只能在这里执行: 这是 WinUI3 UI 线程, 只有它能安全关窗。
        # 托盘线程直接调 WinRT 控件会把命令投给 UI 线程并等回执, 会死锁。
        if self._want_exit:
            try:
                win.destroy()
            except Exception:
                pass
            return                      # 不再调度, mainloop 结束后线程自然退出
        if self._show_requested:
            self._show_requested = False
            try:
                win.deiconify()
                win.lift()
                win.focus_force()
                self._visible = True
            except Exception:
                pass
        if self._data_version != self._rendered_version:
            self._rendered_version = self._data_version
            self._refresh_labels()
        # 可见时 110ms(操作跟手), 隐藏时 250ms(点开窗口的响应上限, 开销可忽略)
        try:
            win.after(110 if self._visible else 250, self._ui_tick)
        except Exception:
            pass

    def _hide_window(self):
        """关闭按钮只隐藏: 下次点托盘秒开, 也不丢当前页面。

        --window 模式没有托盘图标, 隐藏了就再也叫不出来(只剩任务管理器),
        这种情况直接销毁窗口让进程退出。
        """
        self._visible = False
        if self.window_only:
            try:
                self.win.destroy()
            except Exception:
                pass
            return
        try:
            self.win.withdraw()
        except Exception:
            pass

    def _build_window(self, app):
        """每个设备一张卡片: 名称 + 电量文字 + 电量条。"""
        p = app.page("dev")
        self.lbls = []
        rows = max(3, len(self.state))
        for _ in range(rows):
            c = app.card(p, padding=12)
            c.pack(fill="x", padx=24, pady=8)
            name_l = app.label(c, text="", font=app.f_h2, role="text")
            name_l.pack(fill="x", padx=20, pady=(10, 2))
            val_l = app.label(c, text="", font=app.f_body, role="sub")
            val_l.pack(fill="x", padx=20, pady=(0, 6))
            pg = app.progress(c)
            pg.pack(fill="x", padx=20, pady=(0, 12))
            self.lbls.append((name_l, val_l, pg))

        bar = app.hbox(p, style="Page.TFrame")
        bar.pack(fill="x", padx=24, pady=4)
        app.btn(bar, "立即刷新", self.request_refresh).pack(side="left")

        self.foot = app.label(p, text="", font=app.f_small, role="sub", bg="bg")
        self.foot.pack(fill="x", padx=28, pady=(6, 12))

        p2 = app.page("about")
        ca = app.card(p2, "说明")
        ca.pack(fill="x", padx=24, pady=6)
        app.sublabel(ca, "托盘图标上的花瓣颜色随最低电量变化。\n"
                         "设备休眠时显示最后一次真实读数（6 小时内有效）。\n"
                         "在托盘图标右键菜单里可切换开机自动启动。")

    def _refresh_labels(self):
        """差分刷新: 只动真正变化的控件。

        原来每轮都把名称/数值/颜色/进度条全量 configure 一遍, 而
        progress_color 里还要重设 ttk 样式, 3 张卡一次就是十几次 Tk 调用。
        数据 30 秒才更新一次, 而且通常只有一两个数字变了。
        """
        if self.win is None or not self.lbls:
            return
        snapshot = self._ui_snapshot
        if snapshot is None:
            with self.lock:
                res = list(self.state)
            last_update = self.last_update
        else:
            res, last_update = snapshot

        for i, (name, v, s) in enumerate(res):
            if i >= len(self.lbls):
                break
            name_l, val_l, pg = self.lbls[i]
            if isinstance(v, int):
                text = f"{v}%   {s}"
                color = "#4caf50" if v > 30 else ("#ffc107" if v > 15 else "#f44336")
                pct = min(1.0, max(0.0, v / 100))
            else:
                text, color, pct = s, "#9e9e9e", 0.0
            old = self._rendered.get(i)
            if old == (name, text, color, pct):
                continue
            if old is None or old[0] != name:
                name_l.configure(text=name)
            if old is None or old[1] != text or old[2] != color:
                val_l.configure(text=text, foreground=color)
            if old is None or old[2] != color:
                self.shell.progress_color(pg, color)
            if old is None or old[3] != pct:
                pg.set(pct)
            self._rendered[i] = (name, text, color, pct)

        if self._rendered_rows > len(res):          # 行数变少时清掉多余行
            for j in range(len(res), min(self._rendered_rows, len(self.lbls))):
                name_l, val_l, pg = self.lbls[j]
                name_l.configure(text="")
                val_l.configure(text="")
                pg.set(0)
                self._rendered.pop(j, None)
        self._rendered_rows = len(res)

        if self.foot is not None and last_update:
            ft = f"上次刷新 {last_update}"
            if getattr(self, "_rendered_foot", None) != ft:
                self._rendered_foot = ft
                self.foot.configure(text=ft)

    def request_refresh(self):
        """Do HID I/O off the UI thread; publish results through poll_once()."""
        if getattr(self, "_refreshing", False):
            return
        self._refreshing = True
        def run():
            try:
                self.poll_once()
            finally:
                self._refreshing = False
        threading.Thread(target=run, name="BatteryRefresh", daemon=True).start()

    # ---- 开机自启 ----
    def toggle_startup(self, *_):
        if self.startup_mode is None:
            mode = autostart.enable_startup()
            msg = ("已开启开机自启：" + autostart.describe(mode)) if mode else "开启失败，请手动添加"
        else:
            autostart.disable_startup()
            mode = autostart.startup_mode()
            msg = "已关闭开机自启"
        self.startup_mode = mode
        try:
            self.tray.notify(msg, title="无线设备电量")
        except Exception:
            pass
        self.update_menu()

    def update_menu(self):
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def quit(self, *_):
        """托盘菜单「退出」。

        ⚠ 这里运行在 pystray 的消息循环线程, 而 WinUI3 窗口建在 BatteryWindow
        线程 —— 任何 WinRT 控件调用都不能碰(跨线程调用会投给 UI 线程等回执,
        实测会永久阻塞, 托盘菜单卡死)。正确做法: 这里只置标志, 让 UI 线程
        自己的心跳去关窗, 最后 os._exit(0) 兜底结束所有线程。
        """
        global quit_flag
        quit_flag = True
        self._want_exit = True

        # 给 UI 线程一点时间自己 destroy 并收尾(隐藏时心跳 250ms, 含建窗余量)
        t = self.ui_thread
        deadline = time.time() + 2.0
        while t is not None and t.is_alive() and time.time() < deadline:
            time.sleep(0.02)

        try:
            self.tray.stop()
        except Exception:
            pass
        log("收到退出请求, 进程结束")
        # os._exit 兜底: 不走 sys.exit(0) —— 它会被 pystray 主循环里的裸 except
        # 吞掉, 也不能结束其他线程, 正是"点了没反应"的另一半原因。
        os._exit(0)

    def run(self):
        threading.Thread(target=self.poll_loop, daemon=True).start()
        # 托盘出来后再预建窗口(隐藏), 这样第一次点「显示电量详情」也是秒开
        pre = threading.Timer(1.5, self.preload_window)
        pre.daemon = True
        pre.start()
        self.tray.run(setup=None)
        log("托盘主循环已退出")

# ----------------------------- 单实例保护 -----------------------------
_mutex = None


def already_running():
    """用内核互斥体保证只跑一个实例，避免开机自启 + 手动双击开两个托盘。"""
    global _mutex
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    _mutex = k32.CreateMutexW(None, 0, r"Local\WirelessBatteryTray_SingleInstance")
    return ctypes.get_last_error() == 183      # ERROR_ALREADY_EXISTS


# -----------------------------

quit_flag = False


def install_excepthook():
    """把任何未捕获异常写进日志，避免 --noconsole 下崩溃无声无息。"""
    import traceback

    def hook(exc_type, exc, tb):
        log("未捕获异常: " + "".join(
            traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = hook
    threading.excepthook = lambda a: log("线程异常: " + "".join(
        traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)))


def main():
    window_only = "--window" in sys.argv[1:]
    if not window_only and already_running():
        # 已经有一个在跑了：提示一下就退出，不重复占托盘
        try:
            ctypes.windll.user32.MessageBoxW(
                0, "无线设备电量托盘已经在运行了（看任务栏右下角托盘区）。",
                "无线设备电量", 0x40 | 0x1000)
        except Exception:
            pass
        return
    # exe 换过位置的话，顺手把开机自启的快捷方式修好
    try:
        autostart.ensure_path_current()
    except Exception:
        pass
    install_excepthook()
    log("启动 (startup=%s)" % autostart.is_startup_launch())
    app = App()
    # --window: 只显示窗口、不占托盘(也用于快速自检打包后的界面)
    if "--window" in sys.argv[1:]:
        try:
            app.poll_once()          # 先同步读一次, 窗口一出来就有数字
        except Exception:
            pass
        threading.Thread(target=app.poll_loop, daemon=True).start()
        app.show_window()
        if app.ui_thread is not None:
            app.ui_thread.join()
        return
    app.run()


if __name__ == "__main__":
    main()
