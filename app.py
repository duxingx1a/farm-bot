"""
Farm Bot - 自动挂机脚本
功能: 网页控制面板 + 自动登录 + 自动挂机
"""

from flask import Flask, Response, request, jsonify
import mss
import numpy as np
import cv2
from PIL import Image
import base64
import time
import threading

# ─── win32 相关导入 ──────────────────────────────────────────
try:
    import win32gui
    import win32ui
    import win32con
    import win32api
    from ctypes import windll
except Exception:
    win32gui = win32ui = win32con = win32api = windll = None

# ─── pyautogui 导入 ──────────────────────────────────────────
try:
    import pyautogui

    pyautogui.FAILSAFE = False
    pyautogui.PAUSE = 0.05
except ImportError:
    pyautogui = None

app = Flask(__name__)


# ═══════════════════════════════════════════════════════════════
#  Bot 状态管理
# ═══════════════════════════════════════════════════════════════
class BotState:
    """全局机器人状态"""

    IDLE = "idle"
    LOGGING_IN = "logging_in"
    WAITING_QR = "waiting_qr"
    ENTERING_GAME = "entering_game"
    FARMING = "farming"
    PAUSED = "paused"

    def __init__(self):
        self.target_window = ""
        self.status = self.IDLE
        self.log_messages = []
        self.worker_thread = None
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.qr_scanned_event = threading.Event()
        self.lock = threading.Lock()
        self.farming_cycle = 0

    def log(self, msg):
        with self.lock:
            self.log_messages.append(
                {"time": time.strftime("%H:%M:%S"), "msg": msg}
            )
            if len(self.log_messages) > 200:
                self.log_messages = self.log_messages[-100:]

    def set_status(self, s):
        self.status = s
        status_names = {
            self.IDLE: "空闲",
            self.LOGGING_IN: "登录中",
            self.WAITING_QR: "等待扫码",
            self.ENTERING_GAME: "进入游戏中",
            self.FARMING: "挂机中",
            self.PAUSED: "已暂停",
        }
        name = status_names.get(s, s)
        self.log(f"状态 → {name}")

    def is_running(self):
        return self.worker_thread is not None and self.worker_thread.is_alive()

    def reset_events(self):
        self.stop_event.clear()
        self.pause_event.clear()
        self.qr_scanned_event.clear()


bot = BotState()


# ═══════════════════════════════════════════════════════════════
#  窗口捕获
# ═══════════════════════════════════════════════════════════════
def capture_window_printwindow(hwnd):
    """使用 PrintWindow 捕获指定 hwnd 的内容，返回 BGR numpy array 或 None"""
    if not (win32ui and windll):
        return None
    try:
        was_iconic = win32gui.IsIconic(hwnd)
        if was_iconic:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.15)

        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        width = max(1, right - left)
        height = max(1, bottom - top)

        hwndDC = win32gui.GetWindowDC(hwnd)
        mfcDC = win32ui.CreateDCFromHandle(hwndDC)
        saveDC = mfcDC.CreateCompatibleDC()
        saveBitMap = win32ui.CreateBitmap()
        saveBitMap.CreateCompatibleBitmap(mfcDC, width, height)
        saveDC.SelectObject(saveBitMap)

        res = windll.user32.PrintWindow(hwnd, saveDC.GetSafeHdc(), 0)
        if res != 0:
            bmpinfo = saveBitMap.GetInfo()
            bmpstr = saveBitMap.GetBitmapBits(True)
            img = Image.frombuffer(
                "RGB",
                (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                bmpstr,
                "raw",
                "BGRX",
            )
            arr = np.array(img)[:, :, ::-1]  # RGB -> BGR
            win32gui.ReleaseDC(hwnd, hwndDC)
            saveDC.DeleteDC()
            mfcDC.DeleteDC()
            win32gui.DeleteObject(saveBitMap.GetHandle())
            return arr

        win32gui.ReleaseDC(hwnd, hwndDC)
        saveDC.DeleteDC()
        mfcDC.DeleteDC()
        win32gui.DeleteObject(saveBitMap.GetHandle())
    except Exception:
        pass
    return None


def find_hwnd(window_title):
    """通过部分标题匹配找到窗口句柄"""
    if not win32gui:
        return None
    targets = []

    def enum_cb(h, ctx):
        if win32gui.IsWindowVisible(h):
            title = win32gui.GetWindowText(h)
            if window_title.lower() in title.lower():
                ctx.append(h)

    win32gui.EnumWindows(enum_cb, targets)
    return targets[0] if targets else None


def grab_window(window_title):
    """
    优先 PrintWindow 捕获（不置顶），失败用 mss 按窗口矩形截取。
    返回 BGR numpy array 或 None。
    """
    if not win32gui or not window_title:
        return None
    hwnd = find_hwnd(window_title)
    if not hwnd:
        return None

    img = capture_window_printwindow(hwnd)
    if img is not None:
        return img

    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        width = max(1, right - left)
        height = max(1, bottom - top)
        with mss.mss() as sct:
            monitor = {"left": left, "top": top, "width": width, "height": height}
            sct_img = sct.grab(monitor)
            return np.array(sct_img)[:, :, :3]
    except Exception:
        return None


def list_windows():
    """返回当前可见窗口标题列表"""
    if not win32gui:
        return []
    titles = []

    def enum_cb(h, ctx):
        if win32gui.IsWindowVisible(h):
            t = win32gui.GetWindowText(h)
            if t:
                ctx.append(t)

    win32gui.EnumWindows(enum_cb, titles)
    seen = set()
    out = []
    for t in titles:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


# ═══════════════════════════════════════════════════════════════
#  自动化辅助函数
# ═══════════════════════════════════════════════════════════════
def activate_window(title):
    """激活并置顶目标窗口，返回窗口矩形 (left, top, right, bottom) 或 None"""
    hwnd = find_hwnd(title)
    if not hwnd:
        return None
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    time.sleep(0.1)
    try:
        return win32gui.GetWindowRect(hwnd)
    except Exception:
        return None


def click_at(title, x, y):
    """在窗口内相对坐标 (x, y) 处点击"""
    if not pyautogui:
        bot.log("⚠ pyautogui 未安装，无法执行点击")
        return False
    rect = activate_window(title)
    if not rect:
        bot.log(f"⚠ 窗口未找到，无法点击 ({x},{y})")
        return False
    abs_x = rect[0] + x
    abs_y = rect[1] + y
    pyautogui.click(abs_x, abs_y)
    bot.log(f"🖱 点击 ({x},{y})")
    return True


def sleep_interruptible(seconds):
    """可中断的睡眠，返回 True=正常完成, False=被中断"""
    steps = int(seconds * 10)
    for _ in range(steps):
        if bot.stop_event.is_set():
            return False
        time.sleep(0.1)
    return True


# ═══════════════════════════════════════════════════════════════
#  登录流程
# ═══════════════════════════════════════════════════════════════
def login_flow():
    """完整的登录流程"""
    wt = bot.target_window
    if not wt:
        bot.log("❌ 未选择目标窗口")
        bot.set_status(BotState.IDLE)
        return

    try:
        bot.set_status(BotState.LOGGING_IN)

        # ── 步骤1: 勾选协议 ──
        bot.log("📋 步骤1/5: 勾选用户协议")
        click_at(wt, 430, 800)
        if not sleep_interruptible(1.5):
            bot.set_status(BotState.IDLE)
            return

        # ── 步骤2: iOS 登录 ──
        bot.log("🍎 步骤2/5: 点击 iOS 账号登录")
        click_at(wt, 430, 735)
        if not sleep_interruptible(2):
            bot.set_status(BotState.IDLE)
            return

        # ── 步骤3: 等待扫码 ──
        bot.set_status(BotState.WAITING_QR)
        bot.qr_scanned_event.clear()
        bot.log("📱 步骤3/5: 等待扫码（每10秒自动刷新二维码）")
        bot.log("📱 请在手机上扫码，然后点击网页上的「已扫码」按钮")

        while not bot.stop_event.is_set() and not bot.qr_scanned_event.is_set():
            click_at(wt, 800, 500)
            for _ in range(100):  # 等10秒，每0.1秒检查一次
                if bot.stop_event.is_set() or bot.qr_scanned_event.is_set():
                    break
                time.sleep(0.1)

        if bot.stop_event.is_set():
            bot.set_status(BotState.IDLE)
            return

        # ── 步骤4: 进入游戏 ──
        bot.set_status(BotState.ENTERING_GAME)
        bot.log("🎮 步骤4/5: 点击进入游戏")
        if not sleep_interruptible(2):
            bot.set_status(BotState.IDLE)
            return

        for i in range(6):
            bot.log(f"   第 {i+1}/6 次点击进入")
            click_at(wt, 1030, 880)
            if not sleep_interruptible(1.5):
                bot.set_status(BotState.IDLE)
                return

        if not sleep_interruptible(3):
            bot.set_status(BotState.IDLE)
            return

        # ── 步骤5: 进入农场 ──
        bot.log("🌾 步骤5/5: 进入农场")
        click_at(wt, 1315, 200)
        if not sleep_interruptible(2):
            bot.set_status(BotState.IDLE)
            return

        bot.set_status(BotState.IDLE)
        bot.log("✅ 登录流程完成！现在可以点击「开始挂机」")

    except Exception as e:
        bot.log(f"❌ 登录流程异常: {e}")
        bot.set_status(BotState.IDLE)


# ═══════════════════════════════════════════════════════════════
#  挂机循环
# ═══════════════════════════════════════════════════════════════
def farming_loop():
    """自动挂机循环"""
    wt = bot.target_window
    if not wt:
        bot.log("❌ 未选择目标窗口")
        bot.set_status(BotState.IDLE)
        return
    if not pyautogui:
        bot.log("❌ pyautogui 未安装，无法执行挂机")
        bot.set_status(BotState.IDLE)
        return

    try:
        bot.set_status(BotState.FARMING)
        bot.farming_cycle = 0

        while not bot.stop_event.is_set():
            # ── 检查暂停 ──
            while bot.pause_event.is_set() and not bot.stop_event.is_set():
                if bot.status != BotState.PAUSED:
                    bot.set_status(BotState.PAUSED)
                time.sleep(0.2)

            if bot.stop_event.is_set():
                break

            if bot.status != BotState.FARMING:
                bot.set_status(BotState.FARMING)

            bot.farming_cycle += 1
            bot.log(f"🔄 ═══ 挂机循环 #{bot.farming_cycle} ═══")

            # 激活窗口
            rect = activate_window(wt)
            if not rect:
                bot.log("⚠ 窗口未找到，等待5秒后重试...")
                if not sleep_interruptible(5):
                    break
                continue
            time.sleep(0.2)

            # 1) 按 R
            bot.log("⌨ 按下 R")
            pyautogui.press("r")
            if not sleep_interruptible(1):
                break

            # 2) 按住 A 0.5秒
            bot.log("⌨ 按住 A (0.5秒)")
            pyautogui.keyDown("a")
            time.sleep(0.5)
            pyautogui.keyUp("a")

            # 3) 点击 (1320, 700)
            click_at(wt, 1320, 700)

            # 4) 睡眠 30 秒
            bot.log("💤 等待 30 秒...")
            if not sleep_interruptible(30):
                break

        bot.set_status(BotState.IDLE)
        bot.log("⏹ 挂机已停止")

    except Exception as e:
        bot.log(f"❌ 挂机异常: {e}")
        bot.set_status(BotState.IDLE)


# ═══════════════════════════════════════════════════════════════
#  API 接口
# ═══════════════════════════════════════════════════════════════
@app.route("/api/windows")
def api_windows():
    """获取可见窗口列表"""
    return jsonify(list_windows())


@app.route("/api/screenshot")
def api_screenshot():
    """获取目标窗口截图 (JPEG base64)"""
    wt = bot.target_window
    if not wt:
        return jsonify({"b64": "", "error": "未选择窗口"})
    img = grab_window(wt)
    if img is None:
        return jsonify({"b64": "", "error": "截图失败"})
    _, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
    return jsonify({"b64": base64.b64encode(buf).decode()})


@app.route("/api/qr_region")
def api_qr_region():
    """获取二维码区域截图 (PNG base64)"""
    wt = bot.target_window
    if not wt:
        return jsonify({"b64": ""})
    img = grab_window(wt)
    if img is None:
        return jsonify({"b64": ""})
    h, w = img.shape[:2]
    y1, y2 = min(420, h), min(580, h)
    x1, x2 = min(720, w), min(880, w)
    if y2 <= y1 or x2 <= x1:
        return jsonify({"b64": ""})
    qr = img[y1:y2, x1:x2]
    _, buf = cv2.imencode(".png", qr)
    return jsonify({"b64": base64.b64encode(buf).decode()})


@app.route("/api/set_window", methods=["POST"])
def api_set_window():
    """设置目标窗口"""
    data = request.json or {}
    bot.target_window = data.get("window", "")
    bot.log(f"🖥 选定目标窗口: {bot.target_window}")
    return jsonify({"ok": True})


@app.route("/api/start_login", methods=["POST"])
def api_start_login():
    """启动登录流程"""
    if bot.is_running():
        return jsonify({"ok": False, "error": "已有任务在运行，请先停止"})
    if not bot.target_window:
        return jsonify({"ok": False, "error": "请先选择目标窗口"})
    bot.reset_events()
    bot.worker_thread = threading.Thread(target=login_flow, daemon=True)
    bot.worker_thread.start()
    return jsonify({"ok": True})


@app.route("/api/qr_scanned", methods=["POST"])
def api_qr_scanned():
    """用户确认已扫码"""
    bot.qr_scanned_event.set()
    bot.log("📱 用户确认已扫码，继续流程...")
    return jsonify({"ok": True})


@app.route("/api/start_farming", methods=["POST"])
def api_start_farming():
    """开始 / 恢复挂机"""
    if not bot.target_window:
        return jsonify({"ok": False, "error": "请先选择目标窗口"})
    if bot.is_running():
        if bot.pause_event.is_set():
            bot.pause_event.clear()
            bot.log("▶ 恢复挂机")
            return jsonify({"ok": True})
        return jsonify({"ok": False, "error": "已有任务在运行"})
    bot.reset_events()
    bot.farming_cycle = 0
    bot.worker_thread = threading.Thread(target=farming_loop, daemon=True)
    bot.worker_thread.start()
    return jsonify({"ok": True})


@app.route("/api/pause_farming", methods=["POST"])
def api_pause_farming():
    """暂停 / 恢复挂机"""
    if bot.status in (BotState.FARMING, BotState.PAUSED):
        if bot.pause_event.is_set():
            bot.pause_event.clear()
            bot.log("▶ 恢复挂机")
        else:
            bot.pause_event.set()
            bot.log("⏸ 暂停挂机")
    return jsonify({"ok": True})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    """停止所有任务"""
    bot.stop_event.set()
    bot.qr_scanned_event.set()
    bot.pause_event.clear()
    bot.log("⏹ 停止所有任务")
    return jsonify({"ok": True})


@app.route("/api/status")
def api_status():
    """获取当前状态和日志"""
    with bot.lock:
        logs = list(bot.log_messages[-50:])
    return jsonify(
        {
            "status": bot.status,
            "window": bot.target_window,
            "cycle": bot.farming_cycle,
            "logs": logs,
        }
    )


# ═══════════════════════════════════════════════════════════════
#  前端页面
# ═══════════════════════════════════════════════════════════════
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Farm Bot 控制面板</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:'Segoe UI','Microsoft YaHei',sans-serif;background:#0f0f1a;color:#e0e0e0;min-height:100vh}
.header{background:linear-gradient(135deg,#1a1a3e,#0f3460);padding:16px 24px;text-align:center;border-bottom:2px solid #00d2ff33}
.header h1{font-size:22px;color:#00d2ff;letter-spacing:2px}
.header .subtitle{font-size:12px;color:#888;margin-top:4px}
.container{max-width:1400px;margin:0 auto;padding:16px;display:grid;grid-template-columns:1fr 380px;gap:16px}
@media(max-width:900px){.container{grid-template-columns:1fr}}
.panel{background:#161630;border-radius:12px;padding:16px;border:1px solid #ffffff10;box-shadow:0 4px 20px #00000040}
.panel-title{font-size:14px;font-weight:700;color:#00d2ff;margin-bottom:12px;display:flex;align-items:center;gap:6px}

.window-bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.window-bar select{flex:1;min-width:200px;padding:8px 12px;border-radius:8px;border:1px solid #ffffff15;background:#0a0a20;color:#eee;font-size:13px;outline:none}
.window-bar select:focus{border-color:#00d2ff}

.btn{padding:8px 16px;border-radius:8px;border:none;font-size:13px;font-weight:600;cursor:pointer;transition:all .15s;display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.btn:hover{opacity:.85;transform:translateY(-1px)}
.btn:active{transform:translateY(0)}
.btn:disabled{opacity:.35;cursor:not-allowed;transform:none}
.btn-primary{background:#00d2ff;color:#0a0a20}
.btn-success{background:#00c853;color:#0a0a20}
.btn-warning{background:#ffab00;color:#1a1a2e}
.btn-danger{background:#ff5252;color:#fff}
.btn-secondary{background:#37474f;color:#ccc}
.btn-ghost{background:transparent;color:#aaa;border:1px solid #ffffff20}
.btn-lg{padding:12px 20px;font-size:15px;border-radius:10px;width:100%}

.screenshot-box{background:#0a0a15;border-radius:10px;overflow:hidden;position:relative;min-height:220px;display:flex;align-items:center;justify-content:center}
.screenshot-box img{max-width:100%;max-height:65vh;display:block}
.screenshot-box .placeholder{color:#555;font-size:14px}
.screenshot-toolbar{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px}

.status-badge{display:inline-flex;align-items:center;gap:6px;padding:6px 14px;border-radius:20px;font-size:13px;font-weight:600;background:#ffffff08;border:1px solid #ffffff10;margin-bottom:12px}
.status-dot{width:10px;height:10px;border-radius:50%;flex-shrink:0}
.dot-idle{background:#666}
.dot-active{background:#00c853;animation:pulse 1.2s infinite}
.dot-warning{background:#ffab00;animation:pulse 1.2s infinite}
.dot-info{background:#00d2ff;animation:pulse 1.2s infinite}
@keyframes pulse{0%,100%{opacity:1;box-shadow:0 0 0 0 currentColor}50%{opacity:.6;box-shadow:0 0 8px 2px currentColor}}

.controls{display:flex;flex-direction:column;gap:8px}
.controls hr{border:none;border-top:1px solid #ffffff0a;margin:4px 0}
.btn-qr{display:none}
.btn-qr.show{display:flex}

.qr-panel{display:none;text-align:center;margin-top:12px;padding:12px;background:#0a0a15;border-radius:10px}
.qr-panel.show{display:block}
.qr-panel img{max-width:200px;border-radius:6px;border:2px solid #00d2ff33;image-rendering:pixelated}
.qr-panel p{font-size:11px;color:#888;margin-top:6px}

.log-box{max-height:350px;overflow-y:auto;background:#0a0a15;border-radius:8px;padding:10px;font-family:Consolas,'Courier New',monospace;font-size:12px;line-height:1.7}
.log-box::-webkit-scrollbar{width:6px}
.log-box::-webkit-scrollbar-thumb{background:#ffffff20;border-radius:3px}
.log-entry{padding:1px 0;border-bottom:1px solid #ffffff06}
.log-time{color:#666;margin-right:8px;font-size:11px}

.info-row{display:flex;justify-content:space-between;align-items:center;padding:4px 0;font-size:12px;color:#999}
.info-val{color:#ddd;font-weight:600}

.toggle{position:relative;display:inline-block;width:36px;height:20px;margin-left:8px;vertical-align:middle}
.toggle input{opacity:0;width:0;height:0}
.toggle .slider{position:absolute;cursor:pointer;top:0;left:0;right:0;bottom:0;background:#333;border-radius:20px;transition:.2s}
.toggle .slider:before{content:"";position:absolute;height:14px;width:14px;left:3px;bottom:3px;background:#888;border-radius:50%;transition:.2s}
.toggle input:checked+.slider{background:#00d2ff44}
.toggle input:checked+.slider:before{transform:translateX(16px);background:#00d2ff}
</style>
</head>
<body>

<div class="header">
    <h1>🌾 Farm Bot 控制面板</h1>
    <div class="subtitle">自动登录 · 自动挂机 · 实时监控</div>
</div>

<div class="container">
    <!-- ═══ 左栏: 窗口选择 + 截图 ═══ -->
    <div>
        <div class="panel" style="margin-bottom:16px">
            <div class="panel-title">📺 窗口选择</div>
            <div class="window-bar">
                <select id="windowSelect"><option value="">加载中...</option></select>
                <button class="btn btn-ghost" onclick="refreshWindows()">🔄 刷新</button>
                <button class="btn btn-primary" onclick="selectWindow()">✅ 选定</button>
            </div>
            <div id="selectedInfo" style="margin-top:8px;font-size:12px;color:#666">未选择目标窗口</div>
        </div>

        <div class="panel">
            <div class="screenshot-toolbar">
                <div class="panel-title" style="margin-bottom:0">📸 实时预览</div>
                <div style="display:flex;align-items:center;gap:10px">
                    <span style="font-size:12px;color:#888">自动刷新</span>
                    <label class="toggle">
                        <input type="checkbox" id="autoRefresh" checked onchange="toggleAutoRefresh()">
                        <span class="slider"></span>
                    </label>
                    <button class="btn btn-ghost" style="padding:5px 10px;font-size:12px" onclick="captureOnce()">📷 截一张</button>
                </div>
            </div>
            <div class="screenshot-box">
                <img id="screenshot" src="" alt="" style="display:none"/>
                <span id="noScreenshot" class="placeholder">选择窗口后将显示实时截图</span>
            </div>
        </div>
    </div>

    <!-- ═══ 右栏: 控制 + 状态 + 日志 ═══ -->
    <div>
        <div class="panel" style="margin-bottom:16px">
            <div class="panel-title">📊 运行状态</div>
            <div class="status-badge">
                <div class="status-dot dot-idle" id="statusDot"></div>
                <span id="statusText">空闲</span>
            </div>
            <div class="info-row">
                <span>目标窗口</span>
                <span class="info-val" id="infoWindow">-</span>
            </div>
            <div class="info-row">
                <span>挂机轮次</span>
                <span class="info-val" id="infoCycle">0</span>
            </div>
        </div>

        <div class="panel" style="margin-bottom:16px">
            <div class="panel-title">🎮 操作控制</div>
            <div class="controls">
                <button class="btn btn-primary btn-lg" onclick="startLogin()" id="btnLogin">
                    🚀 一键开始（登录流程）
                </button>
                <button class="btn btn-warning btn-lg btn-qr" onclick="qrScanned()" id="btnQR">
                    ✅ 已扫码，继续
                </button>
                <hr>
                <button class="btn btn-success btn-lg" onclick="startFarming()" id="btnFarm">
                    🌾 开始挂机
                </button>
                <button class="btn btn-warning btn-lg" onclick="pauseFarming()" id="btnPause">
                    ⏸️ 暂停挂机
                </button>
                <hr>
                <button class="btn btn-danger btn-lg" onclick="stopAll()" id="btnStop">
                    ⏹ 停止所有
                </button>
            </div>
            <div class="qr-panel" id="qrPanel">
                <img id="qrImage" src="" alt="QR"/>
                <p>请使用手机扫描此二维码登录</p>
            </div>
        </div>

        <div class="panel">
            <div class="panel-title">📋 运行日志</div>
            <div class="log-box" id="logPanel">
                <div class="log-entry"><span class="log-time">--:--:--</span>等待操作...</div>
            </div>
        </div>
    </div>
</div>

<script>
let autoRefreshTimer = null;
let statusTimer = null;
let lastLogCount = 0;

async function refreshWindows() {
    try {
        const res = await fetch('/api/windows');
        const arr = await res.json();
        const sel = document.getElementById('windowSelect');
        if (!arr.length) {
            sel.innerHTML = '<option value="">未检测到窗口</option>';
            return;
        }
        const current = sel.value;
        sel.innerHTML = arr.map(t => {
            const esc = t.replace(/</g,'&lt;').replace(/"/g,'&quot;');
            return '<option value="'+esc+'" '+(t===current?'selected':'')+'>'+esc+'</option>';
        }).join('');
    } catch(e) { console.error(e); }
}

async function selectWindow() {
    const sel = document.getElementById('windowSelect');
    const w = sel.value;
    if (!w) { alert('请先选择一个窗口'); return; }
    await fetch('/api/set_window', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({window: w})
    });
    document.getElementById('selectedInfo').innerHTML =
        '<span style="color:#00c853">✅ 已选定: ' + w.replace(/</g,'&lt;') + '</span>';
    captureOnce();
}

async function captureOnce() {
    try {
        const res = await fetch('/api/screenshot');
        const data = await res.json();
        const img = document.getElementById('screenshot');
        const no = document.getElementById('noScreenshot');
        if (data.b64) {
            img.src = 'data:image/jpeg;base64,' + data.b64;
            img.style.display = 'block';
            no.style.display = 'none';
        }
    } catch(e) {}
}

function toggleAutoRefresh() {
    document.getElementById('autoRefresh').checked ? startAutoRefresh() : stopAutoRefresh();
}
function startAutoRefresh() {
    stopAutoRefresh();
    autoRefreshTimer = setInterval(captureOnce, 1000);
}
function stopAutoRefresh() {
    if (autoRefreshTimer) { clearInterval(autoRefreshTimer); autoRefreshTimer = null; }
}

async function apiPost(url) {
    const res = await fetch(url, {method:'POST'});
    const data = await res.json();
    if (data.error) alert(data.error);
    return data;
}

function startLogin()    { apiPost('/api/start_login'); }
function qrScanned()     { apiPost('/api/qr_scanned'); }
function startFarming()  { apiPost('/api/start_farming'); }
function pauseFarming()  { apiPost('/api/pause_farming'); }
function stopAll()       { apiPost('/api/stop'); }

const STATUS_MAP = {
    idle:           ['空闲',        'dot-idle'],
    logging_in:     ['登录中...',    'dot-active'],
    waiting_qr:     ['等待扫码...',  'dot-info'],
    entering_game:  ['进入游戏中...','dot-active'],
    farming:        ['🌾 挂机中',   'dot-active'],
    paused:         ['⏸️ 已暂停',   'dot-warning']
};

async function pollStatus() {
    try {
        const res = await fetch('/api/status');
        const d = await res.json();

        const [label, dotCls] = STATUS_MAP[d.status] || ['未知','dot-idle'];
        document.getElementById('statusText').textContent = label;
        document.getElementById('statusDot').className = 'status-dot ' + dotCls;

        document.getElementById('infoWindow').textContent = d.window || '-';
        document.getElementById('infoCycle').textContent = d.cycle || 0;

        const btnQR = document.getElementById('btnQR');
        if (d.status === 'waiting_qr') { btnQR.classList.add('show'); } else { btnQR.classList.remove('show'); }

        const qrPanel = document.getElementById('qrPanel');
        if (d.status === 'waiting_qr') {
            qrPanel.classList.add('show');
            try {
                const qrRes = await fetch('/api/qr_region');
                const qrData = await qrRes.json();
                if (qrData.b64) {
                    document.getElementById('qrImage').src = 'data:image/png;base64,' + qrData.b64;
                }
            } catch(e) {}
        } else {
            qrPanel.classList.remove('show');
        }

        const btnPause = document.getElementById('btnPause');
        if (d.status === 'paused') {
            btnPause.innerHTML = '▶️ 恢复挂机';
            btnPause.className = 'btn btn-success btn-lg';
        } else {
            btnPause.innerHTML = '⏸️ 暂停挂机';
            btnPause.className = 'btn btn-warning btn-lg';
        }

        if (d.logs && d.logs.length !== lastLogCount) {
            lastLogCount = d.logs.length;
            const logPanel = document.getElementById('logPanel');
            logPanel.innerHTML = d.logs.map(l =>
                '<div class="log-entry"><span class="log-time">'+l.time+'</span>'+l.msg+'</div>'
            ).join('');
            logPanel.scrollTop = logPanel.scrollHeight;
        }
    } catch(e) {}
}

refreshWindows();
startAutoRefresh();
statusTimer = setInterval(pollStatus, 800);
pollStatus();
</script>
</body>
</html>"""


@app.route("/")
def index():
    return Response(HTML_TEMPLATE, mimetype="text/html")


# ═══════════════════════════════════════════════════════════════
#  启动
# ═══════════════════════════════════════════════════════════════
if __name__ == "__main__":
    print("=" * 50)
    print("  🌾 Farm Bot 控制面板")
    print("  访问 http://localhost:12345")
    print("=" * 50)
    if not win32gui:
        print("  ⚠ pywin32 未安装，窗口捕获不可用")
    if not pyautogui:
        print("  ⚠ pyautogui 未安装，自动化操作不可用")
    print()
    app.run(host="0.0.0.0", port=12345, debug=False)
