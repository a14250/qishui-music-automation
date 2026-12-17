# -*- coding: utf-8 -*-
"""
汽水音乐自动看广告（纯 UI 自动化）

通道：
  主通道 —— adb exec-out screencap + RapidOCR（视频广告是持续渲染的 SurfaceView，
            uiautomator 等不到 idle，实测必然失败，所以 OCR 才是主通道）
  可选   —— adb shell uiautomator dump（部分设备/静态页可用，启动时自动探测，
            连续失败会自动关闭）
  附加   —— input keyevent 164 静音（退出恢复）

声明：只点击界面上真实存在的按钮，不修改 App、不伪造广告观看进度、不加速播放。
      广告该播多久还是多久，本脚本只负责替你点“领取奖励 / 继续观看 / 跳过”。
"""
import json
import os
import re
import shutil
import collections
import subprocess
import sys
import threading
import time
import base64
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime

# Windows 控制台默认 GBK，强制 UTF-8 避免中文 print 报错
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ================== 配置区 ==================
# 领奖目标（按优先级，先点靠前的）
REWARD_TARGETS = ["领取奖励", "继续观看"]
# 关闭类目标：先退出会挡住流程的互动弹窗，再关闭广告结束页右上角的「领取成功」胶囊
CLOSE_TARGETS = ["坚持退出", "退出不看了", "领取成功"]
# 「xx秒后 / xx s 后进入直播间 [取消]」：文字需同时含倒计时和「进入直播间」，
# 避免把普通横幅「点击进入直播间」也当成自动跳转

# 跳过目标（仅当广告本身允许跳过时才会出现）
SKIP_TARGETS = ["跳过广告", "跳过", "关闭广告"]
# 广告池空了会弹「当前无新视频」，识别到就点它的叉，不要干等
EMPTY_VIDEO_KEYWORDS = ["当前无新视频", "暂无新视频", "没有新视频", "无新视频"]
# 这个提示浮在广告页中间，真正能关掉的是广告页右上角那个 X 图标（纯图标，OCR 认不出来）
EMPTY_VIDEO_CLOSE_ROI = (0.70, 0.00, 1.00, 0.12)
EMPTY_VIDEO_CLOSE_FALLBACK = (0.920, 0.037)
ENABLE_SKIP = True          # 提前点“跳过”有可能拿不到奖励，视情况关掉
AD_FAST_MODE = True         # 广告极速：优先识别跳过，播放期间只扫必要区域
AD_FAST_FALLBACK_EVERY = 4  # 极速模式下每几轮补扫一次底部/免费听区域，防止卡住

USE_UIAUTOMATOR = False     # True / False / "auto"。默认关：它看不到弹窗等覆盖层，会抢占 OCR
RAW_CAPTURE = os.environ.get("QISHUI_RAW", "1") != "0"
PREFETCH = os.environ.get("QISHUI_PREFETCH", "1") != "0"   # 后台预抓帧流水线
                            # 截图走 screencap 原始帧（比 PNG 少一次设备端压缩，实测快 25%~30%）
                            # 想退回 PNG：设环境变量 QISHUI_RAW=0
OCR_SCORE = 0.5             # OCR 置信度下限
FUZZY = True                # 允许轻微识别误差
POLL_INTERVAL = 0.1         # 每轮间隔（截图+OCR 本身约 0.8~1.5s）
OCR_FALLBACK_INTERVAL = 2.5 # 保留：uiautomator 兜底时的最小间隔
CLICK_COOLDOWN = 0.4        # 点击后冷却；同坐标重复点击由 do_click 的 3s 去重兜底
MUTE_ON_START = True        # 开始运行就静音手机，停止后恢复原音量
KEEP_AWAKE = os.environ.get("QISHUI_AWAKE", "1") != "0"
                            # 运行期间同时禁止手机息屏和电脑休眠，停止后恢复
OCR_MAX_WIDTH = 720         # OCR 缩放宽度（太小会漏「取消」等小字，别低于 600）
SAVE_CLICK_DEBUG = True     # 命中时保存标注截图
DUMP_PATH = "/sdcard/qishui_dump.xml"
UIA_TIMEOUT = 4             # uiautomator 单次超时；失败会浪费这么久，所以探测后就别频繁试
UIA_MAX_FAIL = 3            # 连续失败几次后自动关闭 uiautomator

# 各目标允许点击的区域（相对屏幕宽高 0~1）
TARGET_ROI = {
    "领取奖励": {"x": (0.20, 0.80), "y": (0.30, 0.78)},
    "继续观看": {"x": (0.20, 0.80), "y": (0.30, 0.78)},
    "领取成功": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "坚持退出": {"x": (0.18, 0.82), "y": (0.42, 0.82)},
    "退出不看了": {"x": (0.00, 1.00), "y": (0.80, 1.00)},
    "跳过广告": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "跳过":     {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "关闭广告": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
}
CENTER_TARGETS = {"领取奖励", "继续观看"}
# 首页「免费听N天」按钮固定在底部右侧，局部识别比整屏 OCR 快很多
FREE_LISTEN_ROI = (0.55, 0.73, 0.97, 0.90)
# 自动流程只识别按钮附近的小区域。iOS 全屏 OCR 约 5-7 秒，小区域通常 0.2-1.5 秒。
FAST_TOP_ROI = (0.62, 0.02, 1.00, 0.18)
FAST_REWARD_ROI = (0.10, 0.38, 0.90, 0.66)
FAST_BOTTOM_ROI = (0.00, 0.80, 1.00, 0.99)
# 第N天畅听奖励弹窗：标题在 0.6 附近、按钮到 0.89，需要比 FAST_REWARD_ROI 更大
MODAL_ROI = (0.02, 0.38, 0.98, 0.96)
# ===========================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEBUG_DIR = os.path.join(SCRIPT_DIR, "debug_clicks")
DEFAULT_PROFILE_PATH = os.path.join(SCRIPT_DIR, "device_profile.json")
LOCAL_PROFILE_PATH = os.path.join(SCRIPT_DIR, "device_profile.local.json")
# 本机私密配置优先，仓库里的 device_profile.json 只保留空白模板。
PROFILE_PATH = LOCAL_PROFILE_PATH if os.path.exists(LOCAL_PROFILE_PATH) else DEFAULT_PROFILE_PATH
PROFILE = {}
PLATFORM = "android"
IOS_WDA_URL = "http://127.0.0.1:8100"
IOS_BUNDLE_ID = "com.soda.music"
IOS_LAST_ERROR = ""
IOS_CORE_LAST_ERROR = ""
LAST_FREE_DAYS = None


# ============ 点击坐标可编辑层 ============
# 这些点是"没有文字、只能按位置点"的图标落点。默认值来自本机实测，
# 换机型/换分辨率时可在控制台「点击坐标」面板里改，存进 click_points.json。
CLICK_POINTS_PATH = os.path.join(SCRIPT_DIR, "click_points.json")
CLICK_POINT_SPECS = [
    # ---- 广告页 / 提示条 ----
    {"key": "empty_video_close", "name": "当前无新视频 ×",
     "desc": "「当前无新视频」提示，点广告页右上角 X 关掉",
     "x": 0.920, "y": 0.037},
    {"key": "reward_capsule_close", "name": "领取成功 ×",
     "desc": "结束页「领取成功」灰胶囊右端的叉",
     "x": 0.914, "y": 0.073},
    {"key": "skip_button", "name": "跳过广告（兜底）",
     "desc": "OCR 认不出跳过按钮时按这个位置点",
     "x": 0.900, "y": 0.075},
    {"key": "ad_close", "name": "关闭广告（兜底）",
     "desc": "广告结束页「关闭广告」按钮",
     "x": 0.900, "y": 0.940},
    # ---- 领奖 / 结束页 ----
    {"key": "reward_button", "name": "领取奖励（兜底）",
     "desc": "中央「领取奖励」按钮，OCR 认不出时按这里点",
     "x": 0.500, "y": 0.530},
    {"key": "watch_continue", "name": "继续观看（兜底）",
     "desc": "「继续观看」按钮，通常与领取奖励同区",
     "x": 0.500, "y": 0.560},
    {"key": "insist_exit", "name": "坚持退出（兜底）",
     "desc": "挽留弹窗左侧「坚持退出」",
     "x": 0.340, "y": 0.560},
    {"key": "exit_not_watch", "name": "退出不看了（兜底）",
     "desc": "挽留弹窗右侧「退出不看了」",
     "x": 0.660, "y": 0.560},
    # ---- 奖励弹窗（第N天畅听）----
    {"key": "modal_unlock", "name": "立即解锁第N天畅听",
     "desc": "奖励弹窗底部大绿按钮，点了继续看广告解锁",
     "x": 0.500, "y": 0.813},
    {"key": "modal_card", "name": "第N天畅听卡片",
     "desc": "弹窗里「再看N个提前领」那张卡",
     "x": 0.720, "y": 0.725},
    {"key": "modal_lossless", "name": "看N个视频享无损音质",
     "desc": "奖励弹窗底部灰色按钮（无损音质任务）",
     "x": 0.500, "y": 0.888},
    {"key": "modal_close", "name": "奖励弹窗 ×",
     "desc": "弹窗右上角关闭，关掉后回首页",
     "x": 0.872, "y": 0.552},
    # ---- 首页 / 直播间 ----
    {"key": "free_listen", "name": "免费听N天",
     "desc": "首页右下角入口，OCR 认不出时按这里进广告",
     "x": 0.860, "y": 0.880},
    {"key": "live_cancel", "name": "取消进入直播间",
     "desc": "「N秒后进入直播间」提示上的取消",
     "x": 0.500, "y": 0.600},
]
CLICK_POINTS = {}          # key -> (x, y)，值为相对屏幕宽高的比例
CUSTOM_POINTS = []         # 用户自己加的点：[{key, name, x, y}]，同样存进 click_points.json


def load_click_points():
    """从 click_points.json 读取覆盖值；文件不存在或损坏就只用默认值。"""
    global CLICK_POINTS, CUSTOM_POINTS
    pts = {}
    customs = []
    try:
        with open(CLICK_POINTS_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        for spec in CLICK_POINT_SPECS:
            item = raw.get(spec["key"])
            if isinstance(item, dict):
                x = float(item.get("x"))
                y = float(item.get("y"))
                if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
                    pts[spec["key"]] = (x, y)
        for item in (raw.get("custom") or []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()[:24]
            try:
                x = float(item.get("x"))
                y = float(item.get("y"))
            except Exception:
                continue
            if not name or not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                continue
            key = "custom_%d" % (len(customs) + 1)
            customs.append({"key": key, "name": name, "x": round(x, 4), "y": round(y, 4)})
            pts[key] = (x, y)
    except Exception:
        pts, customs = {}, []
    CLICK_POINTS = pts
    CUSTOM_POINTS = customs
    return pts


def save_click_points(data):
    """写入覆盖值。内置点的 key 固定；custom 列表整体替换（可增删）。"""
    clean = {}
    for spec in CLICK_POINT_SPECS:
        item = (data or {}).get(spec["key"])
        if item is None:
            continue
        try:
            x = round(float(item.get("x")), 4)
            y = round(float(item.get("y")), 4)
        except Exception:
            raise ValueError("坐标必须是数字")
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError("坐标必须在 0~1 之间（相对屏幕的比例）")
        clean[spec["key"]] = {"x": x, "y": y}

    customs = []
    for item in ((data or {}).get("custom") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:24]
        try:
            x = round(float(item.get("x")), 4)
            y = round(float(item.get("y")), 4)
        except Exception:
            raise ValueError("自定义坐标必须是数字")
        if not name:
            raise ValueError("自定义坐标要有名字")
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError("自定义坐标必须在 0~1 之间")
        customs.append({"name": name, "x": x, "y": y})
    if customs:
        clean["custom"] = customs

    tmp = CLICK_POINTS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, CLICK_POINTS_PATH)
    load_click_points()
    return clean


def points_table():
    """给控制台用的完整表：默认值 + 当前覆盖值 + 生效值。"""
    rows = []
    for spec in CLICK_POINT_SPECS:
        custom = CLICK_POINTS.get(spec["key"])
        x, y = custom if custom else (spec["x"], spec["y"])
        rows.append({"key": spec["key"], "name": spec["name"], "desc": spec["desc"],
                     "x": round(x, 4), "y": round(y, 4),
                     "defaultX": spec["x"], "defaultY": spec["y"],
                     "custom": bool(custom), "extra": False})
    for item in CUSTOM_POINTS:
        rows.append({"key": item["key"], "name": item["name"], "desc": "自定义",
                     "x": item["x"], "y": item["y"],
                     "defaultX": item["x"], "defaultY": item["y"],
                     "custom": True, "extra": True})
    return rows


def point_of(key, fallback):
    """取生效坐标（比例）。用户改过就用用户的。"""
    return CLICK_POINTS.get(key, fallback)


# ============ 实时视频流 ============
# 由 qishui_gui 创建并注入；一旦有活流，截图就走解码帧，不再 adb screencap。
_DEVICE_STREAM = None


def set_device_stream(stream):
    global _DEVICE_STREAM
    _DEVICE_STREAM = stream


def get_device_stream():
    return _DEVICE_STREAM


def _stream_frame(after=0.0, timeout=0.0):
    """从活流取一帧解码画面；没有流或流断了返回 None。"""
    stream = _DEVICE_STREAM
    if stream is None:
        return None
    try:
        if not stream.alive():
            return None
        img, ts = stream.wait_frame(after=after, timeout=timeout) if timeout else stream.frame()
    except Exception:
        return None
    if img is None:
        return None
    # 手机端为了 30fps 会把画面缩到 720 宽编码，识别/点击都按设备真实分辨率算，
    # 所以这里把流帧放大回设备尺寸，坐标才能 1:1 对上 input tap
    try:
        dw, dh = screen_size()
    except Exception:
        dw, dh = 0, 0
    h, w = img.shape[:2]
    if dw and dh and (w != dw or h != dh):
        import cv2
        img = cv2.resize(img, (int(dw), int(dh)), interpolation=cv2.INTER_LINEAR)
    return img


def _apply_profile_settings():
    """把 device_profile.json 里的平台配置同步到模块全局。"""
    global PLATFORM, IOS_WDA_URL, IOS_BUNDLE_ID
    p = PROFILE or {}
    platform = str(p.get("platform") or "android").strip().lower()
    PLATFORM = platform if platform in ("android", "ios") else "android"
    IOS_WDA_URL = (p.get("ios_wda") or "http://127.0.0.1:8100").strip().rstrip("/")
    IOS_BUNDLE_ID = (p.get("ios_bundle") or "com.soda.music").strip()


def configure_platform(platform=None, wda=None, bundle=None):
    """页面上临时切换平台时调用；不写文件，点保存后才持久化。"""
    global PLATFORM, IOS_WDA_URL, IOS_BUNDLE_ID, IOS_LAST_ERROR, IOS_CORE_LAST_ERROR, screen_cache
    platform = str(platform or "").strip().lower()
    if platform in ("android", "ios"):
        PLATFORM = platform
    if wda is not None:
        IOS_WDA_URL = str(wda).strip().rstrip("/") or "http://127.0.0.1:8100"
    if bundle is not None:
        IOS_BUNDLE_ID = str(bundle).strip() or "com.soda.music"
    IOS_LAST_ERROR = ""
    IOS_CORE_LAST_ERROR = ""
    screen_cache = None
    _device_cache.update(v=None, ts=0.0)
    _ios_device_cache.update(v=None, ts=0.0)
    _wda_status_cache.update(v=None, ts=0.0)
    _wda_session.update(id=None, ts=0.0)
    _wda_window_cache.update(v=None, ts=0.0)
    _wda_app_cache.update(v="", ts=0.0)
    PROFILE["platform"] = PLATFORM
    PROFILE["ios_wda"] = IOS_WDA_URL
    PROFILE["ios_bundle"] = IOS_BUNDLE_ID


def _read_profile_file():
    """读取 device_profile.json 原始内容，不做平台解析。"""
    try:
        with open(PROFILE_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _profile_platform(data, platform=None):
    p = str(platform or (data or {}).get("platform") or "android").strip().lower()
    return p if p in ("android", "ios") else "android"


def read_profile(platform=None):
    """只读参数；platform 可指定读取 Android 或 iOS 的独立配置。"""
    raw = _read_profile_file()
    want = _profile_platform(raw, platform)
    sections = raw.get("profiles")
    if isinstance(sections, dict):
        sec = sections.get(want)
        if isinstance(sec, dict) and sec:
            out = dict(sec)
            out["platform"] = want
            return out
    active = _profile_platform(raw)
    out = {k: v for k, v in raw.items() if k != "profiles"}
    out["platform"] = want
    if want != active:
        out["name"] = ""
        out["width"] = 0
        out["height"] = 0
        if want == "ios":
            out["serial"] = ""
    return out


def load_profile():
    """读取并应用 device_profile.json：机型、平台、WDA、adb 路径等。"""
    global PROFILE
    PROFILE = read_profile()
    _apply_profile_settings()
    load_click_points()
    return PROFILE


try:                      # 导入时就应用一次坐标覆盖，GUI 不必先调 load_profile
    load_click_points()
except Exception:
    CLICK_POINTS = {}


def save_profile(data):
    global PROFILE
    incoming = dict(data or {})
    want = _profile_platform(incoming)
    incoming["platform"] = want
    raw = _read_profile_file()
    sections = raw.get("profiles")
    if not isinstance(sections, dict):
        sections = {}
        old_platform = _profile_platform(raw)
        if raw.get("name") or raw.get("width"):
            sections[old_platform] = {
                k: v for k, v in raw.items() if k != "profiles"
            }
    sections[want] = incoming
    raw.update(incoming)
    raw["profiles"] = sections
    PROFILE = incoming
    _apply_profile_settings()
    configure_platform(PLATFORM, IOS_WDA_URL, IOS_BUNDLE_ID)
    try:
        with open(PROFILE_PATH, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def _profile_serial():
    s = (PROFILE.get("serial") or "").strip()
    return s

click_seq = 0
ocr_engine = None
last_ocr_ts = 0.0
screen_cache = None
muted = False
saved_volume = None
uia_ok = None
uia_fails = 0
last_click = {"target": None, "x": -1, "y": -1, "ts": 0.0}
CLICK_HISTORY = collections.deque(maxlen=80)   # 最近点过的事件，控制台列表用


# ------------------------- adb 基础 -------------------------
_NOWIN = {}
if os.name == "nt":
    _NOWIN["creationflags"] = 0x08000000  # CREATE_NO_WINDOW，避免每次调用闪黑框


def adb_path():
    """按优先级找 adb，换电脑/换手机都不会缺驱动：
    1) 控制台里手填的路径（device_profile.json 的 adb 字段）
    2) 本目录自带的 platform-tools\\adb.exe
    3) 系统 PATH 里的 adb
    4) 常见的 Android SDK / 模拟器安装位置
    """
    exe = "adb.exe" if os.name == "nt" else "adb"

    p = (PROFILE.get("adb") or "").strip().strip('"')
    if p:
        p = os.path.expandvars(os.path.expanduser(p))
        if os.path.isdir(p):
            p = os.path.join(p, exe)
        if os.path.exists(p):
            return p

    for cand in (
        os.path.join(SCRIPT_DIR, "platform-tools", exe),
        os.path.join(SCRIPT_DIR, "platform-tools", "platform-tools", exe),
    ):
        if os.path.exists(cand):
            return cand

    found = shutil.which("adb")
    if found:
        return found

    home = os.path.expanduser("~")
    cands = []
    if os.name == "nt":
        cands += [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk", "platform-tools", exe),
            os.path.join(home, "AppData", "Local", "Android", "Sdk", "platform-tools", exe),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Nox", "bin", "adb.exe"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "BlueStacks_nxt", "HD-Adb.exe"),
            r"C:\platform-tools\adb.exe",
            r"D:\platform-tools\adb.exe",
            r"C:\Android\platform-tools\adb.exe",
            r"D:\Android\platform-tools\adb.exe",
        ]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return "adb"


def _raw_adb(args, binary=False, timeout=20):
    """不带 -s 的底层调用（用于自己枚举设备）"""
    try:
        r = subprocess.run([adb_path()] + args, capture_output=True, timeout=timeout, **_NOWIN)
        if r.returncode != 0:
            return None
        return r.stdout if binary else r.stdout.decode("utf-8", "ignore")
    except Exception:
        return None


_auto_serial = {"v": None, "ts": 0.0}
_device_cache = {"v": None, "ts": 0.0}


def list_devices():
    """解析 adb devices -l，返回所有设备（含 unauthorized / offline 状态）。"""
    out = _raw_adb(["devices", "-l"]) or ""
    items = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        item = {"serial": parts[0], "state": parts[1], "raw": line}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                item[k] = v
        items.append(item)
    return items


def _any_serial():
    """没填序列号时，自动挑第一台在线设备；多台设备也能用"""
    now = time.time()
    if _auto_serial["v"] and now - _auto_serial["ts"] < 30:
        return _auto_serial["v"]
    for dev in list_devices():
        if dev.get("state") == "device":
            _auto_serial["v"] = dev["serial"]
            _auto_serial["ts"] = now
            return dev["serial"]
    _auto_serial["v"] = None
    return None


def _getprop(props, key):
    m = re.search(r"^\[" + re.escape(key) + r"\]:\s*\[(.*?)\]\s*$", props or "", re.M)
    return m.group(1).strip() if m else ""


def _prop_any(props, *keys):
    for key in keys:
        value = _getprop(props, key)
        if value:
            return value
    return ""


def _get_android_device_info(serial=None, force=False):
    """一次性读取设备状态、型号、品牌、Android 版本、分辨率、DPI。

    读取失败时也返回结构化结果和 error 文案，GUI 可以直接显示原因。
    """
    now = time.time()
    if not force and _device_cache["v"] and now - _device_cache["ts"] < 1.5:
        return dict(_device_cache["v"])

    devices = list_devices()
    wanted = (serial or _profile_serial() or "").strip()
    online = [d for d in devices if d.get("state") == "device"]
    selected = None
    if wanted:
        selected = next((d for d in devices if d.get("serial") == wanted), None)
    if selected is None and online:
        selected = online[0]
    if selected is None and devices:
        selected = devices[0]

    info = {
        "connected": False,
        "state": "no_device",
        "serial": "",
        "model": "",
        "brand": "",
        "manufacturer": "",
        "name": "",
        "android": "",
        "sdk": "",
        "build": "",
        "device": "",
        "width": 0,
        "height": 0,
        "physical_width": 0,
        "physical_height": 0,
        "density": 0,
        "physical_density": 0,
        "error": "",
    }

    if selected is None:
        info["error"] = "未检测到设备：请检查 USB 连接与「USB 调试」授权"
        _device_cache.update(v=info, ts=now)
        return dict(info)

    info["serial"] = selected.get("serial", "")
    info["state"] = selected.get("state", "unknown")
    if info["state"] == "unauthorized":
        info["error"] = "设备未授权：请在手机上点「允许 USB 调试」后重试"
    elif info["state"] == "offline":
        info["error"] = "设备离线：请重新插拔数据线后重试"
    elif info["state"] != "device":
        info["error"] = "设备状态异常：%s" % info["state"]
    if info["error"]:
        _device_cache.update(v=info, ts=now)
        return dict(info)

    sn = info["serial"]
    props = adb(["shell", "getprop"], serial=sn, timeout=10) or ""
    info["model"] = (_prop_any(props, "ro.product.model", "ro.product.marketname",
                               "ro.product.odm.model", "ro.product.vendor.model",
                               "ro.product.system.model")
                     or selected.get("model", ""))
    info["brand"] = _prop_any(props, "ro.product.brand", "ro.product.vendor.brand",
                              "ro.product.manufacturer")
    info["manufacturer"] = _prop_any(props, "ro.product.manufacturer",
                                     "ro.product.vendor.manufacturer")
    info["android"] = _prop_any(props, "ro.build.version.release",
                                "ro.system.build.version.release",
                                "ro.vendor.build.version.release")
    info["sdk"] = _prop_any(props, "ro.build.version.sdk",
                            "ro.system.build.version.sdk")
    info["build"] = _prop_any(props, "ro.build.display.id", "ro.build.id")
    info["device"] = _prop_any(props, "ro.product.device", "ro.product.vendor.device")
    if not info["serial"]:
        info["serial"] = (adb(["get-serialno"], serial=sn, timeout=5) or "").strip()

    size_out = adb(["shell", "wm", "size"], serial=sn) or ""
    ms = re.findall(r"(\d{3,5})\s*x\s*(\d{3,5})", size_out)
    if ms:
        info["physical_width"], info["physical_height"] = int(ms[0][0]), int(ms[0][1])
        info["width"], info["height"] = int(ms[-1][0]), int(ms[-1][1])

    density_out = adb(["shell", "wm", "density"], serial=sn) or ""
    dm = re.findall(r"density:\s*(\d+)", density_out, re.I)
    if dm:
        info["physical_density"] = int(dm[0])
        info["density"] = int(dm[-1])

    if not info["width"] or not info["height"]:
        for cmd in (["shell", "dumpsys", "display"],
                    ["shell", "dumpsys", "window", "displays"]):
            out = adb(cmd, serial=sn, timeout=10) or ""
            m = re.search(r"(?:cur|init|real|override)[= ]\s*(\d{3,5})x(\d{3,5})",
                          out, re.I)
            if not m:
                m = re.search(r"\b(\d{3,5})\s*x\s*(\d{3,5})\b", out)
            if m:
                info["width"], info["height"] = int(m.group(1)), int(m.group(2))
                if not info["physical_width"]:
                    info["physical_width"], info["physical_height"] = info["width"], info["height"]
                break

    if not info["width"] or not info["height"]:
        png = adb(["exec-out", "screencap", "-p"], binary=True, serial=sn, timeout=10)
        pw, ph = _png_size(png)
        if pw and ph:
            info["width"], info["height"] = pw, ph
            info["physical_width"], info["physical_height"] = pw, ph

    if not info["density"]:
        d = _prop_any(props, "ro.sf.lcd_density", "ro.vendor.display.lcd_density")
        if d.isdigit():
            info["density"] = int(d)
    if not info["density"] and info["physical_density"]:
        info["density"] = info["physical_density"]

    brand = info["brand"]
    model = info["model"]
    if not model or model.lower() in ("android", "unknown", "sdk"):
        model = info["device"]
    if brand and model and brand.lower() not in model.lower():
        info["name"] = "%s %s" % (brand, model)
    else:
        info["name"] = model or brand or info["serial"]
    if not info["physical_width"]:
        info["physical_width"], info["physical_height"] = info["width"], info["height"]
    if not info["physical_density"]:
        info["physical_density"] = info["density"]
    info["connected"] = bool(info["width"] and info["height"])
    if not info["connected"]:
        info["error"] = "设备已连接，但读取不到屏幕尺寸：请解锁手机后重试"
    _device_cache.update(v=info, ts=now)
    return dict(info)


# ------------------------- iOS / WebDriverAgent -------------------------
_ios_device_cache = {"v": None, "ts": 0.0}
_wda_status_cache = {"v": None, "ts": 0.0}
_wda_session = {"id": None, "ts": 0.0}
_wda_window_cache = {"v": None, "ts": 0.0}
_wda_app_cache = {"v": "", "ts": 0.0}


def _wda_request(path, method="GET", payload=None, timeout=4):
    global IOS_LAST_ERROR
    url = IOS_WDA_URL + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8", "ignore"))
    except Exception as e:
        IOS_LAST_ERROR = "%s %s: %s" % (method, path, e)
        return None


def _wda_value(raw):
    if isinstance(raw, dict):
        value = raw.get("value")
        if isinstance(value, dict):
            return value
    return {}


def _wda_error(raw):
    value = _wda_value(raw)
    err = value.get("error")
    if err and str(err).lower() not in ("", "success", "none"):
        return str(err)
    return ""


def _wda_status(force=False):
    now = time.time()
    ttl = 2.0 if _wda_status_cache["v"] is not None else 5.0
    if not force and now - _wda_status_cache["ts"] < ttl:
        return _wda_status_cache["v"]
    raw = _wda_request("/status", timeout=3)
    _wda_status_cache.update(v=raw, ts=now)
    return raw


def _ios_core_backend():
    import ios_core
    return ios_core.backend()


def ios_core_ready():
    try:
        return bool(_ios_core_backend().is_ready)
    except Exception:
        return False


def ios_prepare(serial=None):
    """准备 iOS 27+ 的免签 USB 直连；低版本回退 WDA。返回 (ok, error, code)。"""
    global IOS_CORE_LAST_ERROR, IOS_LAST_ERROR, screen_cache
    try:
        core = _ios_core_backend()
        core.ensure_ready(str(serial or _profile_serial() or ""))
        sw, sh = core.screen_size
        if sw > 0 and sh > 0:
            screen_cache = (int(sw), int(sh))
        IOS_CORE_LAST_ERROR = ""
        IOS_LAST_ERROR = ""
        return True, "", ""
    except Exception as e:
        IOS_CORE_LAST_ERROR = str(e)
        return False, str(e), str(getattr(e, "code", "") or "ios_core")


def _ios_wda_available(force=True):
    raw = _wda_status(force=force)
    value = _wda_value(raw)
    state = str(value.get("state") or "").lower()
    return bool(value) and (state in ("", "success", "ready") or bool(value.get("ready")))


def ios_available():
    return ios_core_ready() or _ios_wda_available()


def _wda_session_id(force=False):
    now = time.time()
    if not force and _wda_session["id"] and now - _wda_session["ts"] < 600:
        return _wda_session["id"]
    sid = ""
    raw = _wda_status()
    if isinstance(raw, dict):
        sid = raw.get("sessionId") or _wda_value(raw).get("sessionId") or ""
    if not sid:
        for payload in ({"capabilities": {"alwaysMatch": {}}}, {"desiredCapabilities": {}}):
            r = _wda_request("/session", "POST", payload, timeout=6)
            if isinstance(r, dict):
                sid = r.get("sessionId") or _wda_value(r).get("sessionId") or ""
            if sid:
                break
    _wda_session.update(id=sid or None, ts=now)
    return sid


def _wda_paths(path):
    sid = _wda_session_id()
    out = []
    if sid:
        out.append("/session/%s%s" % (sid, path))
    out.append(path)
    return out


def _wda_try(paths, method="GET", payload=None, timeout=4):
    for path in paths:
        raw = _wda_request(path, method, payload, timeout)
        if raw is not None and not _wda_error(raw):
            return raw
    return None


def _wda_device_raw():
    raw = _wda_try(_wda_paths("/wda/device/info"), timeout=4)
    return _wda_value(raw)


def _wda_window_size(force=False):
    now = time.time()
    if not force and _wda_window_cache["v"] and now - _wda_window_cache["ts"] < 30:
        return _wda_window_cache["v"]
    raw = _wda_try(_wda_paths("/window/size"), timeout=4)
    value = _wda_value(raw)
    try:
        w = int(float(value.get("width") or value.get("screenWidth") or 0))
        h = int(float(value.get("height") or value.get("screenHeight") or 0))
    except Exception:
        w = h = 0
    if w > 0 and h > 0:
        _wda_window_cache.update(v=(w, h), ts=now)
        return w, h
    return _wda_window_cache["v"]


def _wda_screenshot_png(timeout=8):
    raw = _wda_try(_wda_paths("/screenshot"), timeout=timeout)
    if not isinstance(raw, dict):
        return None
    value = raw.get("value")
    if isinstance(value, dict):
        value = value.get("screenshot") or value.get("data")
    if isinstance(value, str) and value:
        try:
            return base64.b64decode(value)
        except Exception:
            return None
    return None


_PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _strip_png(data):
    """多显示器机型 screencap 会在 PNG 前打一行 [Warning]，污染二进制流，
    这里截取真正的 PNG 起点，避免 cv2.imdecode 直接返回 None（画面空白、读不到屏幕）。"""
    if not data:
        return None
    idx = data.find(_PNG_SIG)
    if idx < 0:
        return None
    return data[idx:] if idx else data


def _find_raw_header(data):
    """在 screencap 原始（无 -p）输出里定位 12 字节头。
    头部前面可能被 [Warning] 文字污染，所以从前往后试。返回 (offset, w, h, fmt)。"""
    n = len(data)
    limit = min(n - 16, 4096)
    for off in range(0, max(0, limit)):
        w = int.from_bytes(data[off:off + 4], "little")
        h = int.from_bytes(data[off + 4:off + 8], "little")
        fmt = int.from_bytes(data[off + 8:off + 12], "little")
        if not (100 <= w <= 5000 and 100 <= h <= 5000 and 1 <= fmt <= 4):
            continue
        bpp = 4 if fmt in (1, 2) else (3 if fmt == 3 else 2)
        if n - (off + 12) >= w * h * bpp:
            return off + 12, w, h, fmt
    return None


def _decode_raw_capture(data):
    """把 screencap 原始帧转成 BGR 图。比 PNG 少一次设备端压缩，实测快 25%~30%。"""
    import cv2
    import numpy as np
    found = _find_raw_header(data or b"")
    if not found:
        return None
    off, w, h, fmt = found
    try:
        if fmt in (1, 2):  # RGBA_8888 / RGBX_8888
            arr = np.frombuffer(data[off:off + w * h * 4], np.uint8).reshape(h, w, 4)
            return cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
        if fmt == 3:  # RGB_888
            arr = np.frombuffer(data[off:off + w * h * 3], np.uint8).reshape(h, w, 3)
            return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    except Exception:
        return None
    return None


def _png_size(data):
    data = _strip_png(data)
    if not data or len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return 0, 0
    try:
        return (int.from_bytes(data[16:20], "big"),
                int.from_bytes(data[20:24], "big"))
    except Exception:
        return 0, 0


_IOS_MODEL_NAMES = {
    "iPhone8,1": "iPhone 6s",
    "iPhone8,2": "iPhone 6s Plus",
    "iPhone8,4": "iPhone SE (1st)",
    "iPhone9,1": "iPhone 7",
    "iPhone9,2": "iPhone 7 Plus",
    "iPhone9,3": "iPhone 7",
    "iPhone9,4": "iPhone 7 Plus",
    "iPhone10,1": "iPhone 8",
    "iPhone10,2": "iPhone 8 Plus",
    "iPhone10,3": "iPhone X",
    "iPhone10,4": "iPhone 8",
    "iPhone10,5": "iPhone 8 Plus",
    "iPhone10,6": "iPhone X",
    "iPhone11,2": "iPhone XS",
    "iPhone11,4": "iPhone XS Max",
    "iPhone11,6": "iPhone XS Max",
    "iPhone11,8": "iPhone XR",
    "iPhone12,1": "iPhone 11",
    "iPhone12,3": "iPhone 11 Pro",
    "iPhone12,5": "iPhone 11 Pro Max",
    "iPhone12,8": "iPhone SE (2nd)",
    "iPhone13,1": "iPhone 12 mini",
    "iPhone13,2": "iPhone 12",
    "iPhone13,3": "iPhone 12 Pro",
    "iPhone13,4": "iPhone 12 Pro Max",
    "iPhone14,2": "iPhone 13 Pro",
    "iPhone14,3": "iPhone 13 Pro Max",
    "iPhone14,4": "iPhone 13 mini",
    "iPhone14,5": "iPhone 13",
    "iPhone14,6": "iPhone SE (3rd)",
    "iPhone14,7": "iPhone 14",
    "iPhone14,8": "iPhone 14 Plus",
    "iPhone15,2": "iPhone 14 Pro",
    "iPhone15,3": "iPhone 14 Pro Max",
    "iPhone15,4": "iPhone 15",
    "iPhone15,5": "iPhone 15 Plus",
    "iPhone16,1": "iPhone 15 Pro",
    "iPhone16,2": "iPhone 15 Pro Max",
    "iPhone17,1": "iPhone 16 Pro",
    "iPhone17,2": "iPhone 16 Pro Max",
    "iPhone17,3": "iPhone 16",
    "iPhone17,4": "iPhone 16 Plus",
    "iPhone17,5": "iPhone 16e",
    "iPhone18,1": "iPhone 17 Pro",
    "iPhone18,2": "iPhone 17 Pro Max",
    "iPhone18,3": "iPhone 17",
    "iPhone18,4": "iPhone Air",
}

# 仅用于“开发者模式尚未开启、CoreDevice 还读不到显示器信息”时先把物理分辨率
# 显示出来。开启开发者模式后会以设备真实回报的 currentMode.size 为准。
_IOS_MODEL_SCREENS = {
    "iPhone12,1": (828, 1792, 2),
    "iPhone12,3": (1125, 2436, 3),
    "iPhone12,5": (1242, 2688, 3),
    "iPhone12,8": (750, 1334, 2),
    "iPhone13,1": (1080, 2340, 3),
    "iPhone13,2": (1170, 2532, 3),
    "iPhone13,3": (1170, 2532, 3),
    "iPhone13,4": (1284, 2778, 3),
    "iPhone14,2": (1170, 2532, 3),
    "iPhone14,3": (1284, 2778, 3),
    "iPhone14,4": (1080, 2340, 3),
    "iPhone14,5": (1170, 2532, 3),
    "iPhone14,6": (750, 1334, 2),
    "iPhone14,7": (1170, 2532, 3),
    "iPhone14,8": (1284, 2778, 3),
    "iPhone15,2": (1179, 2556, 3),
    "iPhone15,3": (1290, 2796, 3),
    "iPhone15,4": (1179, 2556, 3),
    "iPhone15,5": (1290, 2796, 3),
    "iPhone16,1": (1179, 2556, 3),
    "iPhone16,2": (1290, 2796, 3),
    "iPhone17,1": (1206, 2622, 3),
    "iPhone17,2": (1320, 2868, 3),
    "iPhone17,3": (1179, 2556, 3),
    "iPhone17,4": (1290, 2796, 3),
    "iPhone17,5": (1170, 2532, 3),
    "iPhone18,1": (1206, 2622, 3),
    "iPhone18,2": (1320, 2868, 3),
    "iPhone18,3": (1206, 2622, 3),
    "iPhone18,4": (1260, 2736, 3),
}


def _ios_marketing_name(model, name=""):
    raw = str(model or "").strip()
    m = re.search(r"(iPhone\d+,\d+|iPad\d+,\d+|iPod\d+,\d+)", raw)
    if m:
        return _IOS_MODEL_NAMES.get(m.group(1), m.group(1))
    if raw and raw.lower() not in ("iphone", "ipad", "apple", "ios"):
        return raw
    clean_name = str(name or "").strip()
    if clean_name and clean_name.lower() not in ("iphone", "ipad", "apple", "ios"):
        return clean_name
    if raw.lower().startswith("ipad"):
        return "iPad"
    return "iPhone"


def _wda_scalar(path):
    """读取 WDA 只返回字符串的接口，如 /wda/device/name。"""
    raw = _wda_try(_wda_paths(path), timeout=2)
    if not isinstance(raw, dict):
        return ""
    value = raw.get("value")
    if isinstance(value, (str, int, float)):
        return str(value).strip()
    if isinstance(value, dict):
        for key in ("value", "name", "model", "udid", "version"):
            if value.get(key):
                return str(value[key]).strip()
    return ""


def get_ios_device_info(force=False):
    global screen_cache, IOS_CORE_LAST_ERROR
    now = time.time()
    if not force and _ios_device_cache["v"] and now - _ios_device_cache["ts"] < 4.0:
        return dict(_ios_device_cache["v"])
    info = {
        "connected": False,
        "ready": False,
        "state": "no_device",
        "platform": "ios",
        "driver": "",
        "serial": "",
        "model": "",
        "device_model": "",
        "brand": "Apple",
        "manufacturer": "Apple",
        "name": "",
        "device_name": "",
        "android": "",
        "ios": "",
        "sdk": "",
        "build": "",
        "wda_version": "",
        "width": 0,
        "height": 0,
        "physical_width": 0,
        "physical_height": 0,
        "points_width": 0,
        "points_height": 0,
        "scale": 0,
        "density": 0,
        "wda": IOS_WDA_URL,
        "bundle": IOS_BUNDLE_ID,
        "developer_mode": None,
        "needs_wda": False,
        "error": "",
        "hint": "",
    }

    core_probe = {}
    core = None
    try:
        core = _ios_core_backend()
        core_probe = core.probe(_profile_serial(), force=force)
    except Exception as e:
        IOS_CORE_LAST_ERROR = str(e)

    version = str(core_probe.get("ios") or "")
    try:
        version_parts = [int(part) for part in version.split(".")[:2]]
    except Exception:
        version_parts = []
    major = version_parts[0] if version_parts else 0
    minor = version_parts[1] if len(version_parts) > 1 else 0
    core_ready = bool(core is not None and core.is_ready)
    wda_ready = _ios_wda_available(force=False)
    prefer_wda = bool(0 < major < 27 and wda_ready)
    if core_probe and not prefer_wda and (major >= 17 or core_ready or not wda_ready):
        model = str(core_probe.get("model") or "")
        physical_w, physical_h, scale = _IOS_MODEL_SCREENS.get(model, (0, 0, 0))
        dw, dh = core.display_size
        sw, sh = core.screen_size
        if dw and dh:
            physical_w, physical_h = dw, dh
        if sw and sh:
            physical_w, physical_h = sw, sh
            info["width"], info["height"] = sw, sh
        info["name"] = _ios_marketing_name(model, core_probe.get("name"))
        info["device_name"] = str(core_probe.get("name") or "")
        info["model"] = model
        info["device_model"] = model
        info["serial"] = str(core_probe.get("udid") or "")
        info["ios"] = version
        info["build"] = str(core_probe.get("build") or "")
        info["physical_width"], info["physical_height"] = physical_w, physical_h
        if not info["width"]:
            info["width"], info["height"] = physical_w, physical_h
        if scale:
            info["scale"] = int(scale)
            info["points_width"] = int(round(physical_w / scale)) if physical_w else 0
            info["points_height"] = int(round(physical_h / scale)) if physical_h else 0
            info["density"] = int(round(scale * 160))
        info["developer_mode"] = core_probe.get("developer_mode")
        info["connected"] = True
        info["ready"] = core_ready
        info["state"] = "device" if core_ready else "usb"
        if core_ready:
            info["driver"] = "CoreDevice USB"
        elif 0 < major < 27:
            info["driver"] = "USB · 需 WDA"
            info["needs_wda"] = True
        else:
            info["driver"] = "USB"
        if core_ready and info["width"] and info["height"]:
            screen_cache = (int(info["width"]), int(info["height"]))
        if core_probe.get("developer_mode") is False:
            info["error"] = "iPhone 已连接；请开启「开发者模式」后重启手机"
            info["hint"] = ("设置 → 隐私与安全性 → 开发者模式。开启并重启后，"
                            "无需安装证书即可直接控制 iPhone。")
        elif major and major < 17:
            info["error"] = "iOS 16 及以下未纳入当前兼容范围"
            info["hint"] = "当前版本支持 iOS 17.0 及以上，请先升级 iPhone 系统。"
        elif 0 < major < 27 and not core_ready:
            info["error"] = f"iOS {version} 不支持免签自动点击"
            info["hint"] = (
                "Apple 从 iOS 27.0 才开放免签触控通道。"
                "请点开控制台右侧「旧版 iPhone 兼容通道」，"
                "按向导自动安装并启动 WDA。"
            )
        elif not core_ready:
            info["hint"] = "USB 已连接。点「开始」时会自动准备免签直连，首次可能需要几分钟。"
        _ios_device_cache.update(v=info, ts=now)
        return dict(info)

    raw = _wda_status(force=force)
    if not raw:
        if core_probe:
            info["connected"] = True
            info["state"] = "usb"
            info["driver"] = "USB"
            info["serial"] = str(core_probe.get("udid") or "")
            info["model"] = str(core_probe.get("model") or "")
            info["ios"] = version
            info["build"] = str(core_probe.get("build") or "")
            info["name"] = _ios_marketing_name(info["model"], core_probe.get("name"))
            info["device_name"] = str(core_probe.get("name") or "")
            info["error"] = "当前 iPhone 系统版本需要使用旧版 WDA 兼容模式"
            info["hint"] = "点开右侧「旧版 iPhone 兼容通道」，按向导一键配置 WDA。"
        else:
            info["error"] = ("未检测到 iPhone。请用 USB 数据线连接，解锁手机并点「信任此电脑」。"
                             + ((" " + IOS_CORE_LAST_ERROR) if IOS_CORE_LAST_ERROR else ""))
        _ios_device_cache.update(v=info, ts=now)
        return dict(info)

    value = _wda_value(raw)
    dev = _wda_device_raw()
    os_info = dev.get("os") if isinstance(dev.get("os"), dict) else {}
    status_os = value.get("os") if isinstance(value.get("os"), dict) else {}
    build_info = value.get("build") if isinstance(value.get("build"), dict) else {}
    win_w, win_h = _wda_window_size(force=force)
    png_w, png_h = _png_size(_wda_screenshot_png())

    name = dev.get("name") or value.get("deviceName") or value.get("device") or ""
    model = dev.get("model") or value.get("model") or value.get("deviceModel") or ""
    if not model or model.lower() in ("iphone", "ipad"):
        model = _wda_scalar("/wda/device/model") or model or value.get("device") or ""
    if not name or name.lower() in ("iphone", "ipad", "apple"):
        name = _wda_scalar("/wda/device/name") or name or value.get("device") or "iPhone"
    version = (os_info.get("version") or status_os.get("version")
               or value.get("productVersion") or dev.get("version")
               or _wda_scalar("/wda/device/version") or "")
    udid = (value.get("udid") or dev.get("udid") or value.get("deviceUDID")
            or _wda_scalar("/wda/device/udid") or "")

    scale = 0.0
    if png_w and win_w:
        scale = png_w / float(win_w)
    elif png_w and not win_w:
        screen_raw = _wda_try(_wda_paths("/wda/screen"), timeout=3)
        screen_value = _wda_value(screen_raw)
        try:
            scale = float(screen_value.get("scale") or 0)
        except Exception:
            scale = 0.0
        if scale > 0:
            win_w, win_h = int(round(png_w / scale)), int(round(png_h / scale))

    info["name"] = _ios_marketing_name(model, name)
    info["model"] = model
    info["device_model"] = model
    info["ios"] = version
    info["serial"] = udid
    info["wda_version"] = str(build_info.get("version") or value.get("version") or "")
    info["build"] = str(build_info.get("productVersion") or build_info.get("id") or "")
    info["physical_width"], info["physical_height"] = png_w, png_h
    info["points_width"], info["points_height"] = win_w, win_h
    info["width"], info["height"] = (png_w, png_h) if png_w and png_h else (win_w, win_h)
    if not info["physical_width"]:
        info["physical_width"], info["physical_height"] = info["width"], info["height"]
    if scale > 0:
        info["scale"] = round(scale, 2)
        info["density"] = int(round(scale * 160))
    info["connected"] = bool(win_w and win_h)
    info["ready"] = info["connected"]
    info["state"] = "device" if info["connected"] else "wda"
    info["driver"] = "WebDriverAgent"
    if not info["connected"]:
        info["error"] = "WDA 已连接，但读不到窗口尺寸（请确认 /window/size 可用）"
    _ios_device_cache.update(v=info, ts=now)
    return dict(info)


def get_device_info(serial=None, force=False):
    if PLATFORM == "ios":
        return get_ios_device_info(force=force)
    return _get_android_device_info(serial=serial, force=force)


def adb(args, binary=False, timeout=20, serial=None):
    """执行 adb 命令，失败/超时返回 None"""
    try:
        cmd = [adb_path()]
        sn = "" if (args and args[0] == "devices") else (serial or _profile_serial() or _any_serial())
        if sn:
            cmd += ["-s", sn]
        r = subprocess.run(cmd + args, capture_output=True, timeout=timeout, **_NOWIN)
        if r.returncode != 0:
            return None
        return r.stdout if binary else r.stdout.decode("utf-8", "ignore")
    except Exception:
        return None


def screen_size():
    """返回逻辑分辨率 (宽, 高)。
    注意：wm size 可能同时有 Physical 和 Override，screencap / input tap 用的是
    Override（逻辑分辨率），所以取最后一个匹配值。"""
    global screen_cache
    if screen_cache:
        return screen_cache
    if PLATFORM == "ios":
        try:
            sw, sh = _ios_core_backend().screen_size
            if sw > 0 and sh > 0:
                screen_cache = (int(sw), int(sh))
                return screen_cache
        except Exception:
            pass
        img = ios_screenshot()
        if img is not None:
            return screen_cache
        wh = _wda_window_size(force=True)
        if wh:
            screen_cache = wh
        else:
            screen_cache = (int(PROFILE.get("width") or 0) or 1170,
                            int(PROFILE.get("height") or 0) or 2532)
        return screen_cache
    out = adb(["shell", "wm", "size"]) or ""
    ms = re.findall(r"(\d+)x(\d+)", out)
    if ms:
        screen_cache = (int(ms[-1][0]), int(ms[-1][1]))
    else:
        try:
            _pw = int(PROFILE.get("width") or 0)
            _ph = int(PROFILE.get("height") or 0)
        except Exception:
            _pw, _ph = 0, 0
        screen_cache = (_pw or 1080, _ph or 2400)
    return screen_cache


def set_screen_size(w, h):
    global screen_cache
    if w and h:
        screen_cache = (int(w), int(h))


def ios_screenshot():
    png = None
    try:
        core = _ios_core_backend()
        if core.is_ready:
            png = core.screenshot_png()
    except Exception:
        png = None
    if not png:
        png = _wda_screenshot_png()
    if not png:
        return None
    try:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        return None
    if img is not None:
        h, w = img.shape[:2]
        set_screen_size(w, h)
    return img


def _ios_point_scale():
    win = _wda_window_size()
    img = screen_cache
    if not win or not img:
        return 1.0, 1.0
    return (img[0] / float(win[0]), img[1] / float(win[1]))


def ios_tap(x, y):
    try:
        core = _ios_core_backend()
        if core.is_ready:
            return core.tap(x, y)
    except Exception:
        pass
    sx, sy = _ios_point_scale()
    payload = {"x": int(round(x / sx)), "y": int(round(y / sy))}
    raw = _wda_try(_wda_paths("/wda/tap/0"), "POST", payload, timeout=5)
    if raw is None:
        raw = _wda_try(_wda_paths("/wda/tap"), "POST", payload, timeout=5)
    return raw is not None


def ios_swipe(x1, y1, x2, y2, duration_ms=300):
    try:
        core = _ios_core_backend()
        if core.is_ready:
            return core.swipe(x1, y1, x2, y2, duration_ms)
    except Exception:
        pass
    sx, sy = _ios_point_scale()
    payload = {
        "fromX": int(round(x1 / sx)), "fromY": int(round(y1 / sy)),
        "toX": int(round(x2 / sx)), "toY": int(round(y2 / sy)),
        "duration": max(0.05, float(duration_ms) / 1000.0),
    }
    raw = _wda_try(_wda_paths("/wda/dragfromtoforduration"), "POST", payload, timeout=8)
    return raw is not None


def ios_back():
    w, h = screen_size()
    return ios_swipe(2, h // 2, int(w * 0.65), h // 2, 260)


def ios_current_app():
    try:
        core = _ios_core_backend()
        if core.is_ready:
            return core.current_bundle()
    except Exception:
        pass
    now = time.time()
    if _wda_app_cache["v"] and now - _wda_app_cache["ts"] < 1.5:
        return _wda_app_cache["v"]
    raw = _wda_try(_wda_paths("/wda/activeAppInfo"), timeout=2)
    value = _wda_value(raw)
    bundle = value.get("bundleId") or value.get("bundleID") or value.get("name") or ""
    _wda_app_cache.update(v=bundle, ts=now)
    return bundle


def ios_terminate_app(bundle=None):
    bundle = bundle or IOS_BUNDLE_ID
    try:
        core = _ios_core_backend()
        if core.is_ready:
            _wda_app_cache["ts"] = 0.0
            return core.terminate_app(bundle)
    except Exception:
        pass
    raw = _wda_try(_wda_paths("/wda/apps/terminate"), "POST",
                   {"bundleId": bundle}, timeout=6)
    _wda_app_cache["ts"] = 0.0
    return raw is not None


def ios_launch_app(bundle=None):
    bundle = bundle or IOS_BUNDLE_ID
    try:
        core = _ios_core_backend()
        if core.is_ready:
            _wda_app_cache["ts"] = 0.0
            return core.launch_app(bundle)
    except Exception:
        pass
    payload = {"bundleId": bundle, "arguments": [], "environment": {}}
    raw = _wda_try(_wda_paths("/wda/apps/launch"), "POST", payload, timeout=12)
    _wda_app_cache["ts"] = 0.0
    return raw is not None


def ios_app_state(bundle=None):
    bundle = bundle or IOS_BUNDLE_ID
    try:
        core = _ios_core_backend()
        if core.is_ready:
            return 4 if core.app_running(bundle) else 1
    except Exception:
        pass
    raw = _wda_try(_wda_paths("/wda/apps/state"), "POST",
                   {"bundleId": bundle}, timeout=4)
    value = _wda_value(raw)
    try:
        return int(value.get("state"))
    except Exception:
        return None


def tap_device(x, y):
    if PLATFORM == "ios":
        return ios_tap(x, y)
    adb(["shell", "input", "tap", str(x), str(y)])
    return True


def back_device():
    if PLATFORM == "ios":
        return ios_back()
    adb(["shell", "input", "keyevent", "4"])
    return True


def swipe_device(x1, y1, x2, y2, duration_ms=300):
    if PLATFORM == "ios":
        return ios_swipe(x1, y1, x2, y2, duration_ms)
    adb(["shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms)])
    return True


# ------------------------- 文字匹配 -------------------------
def normalize_text(s):
    if not s:
        return ""
    s = s.strip().replace(" ", "").replace("\u3000", "")
    s = re.sub(r"[×xX✕✖·•\|丨\[\]【】()（）\d:：，,。.]+$", "", s)
    s = re.sub(r"^[×xX✕✖·•\|丨]+", "", s)
    s = s.replace("领収", "领取").replace("领职", "领取").replace("领敢", "领取")
    s = s.replace("奨", "奖").replace("奬", "奖").replace("勵", "励")
    return s


def text_match(recognized, target):
    a = normalize_text(recognized)
    b = normalize_text(target)
    if not a:
        return False
    if a == b or b in a:
        return True
    # 识别结果比目标短时，只允许 3 字以上的子串（避免“广告”误配“关闭广告”）
    if len(a) >= 3 and a in b:
        return True
    if not FUZZY:
        return False
    hit = sum(1 for ch in b if ch in a)
    return hit >= max(2, len(b) - 1)


def in_roi(cx, cy, sw, sh, target):
    roi = TARGET_ROI.get(target, {"x": (0.0, 1.0), "y": (0.0, 1.0)})
    (x0, x1), (y0, y1) = roi["x"], roi["y"]
    return x0 * sw <= cx <= x1 * sw and y0 * sh <= cy <= y1 * sh


# ------------------------- 通道一：OCR（主） -------------------------
def ocr_available():
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        from rapidocr_onnxruntime import RapidOCR  # noqa: F401
        return True
    except Exception:
        return False


def get_ocr():
    global ocr_engine
    if ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        # 默认单线程推理一屏要 1.5~3 秒，开 8 线程后约 0.5 秒；
        # 留出余量给视频编码，别把 20 核全占了
        ocr_engine = RapidOCR(det_limit_side_len=512, det_limit_type="max",
                              intra_op_num_threads=8, inter_op_num_threads=1)
    return ocr_engine


_frame_cache = {"img": None, "ts": 0.0, "ret_ts": 0.0,
                "last_click": 0.0, "last_req": 0.0, "thread": None}


def _capture_frame():
    """真正抓一帧：有实时流就取解码帧，否则走 screencap（原始帧优先，失败退 PNG）。"""
    import cv2
    import numpy as np
    img = _stream_frame()
    if img is not None:
        return img
    if RAW_CAPTURE:
        img = _decode_raw_capture(adb(["exec-out", "screencap"], binary=True, timeout=10))
    if img is None:
        data = _strip_png(adb(["exec-out", "screencap", "-p"], binary=True, timeout=10))
        if not data:
            return None
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is not None:
        h, w = img.shape[:2]
        set_screen_size(w, h)  # 以真实截图为准，避免 wm size 分辨率不一致
    return img


def _prefetch_loop():
    """后台连续抓帧；没人用画面时降频，避免空转占 CPU/USB。

    有实时流时这个线程直接闲置——流本身每帧都在更新，不需要再截图。
    """
    cache = _frame_cache
    while True:
        try:
            if _DEVICE_STREAM is not None and _DEVICE_STREAM.alive():
                time.sleep(0.5)
                continue
            if time.time() - cache["last_req"] > 1.5:
                time.sleep(0.8)
                continue
            img = _capture_frame()
            if img is not None:
                cache["img"] = img
                cache["ts"] = time.time()
            else:
                time.sleep(0.2)
        except Exception:
            time.sleep(0.3)


def screenshot():
    """取最新一帧。有实时流时直接取解码帧（毫秒级），否则走后台预抓帧流水线。"""
    if PLATFORM == "ios":
        return ios_screenshot()
    cache = _frame_cache
    cache["last_req"] = time.time()

    # 实时流优先：等一个"点击之后"的新帧，最多 0.4 秒
    if _DEVICE_STREAM is not None and _DEVICE_STREAM.alive():
        want = cache["last_click"]
        img = _stream_frame(after=want, timeout=0.4)
        if img is not None:
            cache["img"], cache["ts"], cache["ret_ts"] = img, time.time(), time.time()
            return img

    if not PREFETCH:
        img = _capture_frame()
        if img is not None:
            cache["img"], cache["ts"], cache["ret_ts"] = img, time.time(), time.time()
        return img
    th = cache["thread"]
    if th is None or not th.is_alive():
        t = threading.Thread(target=_prefetch_loop, name="qishui-capture", daemon=True)
        cache["thread"] = t
        t.start()

    deadline = time.time() + 0.65
    while True:
        img = cache["img"]
        ts = cache["ts"]
        if (img is not None
                and ts > cache["last_click"]          # 点击之后必须拿新帧，别拿旧画面做判断
                and ts != cache["ret_ts"]
                and time.time() - ts < 2.0):
            cache["ret_ts"] = ts
            return img
        if time.time() >= deadline:
            break
        time.sleep(0.03)

    img = _capture_frame()
    if img is not None:
        cache["img"] = img
        cache["ts"] = time.time()
        cache["ret_ts"] = cache["ts"]
    return img


FREE_DAYS_RE = re.compile(r"免费听\s*(\d{1,3})\s*天")
REWARD_DAYS_RE = re.compile(r"第\s*(\d{1,3})\s*[日天]")


def sync_days(max_back=3):
    """尽力读真实免费听天数：当前页读不到就往回退到首页读，读完再点「免费听」回到广告。"""
    n = read_free_days()
    if n is not None:
        return n
    for _ in range(max_back):
        back_device()
        time.sleep(0.9)
        FOCUS_CACHE["ts"] = 0
        n = read_free_days()
        if n is not None:
            return n
    return None


def _parse_free_days_nodes(nodes):
    """只认首页「免费听N天」，不要把奖励弹窗里的「第N天」当成总天数。"""
    for row in nodes or []:
        raw = str(row[0] or "")
        compact = raw.replace(" ", "").replace("\u3000", "").replace("\n", "")
        m = FREE_DAYS_RE.search(compact)
        if not m:
            continue
        try:
            value = int(m.group(1))
        except Exception:
            continue
        if 0 <= value <= 999:
            return value
    return None


def parse_free_days(nodes):
    """从 ocr_nodes 的结果里解析真实免费听天数，解析不到返回 None。"""
    return _parse_free_days_nodes(nodes)


def parse_reward_days(nodes):
    """从「恭喜获得 · 第N日畅听」弹窗读取当前累计天数。"""
    for row in nodes or []:
        raw = str(row[0] or "")
        compact = raw.replace(" ", "").replace("\u3000", "").replace("\n", "")
        if "畅听" not in compact and "免费听" not in compact:
            continue
        m = REWARD_DAYS_RE.search(compact)
        if not m:
            continue
        try:
            value = int(m.group(1))
        except Exception:
            continue
        if 0 <= value <= 999:
            return value
    return None


def read_free_days(fast=False, screen=None):
    """读首页「免费听N天」；fast=True 时只识别右下角区域。"""
    if screen is None:
        screen = screenshot()
    if screen is None:
        return None
    try:
        n = _parse_free_days_nodes(_ocr_region(screen, FREE_LISTEN_ROI))
        if n is not None or fast:
            return n
        return _parse_free_days_nodes(ocr_nodes(screen))
    except Exception:
        return None


def ocr_nodes(screen):
    """返回 [(label, cx, cy), ...]，坐标为原图像素"""
    import cv2
    import numpy as np
    h, w = screen.shape[:2]
    scale = 1.0
    img = screen
    if w > OCR_MAX_WIDTH:
        scale = OCR_MAX_WIDTH / float(w)
        img = cv2.resize(screen, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    result, _ = get_ocr()(img, use_cls=False)
    if not result:
        return []
    inv = 1.0 / scale
    items = []
    for row in result:
        if not row or len(row) < 3:
            continue
        box, text, score = row[0], row[1], float(row[2])
        if score < OCR_SCORE:
            continue
        pts = np.array(box, dtype=np.float32)
        cx = float(pts[:, 0].mean()) * inv
        cy = float(pts[:, 1].mean()) * inv
        x1 = int(round(float(pts[:, 0].min()) * inv))
        x2 = int(round(float(pts[:, 0].max()) * inv))
        y1 = int(round(float(pts[:, 1].min()) * inv))
        y2 = int(round(float(pts[:, 1].max()) * inv))
        items.append((str(text), int(round(cx)), int(round(cy)), x1, y1, x2, y2))
    return items


def _ocr_region(screen, roi):
    """只在指定相对区域内做 OCR，并把坐标映射回原图。"""
    if screen is None:
        return []
    h, w = screen.shape[:2]
    x1 = max(0, min(w - 1, int(w * roi[0])))
    y1 = max(0, min(h - 1, int(h * roi[1])))
    x2 = max(x1 + 1, min(w, int(w * roi[2])))
    y2 = max(y1 + 1, min(h, int(h * roi[3])))
    crop = screen[y1:y2, x1:x2]
    if crop.size == 0:
        return []
    out = []
    for row in ocr_nodes(crop):
        out.append((row[0], row[1] + x1, row[2] + y1,
                    row[3] + x1, row[4] + y1, row[5] + x1, row[6] + y1))
    return out


# ------------------------- 通道二：uiautomator（可选） -------------------------
def dump_nodes(timeout=20):
    """返回 [(label, cx, cy), ...]；失败返回 None"""
    if PLATFORM == "ios":
        return None
    adb(["shell", "rm", "-f", DUMP_PATH], timeout=timeout)
    adb(["shell", "uiautomator", "dump", "--compressed", DUMP_PATH], timeout=timeout)
    xml = adb(["shell", "cat", DUMP_PATH], timeout=timeout)
    if not xml or "<hierarchy" not in xml:
        return None
    xml = xml[xml.find("<hierarchy"):]
    end = xml.rfind(">")
    if end > 0:
        xml = xml[: end + 1]
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None

    nodes = []
    for n in root.iter("node"):
        label = (n.get("text") or "").strip() or (n.get("content-desc") or "").strip()
        if not label:
            continue
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", n.get("bounds") or "")
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        nodes.append((label, (x1 + x2) // 2, (y1 + y2) // 2, x1, y1, x2, y2))
    return nodes


def uia_available():
    """启动探测一次；失败则本次会话关闭。"""
    global uia_ok
    if uia_ok is not None:
        return uia_ok
    if PLATFORM == "ios":
        uia_ok = False
        return False
    if USE_UIAUTOMATOR is False:
        uia_ok = False
    elif USE_UIAUTOMATOR is True:
        uia_ok = True
    else:
        print("· 探测 uiautomator …")
        t = time.time()
        uia_ok = dump_nodes(timeout=UIA_TIMEOUT) is not None
        print(f"  {'✅ 可用' if uia_ok else '❌ 不可用（等不到 idle），改用 OCR'}"
              f"（{time.time() - t:.1f}s）")
    return uia_ok


# ------------------------- 点击 -------------------------
def save_debug(screen, x, y, target, label):
    if not SAVE_CLICK_DEBUG or screen is None:
        return
    try:
        import cv2
        os.makedirs(DEBUG_DIR, exist_ok=True)
        vis = screen.copy()
        cv2.drawMarker(vis, (x, y), (0, 0, 255), cv2.MARKER_CROSS, 60, 3)
        cv2.circle(vis, (x, y), 28, (0, 0, 255), 3)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r"[^\w\u4e00-\u9fff]+", "_", target)
        cv2.imwrite(os.path.join(DEBUG_DIR, f"{ts}_{click_seq:04d}_{safe}_{x}_{y}.png"), vis)
    except Exception:
        pass


def do_click(x, y, target, label, source, screen=None):
    """点击并抑制 3 秒内同一坐标的重复点击"""
    global click_seq
    now = time.time()
    if (target == last_click["target"]
            and abs(x - last_click["x"]) < 20
            and abs(y - last_click["y"]) < 20
            and now - last_click["ts"] < 3.0):
        return False

    click_seq += 1
    last_click.update(target=target, x=x, y=y, ts=now)
    _frame_cache["last_click"] = now  # 点完必须等一张更新过的截图，避免拿旧画面反复点
    w, h = screen_size()
    CLICK_HISTORY.append({
        "seq": click_seq,
        "time": datetime.now().strftime("%H:%M:%S"),
        "ts": round(now, 3),
        "target": target, "label": label, "source": source,
        "x": int(x), "y": int(y),
        "xr": round(x / float(w), 4) if w else 0.0,
        "yr": round(y / float(h), 4) if h else 0.0,
    })
    print(f"  >>> 点击 #{click_seq} [{datetime.now():%H:%M:%S}] "
          f"{target} <- 「{label}」 @({x},{y}) via {source}")
    tap_device(x, y)
    save_debug(screen, x, y, target, label)
    return True


def click_history():
    """最近点过的事件，给控制台列表用（新的在前）。"""
    return list(CLICK_HISTORY)[::-1]


def note_click(x, y, target="手动点击", label="", source="控制台"):
    """控制台上直接点画面/按钮时记一条，方便回看和复点。"""
    global click_seq
    click_seq += 1
    now = time.time()
    last_click.update(target=target, x=x, y=y, ts=now)
    w, h = screen_size()
    CLICK_HISTORY.append({
        "seq": click_seq,
        "time": datetime.now().strftime("%H:%M:%S"),
        "ts": round(now, 3),
        "target": target, "label": label, "source": source,
        "x": int(x), "y": int(y),
        "xr": round(x / float(w), 4) if w else 0.0,
        "yr": round(y / float(h), 4) if h else 0.0,
    })
    return True


# 「xx秒后 / xx s 后进入直播间 [取消]」：数字 + 秒/s/S + 后，且同段含「进入直播间」
LIVE_ENTER_RE = re.compile(r"\d+\s*[秒sSｓＳ]\s*后")


def try_cancel_live_enter(nodes, source):
    """检测到「4s后进入直播间」这类倒计时时，点「取消」拦下来，避免被自动带进直播间。"""
    if not nodes:
        return False

    def is_countdown(lbl):
        return bool(LIVE_ENTER_RE.search(lbl)) and ("进入直播间" in lbl)

    if not any(is_countdown(n[0]) for n in nodes):
        return False

    # 优先找独立的「取消」节点
    for n in nodes:
        if normalize_text(n[0]) == "取消":
            print(f"  >>> 拦截「进入直播间」，点取消 <- 「{n[0]}」 @({n[1]},{n[2]})")
            do_click(n[1], n[2], "取消", n[0], source)
            return True

    # 兜底：OCR 把「倒计时 + 取消」并成一段时，点该段右侧（取消在右边）
    for n in nodes:
        lbl = normalize_text(n[0])
        if "取消" in lbl and len(lbl) <= 12:
            x1, x2 = n[3], n[5]
            tx = int(x2 - (x2 - x1) * 0.12)
            print(f"  >>> 拦截「进入直播间」，点取消(合并段右侧) <- 「{n[0]}」 @({tx},{n[2]})")
            do_click(tx, n[2], "取消", n[0], source)
            return True

    # 兜底：实测 OCR 会把「取消」两个字整段吞掉（只剩「4s后进入直播间」），
    # 这时点不到按钮，用返回键把倒计时关掉，否则 4 秒后就被拖进直播间。
    global last_back_ts
    if time.time() - last_back_ts > 2.0:
        last_back_ts = time.time()
        print("  >>> 拦截「进入直播间」：识别不到「取消」，改用返回键")
        back_device()
        return True

    return False


_CROSS_CHARS = "×✕✖╳⨯✗╱"


def _is_cross_label(text):
    t = (text or "").strip()
    if not t or len(t) > 3:
        return False
    return any(c in t for c in _CROSS_CHARS) or t.lower() in ("x", "xx", "xxx")


def _node_box(node):
    if len(node) >= 7:
        return node[3], node[4], node[5], node[6]
    return node[1], node[2], node[1], node[2]


def _nearby_cross_point(nodes, node, sw, sh, vpad=0.8, hwin=0.15):
    """在 pending 节点附近找叉号：同一行 ±vpad*字高，横向 ±max(hwin*屏宽, 2倍字宽)。
    右侧优先，左侧兜底。找不到返回 None。"""
    x1, y1, x2, y2 = _node_box(node)
    w = max(1, x2 - x1)
    h = max(1, y2 - y1)
    span = max(sw * hwin, w * 2.0)
    cands = []
    for n in nodes:
        if not _is_cross_label(n[0]):
            continue
        cx, cy = n[1], n[2]
        if not (y1 - h * vpad <= cy <= y2 + h * vpad):
            continue
        if not (x1 - span <= cx <= x2 + span):
            continue
        cands.append(((0 if cx > node[1] else 1), abs(cx - x2), cx, cy))
    if not cands:
        return None
    cands.sort()
    return (cands[0][2], cands[0][3])


_empty_video_state = {"ts": 0.0, "n": 0}


_CROSS_ONLY = ("×", "✕", "✖", "╳", "X", "x", "⨯")


def find_ocr_cross_point(nodes, sw, sh):
    """先让 OCR 自己报坐标：找右上角那块「只由一个叉号组成」的节点。
    设备原生分辨率（1200 宽）下能稳定认出图标里的 '×'，比像素猜位置更准。
    返回 (x, y)；没有就返回 None。"""
    if not nodes:
        return None
    best = None
    for n in nodes:
        t = (n[0] or "").strip()
        if not t or len(t) > 3:
            continue                      # 「领取成功×」这种长串不算，那是胶囊
        if not all(ch in "".join(_CROSS_ONLY) + " " for ch in t):
            continue
        cx, cy = n[1], n[2]
        if cx < sw * 0.70 or cy > sh * 0.15:
            continue                      # 限定右上角
        key = (cy, -cx)                   # 越靠上、越靠右优先
        if best is None or key < best[0]:
            best = (key, cx, cy)
    return (best[1], best[2]) if best else None


def find_close_icon(screen, roi=None):
    """在右上角找广告页的关闭 X（OCR 读不出来，靠亮度连通域找）。
    返回原图坐标 (x, y)；找不到返回 None。"""
    if screen is None:
        return None
    import cv2
    import numpy as np
    h, w = screen.shape[:2]
    roi = roi or EMPTY_VIDEO_CLOSE_ROI
    x1 = max(0, min(w - 1, int(w * roi[0])))
    y1 = max(0, min(h - 1, int(h * roi[1])))
    x2 = max(x1 + 1, min(w, int(w * roi[2])))
    y2 = max(y1 + 1, min(h, int(h * roi[3])))
    crop = screen[y1:y2, x1:x2]
    if crop.size == 0:
        return None
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    mask = (gray > 200).astype(np.uint8) * 255
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=1)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    icons, discs = [], []
    for c in cnts:
        area = cv2.contourArea(c)
        if area < 80:
            continue
        bx, by, bw, bh = cv2.boundingRect(c)
        cx, cy = bx + bw // 2, by + bh // 2
        # ① 纯 X 笔画：小方块，长宽接近
        if 8 <= bw <= 70 and 8 <= bh <= 70 and 0.5 <= bw / float(bh) <= 2.0:
            icons.append((cy, -cx, x1 + cx, y1 + cy))
        # ② 白底圆按钮：整块很大的亮圆
        elif 40 <= bw <= 140 and 40 <= bh <= 140 and 3000 <= area <= 40000:
            discs.append((cy, -cx, x1 + cx, y1 + cy))

    for group in (icons, discs):
        if group:
            group.sort()          # 越靠上、越靠右优先
            return group[0][2], group[0][3]
    return None


def dismiss_empty_video(nodes, source, screen=None):
    """识别「当前无新视频」→ 点广告页右上角的 X 关掉残留广告。
    找不到图标就按实测比例点右上角，再不行按返回键。"""
    if not nodes:
        return False
    sw, sh = screen_size()
    target = None
    for n in nodes:
        label = (n[0] or "").replace(" ", "").replace("\u3000", "")
        if any(kw in label for kw in EMPTY_VIDEO_KEYWORDS):
            target = n
            break
    if target is None:
        return False

    now = time.time()
    if now - _empty_video_state["ts"] < 2.5:
        return False                      # 刚点过，先让画面反应一下
    _empty_video_state["ts"] = now
    _empty_video_state["n"] += 1

    if _empty_video_state["n"] > 6:
        print("  >>> 「当前无新视频」反复出现，改用返回键")
        back_device()
        _empty_video_state["n"] = 0
        return True

    # 用户在校准面板里指定过坐标，就完全按用户的点走，不再猜
    custom = CLICK_POINTS.get("empty_video_close")
    if custom:
        print("  >>> 按校准坐标点关闭叉 @(%d,%d)" % (int(sw * custom[0]), int(sh * custom[1])))
        do_click(int(sw * custom[0]), int(sh * custom[1]),
                 "当前无新视频×", target[0], source, screen)
        return True

    # ① 先用 OCR 报的坐标：右上角那个独立叉号节点（本机实测 1107,99）
    pt = find_ocr_cross_point(nodes, sw, sh)
    if pt:
        print("  >>> OCR 认出的关闭叉 @(%d,%d)" % (pt[0], pt[1]))
        do_click(pt[0], pt[1], "当前无新视频×", target[0], source, screen)
        return True

    # ② OCR 没认出（图标太小/低分辨率截图）就用亮度连通域找
    pt = find_close_icon(screen)
    if pt:
        do_click(pt[0], pt[1], "当前无新视频×", target[0], source, screen)
        return True

    # ③ OCR 能在提示文字附近认出叉（少数机型提示自带叉）
    pt = _nearby_cross_point(nodes, target, sw, sh, vpad=1.2, hwin=0.20)
    if pt:
        do_click(pt[0], pt[1], "当前无新视频×", target[0], source, screen)
        return True

    # ④ 兜底：按比例点右上角（默认 0.920 / 0.037，可在控制台改成自己的坐标）
    px, py = point_of("empty_video_close", EMPTY_VIDEO_CLOSE_FALLBACK)
    do_click(int(sw * px), int(sh * py),
             "当前无新视频×", target[0], source, screen)
    return True


def _reward_capsule_close_point(nodes, node, sw, sh):
    """「领取成功 ×」胶囊的落点：优先点右边的叉，绝不点文字中心。"""
    custom = CLICK_POINTS.get("reward_capsule_close")
    if custom:
        return (int(sw * custom[0]), int(sh * custom[1]))
    label = node[0] or ""
    if len(node) >= 7:
        x1, y1, x2, y2 = node[3], node[4], node[5], node[6]
    else:
        x1 = x2 = node[1]
        y1 = y2 = node[2]
    w = max(1, x2 - x1)
    h = max(1, y2 - y1)

    # ① OCR 把「领取成功 ×」识别成一整段：叉在这一段的右端
    if any(c in label for c in _CROSS_CHARS) or label.strip().lower().endswith("x"):
        return (int(x2 - w * 0.12), int((y1 + y2) / 2))

    # ② 叉是独立节点：同一行里离文字最近的叉（右边优先，左边也兜着）
    cands = []
    for n in nodes:
        if not _is_cross_label(n[0]):
            continue
        cx, cy = n[1], n[2]
        if not (y1 - h * 0.8 <= cy <= y2 + h * 0.8):
            continue
        if not (x1 - max(sw * 0.15, w * 1.8) <= cx <= x2 + max(sw * 0.15, w * 1.8)):
            continue
        right_side = cx > node[1]
        cands.append(((0 if right_side else 1), abs(cx - x2), cx, cy))
    if cands:
        cands.sort()
        return (cands[0][2], cands[0][3])

    # ③ 兜底：点文字框右侧外扩一点（胶囊内叉的常规位置）
    return (int(min(sw - 8, x2 + max(8, h * 0.45))), int((y1 + y2) / 2))


def match_and_click(nodes, source, screen=None, targets=None):
    """在节点里找目标并点击。命中返回目标字符串，否则 None"""
    if not nodes:
        return None
    # 「xx秒后进入直播间 [取消]」优先拦下，别被带进直播间
    if try_cancel_live_enter(nodes, source):
        return "取消"
    sw, sh = screen_size()
    # 领奖优先，其次“领取成功 / 退出不看了”（关广告），最后才跳过
    if targets is None:
        targets = REWARD_TARGETS + CLOSE_TARGETS + (SKIP_TARGETS if ENABLE_SKIP else [])

    for target in targets:
        cands = []
        for node in nodes:
            label, cx, cy = node[0], node[1], node[2]
            if not text_match(label, target):
                continue
            if not in_roi(cx, cy, sw, sh, target):
                continue
            cands.append(node)
        if not cands:
            continue

        if target in CENTER_TARGETS:
            midx, midy = sw * 0.5, sh * 0.5
            cands.sort(key=lambda c: (c[1] - midx) ** 2 + (c[2] - midy) ** 2)
        else:
            cands.sort(key=lambda c: (-c[1], c[2]))  # 偏右上

        label, cx, cy = cands[0][0], cands[0][1], cands[0][2]
        if target == "领取成功":
            # 不要点「领取成功」文字，要点它右边的叉（×），否则胶囊只亮不关
            px, py = _reward_capsule_close_point(nodes, cands[0], sw, sh)
            do_click(px, py, "领取成功×", label, source, screen)
            return target
        do_click(cx, cy, target, label, source, screen)
        return target

    return None


def _merge_ocr_nodes(*groups):
    merged = []
    seen = set()
    for group in groups:
        for node in group or []:
            label, cx, cy = node[0], int(node[1]), int(node[2])
            key = (label, round(cx / 24), round(cy / 24))
            if key in seen:
                continue
            seen.add(key)
            merged.append(node)
    return merged


# ---- 奖励弹窗「再看N个提前享第M天畅听」----
# 标题里也带「再看」，旧逻辑命中标题就点，等于什么都没点，
# 脚本于是空转到被判「App 假死」。真正可点的是按钮/卡片，标题必须排除。
MODAL_TITLE_MARKS = ("提前享", "恭喜获得")
MODAL_ACTION_RULES = [
    ("立即解锁", 100), ("提前领", 90), ("免费听", 80),
    ("看2个视频", 70), ("看3个视频", 70), ("领取", 60), ("再看", 40),
]
MODAL_SKIP_MARKS = ("恭喜获得", "已领取", "已获得", "提前享")
_modal_state = {"n": 0}


def reward_modal_visible(nodes):
    """页面上是否挂着第N天畅听类奖励弹窗（靠标题判定）。"""
    for n in nodes or []:
        compact = (n[0] or "").replace(" ", "").replace("\u3000", "")
        if any(m in compact for m in MODAL_TITLE_MARKS):
            return True
    return False


def modal_action_nodes(nodes):
    """按优先级挑弹窗上真正能点的节点；标题、已领取、恭喜获得一律排除。"""
    best = []
    for n in nodes or []:
        compact = (n[0] or "").replace(" ", "").replace("\u3000", "")
        if not compact:
            continue
        if "提前领" not in compact and any(m in compact for m in MODAL_SKIP_MARKS):
            continue
        for kw, score in MODAL_ACTION_RULES:
            if kw in compact:
                best.append((score, n))
                break
    best.sort(key=lambda t: -t[0])
    return [n for _, n in best]


def click_reward_modal(nodes, source, screen, attempt=0):
    """点奖励弹窗上可用的按钮；OCR 全认不出时按「立即解锁/关闭」坐标兜底。"""
    picks = modal_action_nodes(nodes)
    if picks:
        n = picks[0]
        do_click(n[1], n[2], "弹窗按钮", n[0], source, screen)
        return n[0]
    sw, sh = screen_size()
    key, fb = ("modal_close", (0.872, 0.552)) if attempt >= 2 else ("modal_unlock", (0.500, 0.813))
    px, py = point_of(key, fb)
    do_click(px * sw, py * sh, "奖励弹窗", "坐标兜底:" + key, "point", screen)
    return "坐标兜底"


def fast_scan_and_click(screen, source="ocr", idle=0):
    """只扫描按钮附近区域并尝试点击，返回 (命中目标, 本轮OCR节点)。"""
    global LAST_FREE_DAYS
    if screen is None:
        return None, []

    # 极速模式：先取得顶部与中央两块结果，再按“领奖 > 关闭 > 跳过”决策。
    # 广告播放期间不扫描免费听/底部区域，每轮 OCR 从 5 次降到 2 次。
    top_nodes = _ocr_region(screen, FAST_TOP_ROI)
    reward_nodes = _ocr_region(screen, FAST_REWARD_ROI)
    combined = _merge_ocr_nodes(top_nodes, reward_nodes)

    # 「当前无新视频」必须最先判：这时页面上还有一条「领取成功 ×」胶囊，
    # 先点它就会一直空转点胶囊，永远轮不到右上角那颗真正的 X。
    if dismiss_empty_video(combined, source, screen):
        return "当前无新视频×", combined

    # 第N天畅听奖励弹窗：标题含「再看」，先按可点元素处理，避免点子标题空转
    if reward_modal_visible(combined):
        modal_nodes = _ocr_region(screen, MODAL_ROI)
        label = click_reward_modal(modal_nodes or combined, source, screen, _modal_state["n"])
        _modal_state["n"] += 1
        return "弹窗:" + label, _merge_ocr_nodes(combined, modal_nodes or [])
    _modal_state["n"] = 0

    # 奖励弹窗的「领取奖励」优先级高于广告结束页右上角的「领取成功 ×」。
    # 后者只是一条关闭胶囊，先点它会反复关掉顶部提示，中央弹窗永远不动。
    hit = match_and_click(reward_nodes, source, screen, targets=REWARD_TARGETS)
    if hit:
        return hit, combined

    hit = match_and_click(top_nodes, source, screen, targets=CLOSE_TARGETS)
    if hit:
        return hit, combined

    if ENABLE_SKIP:
        hit = match_and_click(top_nodes, source, screen, targets=SKIP_TARGETS)
        if hit:
            return hit, combined

    # 极速模式下按间隔补扫边缘按钮；非极速模式保持原来的完整扫描。
    scan_edges = (not AD_FAST_MODE) or (
        idle >= AD_FAST_FALLBACK_EVERY
        and idle % AD_FAST_FALLBACK_EVERY == 0
    )
    if not scan_edges:
        return None, _merge_ocr_nodes(top_nodes, reward_nodes)

    free_nodes = _ocr_region(screen, FREE_LISTEN_ROI)
    days = _parse_free_days_nodes(free_nodes)
    if days is not None:
        LAST_FREE_DAYS = days
    for node in free_nodes:
        if "免费听" in node[0]:
            do_click(node[1], node[2], "免费听", node[0], source, screen)
            return "免费听", _merge_ocr_nodes(top_nodes, free_nodes)

    combined = _merge_ocr_nodes(top_nodes, reward_nodes)
    hit = match_and_click(combined, source, screen)
    if hit:
        return hit, _merge_ocr_nodes(combined, free_nodes)

    bottom_nodes = _ocr_region(screen, FAST_BOTTOM_ROI)
    combined = _merge_ocr_nodes(combined, free_nodes, bottom_nodes)
    hit = match_and_click(combined, source, screen)
    if hit:
        return hit, combined
    if dismiss_empty_video(combined, source, screen):
        return "当前无新视频×", combined
    return hit, combined


# ------------------------- 静音 -------------------------
def get_music_volume():
    """返回媒体音量索引；失败 None"""
    if PLATFORM == "ios":
        return None
    out = adb(["shell", "cmd", "media_session", "volume", "--stream", "3", "--get"]) or ""
    m = re.search(r"volume is (\d+)", out)
    return int(m.group(1)) if m else None


AUDIO_STATE = os.path.join(SCRIPT_DIR, "audio_state.json")
last_nonzero_volume = 8


def _load_audio_state():
    global last_nonzero_volume
    try:
        import json
        with open(AUDIO_STATE, encoding="utf-8") as f:
            v = int(json.load(f).get("last_nonzero", 8))
        if 0 < v <= 15:
            last_nonzero_volume = v
    except Exception:
        pass


def _save_audio_state():
    try:
        import json
        with open(AUDIO_STATE, "w", encoding="utf-8") as f:
            json.dump({"last_nonzero": last_nonzero_volume}, f)
    except Exception:
        pass


_load_audio_state()


def toggle_mute():
    # KEYCODE_VOLUME_MUTE：切换系统的静音开关（不是把索引设成 0）
    if PLATFORM == "ios":
        return False
    adb(["shell", "input", "keyevent", "164"])
    return True


def set_music_volume(idx):
    """直接把媒体音量索引设成 idx，并回读确认。成功返回 True。"""
    if PLATFORM == "ios":
        return False
    try:
        adb(["shell", "cmd", "media_session", "volume", "--stream", "3", "--set", str(int(idx))])
    except Exception:
        return False
    time.sleep(0.15)
    return get_music_volume() == int(idx)


# ------------------------- 运行期间防休眠（手机 + 电脑） -------------------------
# 落盘保存「开启前的原始设置」，控制台异常退出后下次启动也能还原
AWAKE_STATE_PATH = os.path.join(SCRIPT_DIR, ".awake_state.json")
_awake_state = {"stay_on_prev": None, "timeout_prev": None, "pc": False, "phone": False}

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def _awake_state_load():
    try:
        with open(AWAKE_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if _awake_state["stay_on_prev"] is None:
                _awake_state["stay_on_prev"] = data.get("stay_on_prev")
            if _awake_state["timeout_prev"] is None:
                _awake_state["timeout_prev"] = data.get("timeout_prev")
    except Exception:
        pass


def _awake_state_save():
    try:
        with open(AWAKE_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"stay_on_prev": _awake_state["stay_on_prev"],
                       "timeout_prev": _awake_state["timeout_prev"]}, f)
    except Exception:
        pass


def _awake_state_clear():
    try:
        os.remove(AWAKE_STATE_PATH)
    except Exception:
        pass


def _pc_keep_awake(on):
    """Windows：ES_DISPLAY_REQUIRED 保证屏幕不休眠，ES_SYSTEM_REQUIRED 保证系统不睡眠。
    注意该状态是「按线程」生效的，必须和跑任务的线程在同一个线程里调用。"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        flag = (ES_CONTINUOUS
                | ((ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED) if on else 0))
        if ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flag)) == 0:
            return False
        _awake_state["pc"] = bool(on)
        return True
    except Exception:
        return False


_unlock_fail_ts = 0.0


def _keyguard_showing():
    try:
        out = adb(["shell", "dumpsys", "window"], timeout=10) or ""
    except Exception:
        return False
    return "isKeyguardShowing=true" in out


def _unlock_keyguard():
    """锁屏页是静止画面，OCR 只能认到「上滑解锁」，广告页永远不会自己出来。
    设了密码的设备脚本解不开，60 秒内只提示一次，别刷日志。"""
    global _unlock_fail_ts
    if PLATFORM != "android" or not _keyguard_showing():
        return True
    if time.time() - _unlock_fail_ts < 60.0:
        return False
    adb(["shell", "wm", "dismiss-keyguard"], timeout=8)
    time.sleep(0.5)
    adb(["shell", "input", "swipe", "600", "2600", "600", "700", "400"], timeout=8)
    time.sleep(0.8)
    if _keyguard_showing():
        _unlock_fail_ts = time.time()
        print("⚠️ 手机锁屏中（设了密码脚本解不开），请手动解锁并保持亮屏")
        return False
    print("🔓 已解开锁屏")
    return True


def _android_keep_awake(on):
    """Android：svc power stayon + stay_on_while_plugged_in，插着 USB 就不会息屏；
    顺手补一次 WAKEUP，保证一开始就是亮屏状态。停止时把原设置还原。"""
    if PLATFORM != "android":
        return False
    if on:
        _awake_state_load()
        if _awake_state["stay_on_prev"] is None:
            out = (adb(["shell", "settings", "get", "global",
                        "stay_on_while_plugged_in"], timeout=8) or "").strip()
            _awake_state["stay_on_prev"] = out if out.isdigit() else "0"
        if _awake_state["timeout_prev"] is None:
            out = (adb(["shell", "settings", "get", "system",
                        "screen_off_timeout"], timeout=8) or "").strip()
            _awake_state["timeout_prev"] = out if out.lstrip("-").isdigit() else "60000"
            _awake_state_save()
        adb(["shell", "svc", "power", "stayon", "true"], timeout=8)
        adb(["shell", "settings", "put", "global", "stay_on_while_plugged_in", "7"], timeout=8)
        # 无线调试时手机不插电，上面的 stayon 不生效，必须把息屏超时也调掉，
        # 否则息屏 → WiFi 休眠 → adb forward 失效 → 「无法连接视频端口 27183」
        adb(["shell", "settings", "put", "system", "screen_off_timeout",
             "2147483647"], timeout=8)
        adb(["shell", "input", "keyevent", "224"], timeout=8)  # KEYCODE_WAKEUP
        # 这台折叠屏不认 WAKEUP，熄屏时截图全黑，需要按电源键才亮
        scr = screenshot()
        if scr is not None and float(scr.mean()) < 6.0:
            adb(["shell", "input", "keyevent", "26"], timeout=8)
            time.sleep(0.9)
            if float((screenshot() or scr).mean()) < 6.0:
                print("⚠️ 屏幕仍是黑的，请手动点亮手机")
        # 锁屏页是静止画面，OCR 只会认到「上滑解锁」，必须解开再跑
        _unlock_keyguard()
        _awake_state["phone"] = True
        return True

    _awake_state_load()
    adb(["shell", "svc", "power", "stayon", "false"], timeout=8)
    prev = _awake_state["stay_on_prev"]
    if prev is None or not str(prev).isdigit():
        prev = "0"
    adb(["shell", "settings", "put", "global", "stay_on_while_plugged_in", str(prev)], timeout=8)
    tprev = _awake_state["timeout_prev"]
    if tprev is None or not str(tprev).lstrip("-").isdigit():
        tprev = "60000"
    adb(["shell", "settings", "put", "system", "screen_off_timeout", str(tprev)], timeout=8)
    _awake_state["phone"] = False
    _awake_state["stay_on_prev"] = None
    _awake_state["timeout_prev"] = None
    _awake_state_clear()
    return True


def keep_awake(on=True):
    """运行前调用一次；停止时传 False 还原。"""
    if not KEEP_AWAKE:
        return
    if not on:
        if PLATFORM == "android":
            _android_keep_awake(False)
            print("💤 已还原手机息屏策略")
        if _awake_state["pc"] or on is False:
            if _pc_keep_awake(False):
                print("💤 已解除电脑防休眠")
        return

    if _pc_keep_awake(True):
        print("💻 已阻止电脑休眠（屏幕保持点亮）")
    if PLATFORM == "android":
        if _android_keep_awake(True):
            print("📱 已阻止手机息屏（插电常亮 + 已补一次唤醒）")
    elif PLATFORM == "ios":
        print("ℹ️  iPhone 无法用 adb 改息屏策略，请把「自动锁定」设为永不，电脑侧已挡住")


_awake_check = {"ts": 0.0, "asleep": 0}


def ensure_awake(every_rounds=12):
    """长时间挂机时的兜底：隔一会儿看一眼手机是不是被系统息屏了，是就唤醒。"""
    if not KEEP_AWAKE or PLATFORM != "android":
        return
    now = time.time()
    if now - _awake_check["ts"] < 3.0:
        return
    _awake_check["ts"] = now
    out = adb(["shell", "dumpsys", "power"], timeout=8) or ""
    m = re.search(r"mWakefulness=(\w+)", out)
    if m and m.group(1).lower() not in ("awake", "dreaming"):
        adb(["shell", "input", "keyevent", "224"], timeout=8)
        _awake_check["asleep"] += 1
        print(f"💡 检测到手机息屏，已唤醒（{_awake_check['asleep']} 次）")


def mute_on_start():
    global muted, saved_volume, last_nonzero_volume
    if not MUTE_ON_START:
        return
    if PLATFORM == "ios":
        print("ℹ️  iOS 暂不支持自动静音，请手动把手机音量调低")
        return
    v = get_music_volume()
    if v is None:
        print("⚠️  读不到媒体音量，仍强制设为 0")
        set_music_volume(0)
        muted = True
        return
    if v > 0:
        last_nonzero_volume = v
        _save_audio_state()
        saved_volume = v
    else:
        saved_volume = 0            # 启动时本来就静音：停止后恢复到上次非零音量
    if set_music_volume(0):
        muted = True
        print(f"🔇 已静音（原音量 {saved_volume or last_nonzero_volume}，停止后恢复）")
        return
    toggle_mute()
    time.sleep(0.3)
    muted = get_music_volume() == 0
    print("🔇 已静音（keyevent 164）" if muted else "⚠️  静音未生效，继续运行")


def unmute():
    global muted, saved_volume
    if PLATFORM == "ios":
        return
    cur = get_music_volume()
    target = saved_volume if (saved_volume or 0) > 0 else last_nonzero_volume
    if cur is None:
        pass
    elif cur == target:
        print(f"🔊 音量无需调整（{cur}）")
    elif set_music_volume(target):
        print(f"🔊 已恢复音量 {target}（原 {cur}）")
    else:
        toggle_mute()
        print("🔊 已恢复音量（keyevent 164）")
    muted = False
    saved_volume = None


# ------------------------- 直播间自救 -------------------------
# 被带进直播间后，直播间里没有任何可领奖按钮，脚本会一直空转（实测挂了 23 分钟）。
FOCUS_CACHE = {"ts": 0.0, "v": ""}
IOS_LIVE_CACHE = {"ts": 0.0, "v": False}
last_back_ts = 0.0


def current_focus():
    """当前前台 Window/Activity，缓存 1.5s"""
    now = time.time()
    if now - FOCUS_CACHE["ts"] < 1.5:
        return FOCUS_CACHE["v"]
    if PLATFORM == "ios":
        v = ios_current_app()
    else:
        out = adb(["shell", "dumpsys", "window"], timeout=10) or ""
        m = re.search(r"mCurrentFocus=Window\{[^}]*?([\w.]+/[\w.$]+)", out)
        v = m.group(1) if m else ""
    FOCUS_CACHE.update(ts=now, v=v)
    return v


LIVE_HINTS = ("更多直播", "说点什么", "在线观众", "直播间人数", "点亮", "送礼物", "直播中")


def in_live_room():
    """前台 Activity 判断直播间。Honor 上是 LunaDefaultLivePlayerActivity，
    其它机型可能是 LiveRoomActivity / 插件里的 live 页面，统一按关键字匹配。"""
    if PLATFORM == "ios":
        now = time.time()
        if now - IOS_LIVE_CACHE["ts"] < 3.0:
            return IOS_LIVE_CACHE["v"]
        hit = _live_text_visible()
        IOS_LIVE_CACHE.update(ts=now, v=hit)
        return hit
    f = (current_focus() or "").lower()
    if not f:
        return False
    if "liveplayer" in f or "liveroom" in f or "livelist" in f:
        return True
    if ".live." in f and "activity" in f:
        return True
    return False


def _live_text_visible():
    """焦点读不到时用画面文字兜底：同时出现两个直播间专属文案就算在直播间"""
    scr = screenshot()
    if scr is None:
        return False
    hit = 0
    for n in ocr_nodes(scr):
        t = n[0]
        if any(h in t for h in LIVE_HINTS):
            hit += 1
            if hit >= 2:
                return True
    return False


def _back():
    back_device()
    FOCUS_CACHE["ts"] = 0.0
    time.sleep(0.8)


def _tap_live_close():
    """直播间右上角一般有 × / 关闭，先点它"""
    scr = screenshot()
    if scr is None:
        return False
    _w, h = screen_size()
    for n in ocr_nodes(scr):
        t = n[0].replace(" ", "")
        if t in ("关闭", "×", "✕", "退出", "退出直播间") and n[2] < h * 0.22:
            do_click(n[1], n[2], "直播间关闭", n[0], "ocr", scr)
            time.sleep(1.0)
            return True
    return False


def _wait_ad_transition(timeout=3.5):
    """点完入口后轮询 Activity，离开首页就提前返回，省掉固定等待。"""
    end = time.time() + max(0.4, timeout)
    while time.time() < end:
        FOCUS_CACHE["ts"] = 0.0
        focus = current_focus()
        if focus and "MainActivity" not in focus:
            time.sleep(0.35)
            return True
        time.sleep(0.18)
    return False


def _try_free_listen(screen):
    """优先只识别右下角「免费听」，命中就点进去并记录真实天数。"""
    global LAST_FREE_DAYS
    if screen is None:
        return False
    nodes = _ocr_region(screen, FREE_LISTEN_ROI)
    days = _parse_free_days_nodes(nodes)
    if days is not None:
        LAST_FREE_DAYS = days
    for n in nodes:
        if "免费听" in n[0]:
            do_click(n[1], n[2], "免费听", n[0], "ocr", screen)
            _wait_ad_transition()
            return True
    return False


def _tap_free_listen():
    """在首页找「免费听N天」按钮点进去，重新进入广告流程；
    有「再看1个」奖励弹窗时优先点它（模态弹窗会挡住底下的按钮）。"""
    global LAST_FREE_DAYS
    LAST_FREE_DAYS = None
    for _ in range(6):
        scr = screenshot()
        if scr is None:
            time.sleep(0.8)
            continue
        if _try_free_listen(scr):
            return True
        nodes = ocr_nodes(scr)
        days = _parse_free_days_nodes(nodes)
        if days is not None:
            LAST_FREE_DAYS = days
        if reward_modal_visible(nodes):
            click_reward_modal(nodes, "ocr", scr, _modal_state["n"])
            _modal_state["n"] += 1
            _wait_ad_transition(timeout=3.0)
            return True
        picks = modal_action_nodes(nodes)
        if picks:
            n = picks[0]
            do_click(n[1], n[2], "弹窗按钮", n[0], "ocr", scr)
            _wait_ad_transition(timeout=3.0)
            return True
        for n in nodes:
            if "免费听" in n[0]:
                do_click(n[1], n[2], "免费听", n[0], "ocr", scr)
                _wait_ad_transition()
                return True
        time.sleep(1.2)
    # OCR 彻底认不出：按「免费听」坐标兜底试一次
    sw, sh = screen_size()
    px, py = point_of("free_listen", (0.860, 0.880))
    do_click(px * sw, py * sh, "免费听", "坐标兜底", "point", None)
    _wait_ad_transition()
    return False


def enter_next_ad():
    """回到首页时接上下一条广告。
    首页常挂着奖励弹窗（「恭喜获得第N天免费时长畅听」），弹窗是模态的，
    直接点底下的「免费听」没用（实测会一直空转），必须按优先级：
      1) 弹窗上的「再看1个」= 继续看下一条广告（不花钱，最安全）
      2) 「免费听N天」= 从推荐页入口进
      3) 都没有就按返回键把弹窗关掉再试
    """
    global LAST_FREE_DAYS
    LAST_FREE_DAYS = None
    for attempt in range(4):
        scr = screenshot()
        if scr is None:
            time.sleep(0.8)
            continue
        if _try_free_listen(scr):
            return True
        nodes = ocr_nodes(scr)
        days = _parse_free_days_nodes(nodes)
        if days is not None:
            LAST_FREE_DAYS = days
        if reward_modal_visible(nodes):
            click_reward_modal(nodes, "ocr", scr, _modal_state["n"])
            _modal_state["n"] += 1
            _wait_ad_transition(timeout=3.0)
            return True
        picks = modal_action_nodes(nodes)
        if picks:
            n = picks[0]
            do_click(n[1], n[2], "弹窗按钮", n[0], "ocr", scr)
            _wait_ad_transition(timeout=3.0)
            return True
        for n in nodes:
            if "免费听" in n[0]:
                do_click(n[1], n[2], "免费听", n[0], "ocr", scr)
                _wait_ad_transition()
                return True
        back_device()
        time.sleep(0.9)
    return False


def restart_app():
    """强制重启 App 并回到广告流程。
    关键：force-stop 后要确认进程真的没了，否则 monkey 只是把原来的
    直播间任务重新拉到前台，看起来就像「重启了还在直播间」。"""
    if PLATFORM == "ios":
        ios_terminate_app()
        time.sleep(1.6)
        ios_launch_app()
        FOCUS_CACHE["ts"] = 0.0
        IOS_LIVE_CACHE["ts"] = 0.0
        time.sleep(7.0)
        if in_live_room():
            ios_terminate_app()
            time.sleep(1.6)
            ios_launch_app()
            FOCUS_CACHE["ts"] = 0.0
            IOS_LIVE_CACHE["ts"] = 0.0
            time.sleep(7.0)
        return _tap_free_listen()
    for _ in range(2):
        adb(["shell", "am", "force-stop", "com.luna.music"])
        time.sleep(1.6)
        pid = (adb(["shell", "pidof", "com.luna.music"]) or "").strip()
        if not pid:
            break
        adb(["shell", "am", "force-stop", "--user", "0", "com.luna.music"])
        time.sleep(1.6)

    adb(["shell", "monkey", "-p", "com.luna.music", "-c",
         "android.intent.category.LAUNCHER", "1"])
    FOCUS_CACHE["ts"] = 0.0
    time.sleep(7.0)

    # 有些广告会在启动后 4 秒自动跳直播间，再杀一次
    if in_live_room():
        adb(["shell", "am", "force-stop", "com.luna.music"])
        time.sleep(1.6)
        adb(["shell", "monkey", "-p", "com.luna.music", "-c",
             "android.intent.category.LAUNCHER", "1"])
        FOCUS_CACHE["ts"] = 0.0
        time.sleep(7.0)

    return _tap_free_listen()


def escape_live_room():
    """退出直播间，四层兜底：
    ① 返回键 ×3 ② 右上角「关闭 / ×」 ③ 左边缘侧滑 ④ 强杀重启 App。
    实测这个 App 的直播间经常把返回键吞掉，所以不能只按两次就放弃。"""
    for _ in range(3):
        _back()
        if not in_live_room():
            print("  ↩️  已退出直播间，继续监控")
            return True

    if _tap_live_close():
        FOCUS_CACHE["ts"] = 0.0
        time.sleep(1.0)
        if not in_live_room():
            print("  ↩️  点关闭按钮退出直播间")
            return True

    try:
        w, h = screen_size()
        swipe_device(2, h // 2, int(w * 0.6), h // 2, 220)
        FOCUS_CACHE["ts"] = 0.0
        time.sleep(1.0)
        if not in_live_room():
            print("  ↩️  侧滑退出直播间")
            return True
    except Exception:
        pass

    if _live_text_visible():
        print("  ⚠️  画面仍是直播间，直接强杀 App")

    print("  ⚠️  退不出直播间，强制重启 App")
    ok = restart_app()
    print("  ✅ 已重启并重新进入广告流程" if ok else "  ⚠️  重新进入广告失败，下一轮继续重试")
    return ok


# ------------------------- 主循环 -------------------------
def main():
    global last_ocr_ts, uia_fails

    load_profile()
    if PLATFORM == "ios":
        if not ios_core_ready() and not _ios_wda_available():
            ok, err, _code = ios_prepare()
            if not ok and not _ios_wda_available():
                print("❌ " + (err or "iPhone 未连接"))
                return
    use_ocr = ocr_available()
    use_uia = uia_available()
    sw, sh = screen_size()

    print("🚀 汽水音乐自动看广告脚本启动")
    if PLATFORM == "ios":
        driver = "CoreDevice USB" if ios_core_ready() else "WebDriverAgent"
        print(f"   平台: iOS / {driver}")
    else:
        print("   平台: Android / ADB")
    print(f"   逻辑分辨率: {sw}x{sh}")
    print(f"   主通道: {'OCR' if use_ocr else '（OCR 不可用）'}   "
          f"uiautomator: {'开' if use_uia else '关'}")
    print(f"   领奖目标: {REWARD_TARGETS}")
    print(f"   跳过目标: {SKIP_TARGETS if ENABLE_SKIP else '已禁用'}")
    print(f"   广告极速: {'开' if AD_FAST_MODE else '关'}")
    print("   停止请按 Ctrl + C")
    print("-" * 50)

    if not use_ocr and not use_uia:
        print("❌ 没有可用通道：请 pip install -r requirements.txt")
        return

    mute_on_start()
    keep_awake()
    idle = 0
    feeder_idle = 0
    try:
        while True:
            if idle % 12 == 0:
                ensure_awake()
            # 直播间检测放最前面：被拖进直播间后这里永远等不到目标按钮
            if in_live_room():
                escape_live_room()
                continue

            # 停在首页（不在广告里）说明流程断了，重新点「免费听」进去
            if "MainActivity" in current_focus():
                feeder_idle += 1
                if feeder_idle >= 3:
                    print("· 检测到停在首页，重新点「免费听」进入广告")
                    _tap_free_listen()
                    feeder_idle = 0
                continue
            feeder_idle = 0

            clicked = False

            # 主通道：OCR。奖励弹窗等覆盖层 uiautomator 抓不到，必须靠 OCR
            if use_ocr:
                screen = screenshot()
                if screen is not None:
                    target, _nodes = fast_scan_and_click(screen, "ocr", idle=idle)
                    if target:
                        clicked = True

            # 兜底：OCR 没找到时才用 uiautomator
            if not clicked and use_uia:
                nodes = dump_nodes(timeout=UIA_TIMEOUT)
                if nodes is None:
                    uia_fails += 1
                    if uia_fails >= UIA_MAX_FAIL:
                        print(f"⚠️  uiautomator 连续失败 {uia_fails} 次，本次会话关闭")
                        use_uia = False
                else:
                    uia_fails = 0
                    if match_and_click(nodes, "uia"):
                        clicked = True

            if clicked:
                idle = 0
                time.sleep(CLICK_COOLDOWN)
                continue

            idle += 1
            if idle % 10 == 0:
                print(f"· 等待中…（{idle} 轮，未发现可点按钮）")
            time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        unmute()
        keep_awake(False)


if __name__ == "__main__":
    main()
