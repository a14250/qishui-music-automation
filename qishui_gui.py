# -*- coding: utf-8 -*-
"""
汽水音乐自动化本地部署 — 可视化控制台
======================================
复用 qishui_auto.py 的全部逻辑（截图 / OCR / 点击优先级 / ROI 防误点），
外面套一层本地网页界面：浏览器打开就能开始、停止、看实时画面、看日志、记免费听天数。

启动：双击 控制台.bat，或 python qishui_gui.py
只用标准库 + 已装好的 cv2/numpy，不引入任何新依赖。
"""
import base64
import atexit
import hashlib
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np

try:
    from cryptography.fernet import Fernet
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except Exception:
    Fernet = None
    InvalidSignature = Exception
    Ed25519PublicKey = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import qishui_auto as q  # noqa: E402
import ios_wda  # noqa: E402

try:                        # 实时视频流（scrcpy + PyAV）；缺依赖时自动退回截图预览
    import qishui_stream
    STREAM_IMPORT_ERROR = ""
except Exception as _stream_exc:      # pragma: no cover
    qishui_stream = None
    STREAM_IMPORT_ERROR = str(_stream_exc)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PORT = int(os.environ.get("QISHUI_PORT") or 8788)
PREVIEW_WIDTH = 720
JPEG_QUALITY = 76
MAX_LOG = 400
# 实时视频流参数：30 fps 是手感分水岭（60 fps 手机端编码扛不住，会反向增延迟）
# 手机端也缩到 720 宽编码：1200×2608 全分辨率手机编码器只跑得动 3~4 fps，
# 缩到 720 后能稳 30 fps，识别坐标再由 qishui_auto 放大回设备分辨率
STREAM_FPS = max(5, min(60, int(os.environ.get("QISHUI_STREAM_FPS") or 30)))
STREAM_BITRATE = max(2000000, int(os.environ.get("QISHUI_STREAM_BR") or 8000000))
STREAM_DEV_SIZE = max(0, int(os.environ.get("QISHUI_STREAM_DEV_SIZE") or 1560))
STREAM_ENC_WIDTH = max(240, int(os.environ.get("QISHUI_STREAM_W") or 720))
STREAM_ENC_KBPS = max(500, int(os.environ.get("QISHUI_STREAM_KBPS") or 3000))
STREAM_JAR = os.path.join(BASE_DIR, "tools", "scrcpy-server-v4.0.jar")
# 无线调试的 adb 隧道吞吐远低于 USB（实测 USB 30fps 时无线只有几 KB/s 的量级），
# 所以 WiFi 下自动降一档：长边 1080、4 Mbps，避免一上来就把隧道塞满
STREAM_WIFI_DEV_SIZE = max(0, int(os.environ.get("QISHUI_WIFI_DEV_SIZE") or 1080))
STREAM_WIFI_BITRATE = max(1500000, int(os.environ.get("QISHUI_WIFI_BR") or 4000000))
VIP_FILE = os.path.join(BASE_DIR, "vip_state.json")
SUPPORT_DIR = os.path.join(BASE_DIR, "support")
SUPPORT_MANIFEST = os.path.join(SUPPORT_DIR, "manifest.json")
SUPPORT_KINDS = {"wechat": "微信", "alipay": "支付宝"}
SUPPORT_EXTS = (".png", ".jpg", ".webp")
SUPPORT_MAX_BYTES = 4 * 1024 * 1024
SUPPORT_ENC_EXT = ".enc"
SUPPORT_KEY_NAME = ".key"
SUPPORT_PUBLIC_KEY_B64 = "flBIRAA+UlJLYdPnvHVeVZZ+EKcWVgS8NBrCrL44NVg="
_support_cipher_cache = {"v": None, "mtime": 0.0}


# ============================ 状态 ============================
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.logs = []
        self.running = False
        self.stop_flag = threading.Event()
        self.clicks = 0
        self.rounds = 0
        self.start_ts = None
        self.frame = None
        self.frame_ts = 0.0
        self.stream = None
        self.stream_error = STREAM_IMPORT_ERROR
        self.device = {"connected": False, "model": "", "w": 0, "h": 0, "android": ""}
        self.device_ts = 0.0
        self.vip = {"start_days": 0, "per": 3, "cap": 30, "total": 0, "real_days": -1}
        self.real_ts = 0.0
        self.wda_prompt = False
        # 页面按钮识别：每帧 OCR 一次，把当前页所有能认出来的文字都列出来
        self.page_ocr = {"ts": 0.0, "ms": 0, "w": 0, "h": 0, "items": [], "error": ""}
        self.page_ocr_seq = 0
        # 开关：关掉后不再截图跑 OCR（省 CPU / 不再和点击抢 adb）
        self.page_ocr_on = True

    def log(self, text, level="info"):
        ts = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.logs.append((ts, level, text.rstrip("\n")))
            if len(self.logs) > MAX_LOG:
                del self.logs[: len(self.logs) - MAX_LOG]

    def snapshot_logs(self, since=0):
        with self.lock:
            return len(self.logs), self.logs[since:]


S = State()
WDA = ios_wda.get_manager()
WDA.set_log_sink(lambda text, level="info": S.log(text, level))
atexit.register(WDA.shutdown)


def load_vip():
    try:
        with open(VIP_FILE, encoding="utf-8") as f:
            d = json.load(f)
        for k in ("start_days", "per", "cap", "total", "real_days"):
            if k in d:
                S.vip[k] = int(d[k])
    except Exception:
        pass


def save_vip():
    try:
        with open(VIP_FILE, "w", encoding="utf-8") as f:
            json.dump(S.vip, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def sniff_image(raw):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if len(raw) > 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None, None


def _support_manifest_body(manifest):
    return json.dumps({
        "version": int(manifest.get("version") or 0),
        "files": manifest.get("files") or {},
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _support_manifest():
    """仅在签名和文件摘要全部匹配时返回清单。"""
    if Ed25519PublicKey is None or not os.path.isfile(SUPPORT_MANIFEST):
        return None
    try:
        with open(SUPPORT_MANIFEST, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        signature = base64.b64decode(manifest.get("signature") or "", validate=True)
        public_key = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(SUPPORT_PUBLIC_KEY_B64, validate=True)
        )
        public_key.verify(signature, _support_manifest_body(manifest))
        files = manifest.get("files")
        if not isinstance(files, dict) or not files:
            return None
        for name, digest in files.items():
            if not isinstance(name, str) or os.path.basename(name) != name:
                return None
            if not isinstance(digest, str) or len(digest) != 64:
                return None
            path = os.path.join(SUPPORT_DIR, name)
            with open(path, "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() != digest:
                    return None
        return manifest
    except (OSError, ValueError, TypeError, InvalidSignature):
        return None
    except Exception:
        return None


def _support_cipher(manifest):
    if Fernet is None:
        return None
    key_path = os.path.join(SUPPORT_DIR, SUPPORT_KEY_NAME)
    if SUPPORT_KEY_NAME not in (manifest.get("files") or {}):
        return None
    try:
        mtime = os.path.getmtime(key_path)
        if _support_cipher_cache["v"] is not None and _support_cipher_cache["mtime"] == mtime:
            return _support_cipher_cache["v"]
        with open(key_path, "rb") as f:
            cipher = Fernet(f.read().strip())
        _support_cipher_cache.update(v=cipher, mtime=mtime)
        return cipher
    except Exception:
        return None


def _local_support_cipher():
    if Fernet is None:
        return None
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    key_path = os.path.join(SUPPORT_DIR, SUPPORT_KEY_NAME)
    try:
        if os.path.isfile(key_path):
            with open(key_path, "rb") as f:
                key = f.read().strip()
        else:
            key = Fernet.generate_key()
            with open(key_path, "wb") as f:
                f.write(key)
        return Fernet(key)
    except Exception:
        return None


def support_file(kind, manifest=None):
    manifest = manifest if manifest is not None else _support_manifest()
    if not manifest:
        return None
    name = kind + SUPPORT_ENC_EXT
    if name not in (manifest.get("files") or {}):
        return None
    return os.path.join(SUPPORT_DIR, name)


def support_meta():
    manifest = _support_manifest()
    slots = {}
    for kind in SUPPORT_KINDS:
        path = support_file(kind, manifest)
        slots[kind] = {
            "exists": bool(path),
            "version": int(manifest.get("version") or 0) if manifest else 0,
            "encrypted": bool(path),
        }
    return slots


def read_support_blob(kind):
    manifest = _support_manifest()
    path = support_file(kind, manifest)
    if not path:
        return None, None, "暂未配置支持方式"
    cipher = _support_cipher(manifest)
    if cipher is None:
        return None, None, "支持模块暂时不可用"
    try:
        with open(path, "rb") as f:
            payload = cipher.decrypt(f.read())
        mime, sep, raw = payload.partition(b"\n")
        if not sep:
            return None, None, "支持模块数据不完整"
        ext, sniffed = sniff_image(raw)
        if not ext:
            return None, None, "图片格式无法识别"
        return raw, mime.decode("ascii", "ignore") or sniffed, ""
    except Exception:
        return None, None, "支持模块校验失败"


def save_support_qr(kind, data_url):
    """本地维护工具使用：保存后需要重新签名打包。"""
    if kind not in SUPPORT_KINDS:
        return False, "未知类型", False
    m = re.match(r"^data:image/(?:png|jpe?g|webp);base64,(.+)$", data_url or "", re.S)
    if not m:
        return False, "请粘贴 PNG / JPG / WebP 图片", False
    try:
        raw = base64.b64decode(m.group(1), validate=True)
    except Exception:
        return False, "图片数据损坏，请重新复制", False
    if len(raw) > SUPPORT_MAX_BYTES:
        return False, "图片超过 4 MB，请换一张小一点的", False
    ext, mime = sniff_image(raw)
    if not ext:
        return False, "无法识别图片格式", False
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    encrypted = False
    target = os.path.join(SUPPORT_DIR, kind + "." + ext)
    try:
        cipher = _local_support_cipher()
    except Exception as e:
        return False, "加密组件不可用：%s" % e, False
    if cipher is not None:
        encrypted = True
        target = os.path.join(SUPPORT_DIR, kind + SUPPORT_ENC_EXT)
        payload = mime.encode("ascii") + b"\n" + raw
        try:
            stored = cipher.encrypt(payload)
        except Exception as e:
            return False, "加密失败：%s" % e, False
    else:
        stored = raw
    tmp = target + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(stored)
        os.replace(tmp, target)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, "保存失败：%s" % e, False
    keep = os.path.basename(target)
    for old in SUPPORT_EXTS + (SUPPORT_ENC_EXT,):
        if kind + old == keep:
            continue
        try:
            os.remove(os.path.join(SUPPORT_DIR, kind + old))
        except FileNotFoundError:
            pass
        except OSError:
            pass
    return True, "", encrypted


def clear_support_qr(kind):
    if kind not in SUPPORT_KINDS:
        return False, "未知类型"
    for ext in SUPPORT_EXTS + (SUPPORT_ENC_EXT,):
        try:
            os.remove(os.path.join(SUPPORT_DIR, kind + ext))
        except FileNotFoundError:
            pass
        except OSError as e:
            return False, f"删除失败：{e}"
    return True, ""


def vip_days():
    """优先用手机实测天数，读不到才退回本地估算。"""
    cap = max(1, int(S.vip["cap"]))
    real = int(S.vip.get("real_days", -1))
    if real >= 0:
        return min(cap, real)
    per = max(1, int(S.vip["per"]))
    start = max(0, int(S.vip["start_days"]))
    return min(cap, start + int(S.vip["total"]) // per)


def vip_estimate():
    per = max(1, int(S.vip["per"]))
    cap = max(1, int(S.vip["cap"]))
    start = max(0, int(S.vip["start_days"]))
    return min(cap, start + int(S.vip["total"]) // per)


def cap_reached():
    """手机实测天数已经够上限了就不该再刷（用户设的上限，默认 30 天）"""
    try:
        cap = int(S.vip.get("cap", 30))
        real = int(S.vip.get("real_days", -1))
    except Exception:
        return False
    return cap > 0 and real >= 0 and real >= cap


def refresh_real_days(force=False):
    """OCR 首页「免费听N天」，把真实天数写进状态。"""
    now = time.time()
    if not force and now - S.real_ts < 12.0:
        return
    S.real_ts = now
    try:
        n = q.read_free_days(fast=True)
    except Exception:
        n = None
    apply_real_days(n)


def apply_real_days(n):
    if n is None:
        return
    try:
        n = int(n)
    except Exception:
        return
    if n < 0:
        return
    if n != int(S.vip.get("real_days", -1)):
        S.vip["real_days"] = n
        save_vip()
        S.log("📱 手机实测免费听：%d 天" % n, "ok")


# ============================ stdout 劫持 ============================
class Tee:
    """把 qishui_auto 里直接 print 的文本洗成统一格式再塞进网页日志：
    去掉手写时间戳和「>>>」前缀，坐标统一成 → (x, y)，并按内容分色。"""

    _TS = re.compile(r"[\[（(]\d{1,2}:\d{2}:\d{2}[\]）)]\s*")
    _ARROW = re.compile(r"\s*<-\s*「([^」]*)」")
    _VIA = re.compile(r"\s+via\s+[a-zA-Z_]+\s*")
    _POS = re.compile(r"@\(\s*(\d+)\s*,\s*(\d+)\s*\)")

    def __init__(self, original):
        self.original = original

    @classmethod
    def normalize(cls, raw):
        t = (raw or "").strip()
        t = cls._TS.sub("", t)
        t = re.sub(r"^[>›»\s]+", "", t)
        t = cls._ARROW.sub(lambda m: " · 目标「%s」" % m.group(1), t)
        t = cls._VIA.sub("", t)
        t = cls._POS.sub(lambda m: "→ (%s, %s)" % (m.group(1), m.group(2)), t)
        t = re.sub(r"\s{2,}", " ", t)
        t = t.replace(" ·  · ", " · ").replace(" · ", "  ·  ")
        return t.strip(" ·")

    @staticmethod
    def level_of(t):
        if "点击" in t:
            return "ok"
        if any(k in t for k in ("错误", "失败", "异常", "拦截", "警告", "超时", "未找到", "不可用")):
            return "warn"
        if any(k in t for k in ("等待", "暂停", "跳过本轮")):
            return "dim"
        return "info"

    def write(self, s):
        try:
            self.original.write(s)
        except Exception:
            pass
        for line in (s or "").splitlines():
            t = self.normalize(line)
            if t:
                S.log(t, self.level_of(t))
        return len(s)

    def flush(self):
        try:
            self.original.flush()
        except Exception:
            pass

    def __getattr__(self, item):
        return getattr(self.original, item)


# ============================ 设备 ============================
def apply_device_info(info):
    """把 q.get_device_info() 的结果同步到全局状态，前端轮询直接可见。"""
    info = info or {}
    S.device = {
        "connected": bool(info.get("connected")),
        "ready": bool(info.get("ready", info.get("connected"))),
        "state": info.get("state") or "no_device",
        "platform": info.get("platform") or q.PLATFORM,
        "driver": info.get("driver") or "",
        "model": info.get("model") or "",
        "name": info.get("name") or info.get("model") or "",
        "device_name": info.get("device_name") or "",
        "brand": info.get("brand") or "",
        "serial": info.get("serial") or "",
        "w": int(info.get("width") or 0),
        "h": int(info.get("height") or 0),
        "physical_w": int(info.get("physical_width") or 0),
        "physical_h": int(info.get("physical_height") or 0),
        "points_w": int(info.get("points_width") or 0),
        "points_h": int(info.get("points_height") or 0),
        "density": int(info.get("density") or 0),
        "android": info.get("android") or "",
        "ios": info.get("ios") or "",
        "build": info.get("build") or "",
        "developer_mode": info.get("developer_mode"),
        "hint": info.get("hint") or "",
        "wda": info.get("wda") or q.IOS_WDA_URL,
        "bundle": info.get("bundle") or q.IOS_BUNDLE_ID,
        "needs_wda": bool(info.get("needs_wda")),
        "wda_version": info.get("wda_version") or "",
        "error": info.get("error") or "",
    }
    S.device_ts = time.time()
    if S.device["connected"]:
        q.set_screen_size(S.device["w"], S.device["h"])
    return S.device["connected"]


def detect_device(force=False):
    return apply_device_info(q.get_device_info(force=force))


# ============================ 实时视频流 ============================
WIFI_PORT_DEFAULT = 5555


def _adb_devices():
    """解析 adb devices -l，返回 [(serial, state)]。"""
    out = q.adb(["devices", "-l"]) or ""
    items = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            items.append((parts[0], parts[1]))
    return items


def _is_wifi_serial(serial):
    return bool(re.match(r"^\d{1,3}(\.\d{1,3}){3}:\d+$", serial or ""))


def _device_ip(serial):
    """读手机 wlan0 的 IPv4。"""
    for cmd in (["shell", "ip", "-4", "addr", "show", "wlan0"],
                ["shell", "ifconfig", "wlan0"]):
        out = q.adb(cmd, serial=serial) or ""
        m = re.search(r"inet\s+(?:addr:)?(\d{1,3}(?:\.\d{1,3}){3})", out)
        if m:
            return m.group(1)
    return ""


def wifi_info():
    devices = _adb_devices()
    wifi = [s for s, st in devices if st == "device" and _is_wifi_serial(s)]
    usb = [s for s, st in devices if st == "device" and not _is_wifi_serial(s)]
    target = wifi[0] if wifi else (usb[0] if usb else "")
    ip = _device_ip(target) if target else ""
    return {
        "ok": True,
        "devices": [{"serial": s, "wifi": _is_wifi_serial(s)} for s, st in devices if st == "device"],
        "usb": usb, "wifi": wifi,
        "ip": ip,
        "port": WIFI_PORT_DEFAULT,
        "tcp_port": (q.adb(["shell", "getprop", "service.adb.tcp.port"]) or "").strip(),
        "connected": bool(wifi),
    }


def wifi_action(action, ip="", port=WIFI_PORT_DEFAULT):
    """无线调试：tcpip 需要先用 USB 连一次；之后可以拔线。"""
    port = int(port or WIFI_PORT_DEFAULT)
    if action == "tcpip":
        devices = _adb_devices()
        usb = [s for s, st in devices if st == "device" and not _is_wifi_serial(s)]
        if not usb:
            return {"ok": False, "error": "先用 USB 连上手机再开无线调试"}
        serial = usb[0]
        addr = ip.strip() or _device_ip(serial)
        out = q.adb(["tcpip", str(port)], serial=serial)
        if out is None:
            return {"ok": False, "error": "手机拒绝了 adb tcpip（部分机型需要 root 或开发者选项里的无线调试）"}
        time.sleep(1.5)
        if not addr:
            return {"ok": False, "error": "读不到手机 IP，请确认手机和电脑在同一个 Wi-Fi"}
        res = q.adb(["connect", "%s:%d" % (addr, port)]) or ""
        ok = "connected" in res
        S.log("无线调试：%s:%d %s" % (addr, port, "已连接" if ok else res.strip()[:60]),
              "ok" if ok else "warn")
        return {"ok": ok, "ip": addr, "port": port, "message": res.strip()[:120]}
    if action == "connect":
        addr = (ip or "").strip()
        if not addr:
            return {"ok": False, "error": "先填手机 IP"}
        res = q.adb(["connect", "%s:%d" % (addr, port)]) or ""
        ok = "connected" in res
        S.log("无线调试：连接 %s:%d → %s" % (addr, port, res.strip()[:60]), "ok" if ok else "warn")
        return {"ok": ok, "ip": addr, "port": port, "message": res.strip()[:120]}
    if action == "disconnect":
        addr = (ip or "").strip()
        targets = [addr] if addr else [s for s, st in _adb_devices() if _is_wifi_serial(s)]
        for t in targets:
            q.adb(["disconnect", t])
        S.log("无线调试：已断开 %s" % (", ".join(targets) or "无"), "dim")
        return {"ok": True, "message": "已断开"}
    return {"ok": False, "error": "未知操作"}


def _stream_serial():
    """流要绑定到具体设备：先用手填的序列号，没有再自动挑第一台。"""
    try:
        want = (q.PROFILE or {}).get("serial") or ""
        if want:
            return str(want).strip()
        return q._any_serial() or ""
    except Exception:
        return ""


def start_stream():
    """起一路常驻 H.264：电脑端解码给识别用，浏览器端解码给预览用。"""
    if qishui_stream is None:
        S.stream_error = STREAM_IMPORT_ERROR or "实时流模块不可用"
        return None
    if q.PLATFORM != "android":
        S.stream_error = "实时流仅支持 Android"
        return None
    if S.stream is not None:
        if S.stream.alive():
            return S.stream
        try:
            S.stream.stop()
        except Exception:
            pass
        S.stream = None
        q.set_device_stream(None)
    if not os.path.exists(STREAM_JAR):
        S.stream_error = "缺少 tools/scrcpy-server-v4.0.jar"
        S.log("实时视频不可用：缺少 scrcpy-server，继续用截图预览", "warn")
        return None
    serial = _stream_serial()
    if not serial:
        S.stream_error = "未检测到设备"
        return None
    over_wifi = ":" in serial and "." in serial
    dev_size = STREAM_WIFI_DEV_SIZE if over_wifi else STREAM_DEV_SIZE
    bit_rate = STREAM_WIFI_BITRATE if over_wifi else STREAM_BITRATE
    stream = qishui_stream.DeviceStream(
        q.adb_path(), serial, STREAM_JAR,
        logger=lambda text, level="info": S.log(text, level),
        max_size=dev_size,   # 0 = 原始分辨率；720 才能稳 30fps，坐标另行放大
        max_fps=STREAM_FPS,
        bit_rate=bit_rate,
        encode=True,
        enc_fps=STREAM_FPS,
        enc_bitrate=STREAM_ENC_KBPS * 1000,
        enc_width=STREAM_ENC_WIDTH,
        enc_gop=max(8, STREAM_FPS // 2))
    stream.start()
    S.stream = stream
    S.stream_error = ""
    q.set_device_stream(stream)
    S.log("实时视频已启动：%s · 手机端 %d fps · %.0f Mbps · %d 宽 → 浏览器 %d 宽 %d fps"
          % ("无线" if over_wifi else "USB", STREAM_FPS, bit_rate / 1e6,
             dev_size or 0, STREAM_ENC_WIDTH, STREAM_FPS), "dim")
    if over_wifi:
        S.log("无线调试已自动降档（长边 %d / %.0f Mbps）；如果画面卡或没有画面，"
              "先拔掉 USB 只用无线，或改回 USB" % (dev_size, bit_rate / 1e6), "warn")
    start_page_ocr()
    return stream


def stream_status():
    stream = S.stream
    if stream is None:
        return {"ok": False, "state": "off", "error": S.stream_error or "",
                "fps": 0, "size": [], "bit_rate": 0}
    info = stream.state()
    info["ok"] = info.get("state") == "running"
    return info


# ============================ 页面按钮识别 ============================
# 有浏览器在看画面时，每 0.6 秒对最新帧做一次全屏 OCR，把当前页面所有
# 认出来的文字连同设备像素坐标一起给前端；点列表里的任意一行就能直接点手机。
PAGE_OCR_INTERVAL = 0.3
_page_ocr_thread = None


def page_ocr_loop():
    last_ts = 0.0
    prev_small = None
    last_ok = 0.0
    while True:
        try:
            # 总开关：关掉就完全不截图、不跑 OCR（点击会更跟手，也不再吃 CPU）
            if not S.page_ocr_on:
                time.sleep(0.5)
                continue
            stream = S.stream
            # 跑任务时也照常刷新，只是降频、并且不做「静止画面跳过」，
            # 否则用户一边跑一边看面板，列表会整段冻住（之前就是这么卡的）
            busy = S.running
            if stream is None or not stream.alive() or stream.viewers() == 0:
                time.sleep(0.4)
                continue
            img, ts = stream.frame()
            if img is None or ts == last_ts or time.time() - ts > 1.5:
                time.sleep(0.15)
                continue
            last_ts = ts
            # 画面没动就别反复跑 OCR：整屏缩成 1/8 比一下，静止页 4 秒刷一次就够
            try:
                small = img[::8, ::8]
                if prev_small is not None and prev_small.shape == small.shape:
                    diff = float(np.abs(small.astype("int16")
                                        - prev_small.astype("int16")).mean())
                    if diff < 1.2 and time.time() - last_ok < (1.2 if busy else 4.0):
                        time.sleep(0.2)
                        continue
                prev_small = small
            except Exception:
                pass
            t0 = time.time()
            h, w = img.shape[:2]
            # 流本身缩过（716×1560），直接把坐标换算成手机真实像素，
            # 不放大整图再识别，省一次大图重采样（OCR 本来也就按 720 宽跑）
            try:
                dw, dh = q.screen_size()
            except Exception:
                dw, dh = 0, 0
            if not dw or not dh:
                dw, dh = w, h
            sx, sy = dw / float(w or 1), dh / float(h or 1)
            nodes = q.ocr_nodes(img)
            items = []
            for row in nodes:
                label, cx, cy = row[0], row[1], row[2]
                x1, y1, x2, y2 = row[3], row[4], row[5], row[6]
                items.append({
                    "text": label,
                    "x": int(round(cx * sx)), "y": int(round(cy * sy)),
                    "x1": int(round(x1 * sx)), "y1": int(round(y1 * sy)),
                    "x2": int(round(x2 * sx)), "y2": int(round(y2 * sy)),
                    "xr": round(cx * sx / float(dw), 4),
                    "yr": round(cy * sy / float(dh), 4),
                })
            items.sort(key=lambda it: (it["y"], it["x"]))
            S.page_ocr = {"ts": time.time(), "ms": int((time.time() - t0) * 1000),
                          "w": dw, "h": dh, "items": items, "error": ""}
            S.page_ocr_seq += 1
            last_ok = time.time()
        except Exception as exc:
            S.page_ocr = dict(S.page_ocr, ts=time.time(), error=str(exc)[:120])
            time.sleep(0.8)
        time.sleep(1.0 if S.running else PAGE_OCR_INTERVAL)


def start_page_ocr():
    global _page_ocr_thread
    if _page_ocr_thread is not None and _page_ocr_thread.is_alive():
        return
    if not q.ocr_available():
        return
    _page_ocr_thread = threading.Thread(target=page_ocr_loop, name="page-ocr", daemon=True)
    _page_ocr_thread.start()


# ============================ 画面 ============================
def encode_frame(img):
    h, w = img.shape[:2]
    if w > PREVIEW_WIDTH:
        s = PREVIEW_WIDTH / float(w)
        img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
    return buf.tobytes() if ok else None


def preview_worker():
    """维护 /api/frame 的 JPEG 兜底画面。有实时流时直接从流帧编码，
    不再走 adb 截图；同一帧不重复编码，避免白耗 CPU 拖慢 OCR。"""
    last_ts = 0.0
    last_jpeg_ts = 0.0
    while True:
        try:
            stream = S.stream
            if stream is not None and stream.alive():
                if time.time() - last_jpeg_ts >= 1.2:      # 兜底画面够用就行，别抢转码的 CPU
                    img, ts = stream.frame()
                    if img is not None and ts != last_ts:
                        jpg = encode_frame(img)
                        if jpg:
                            S.frame = jpg
                            S.frame_ts = time.time()
                            last_ts = ts
                    last_jpeg_ts = time.time()
            elif not S.running and S.device.get("connected"):
                img = q.screenshot()
                ts = (q._frame_cache.get("ret_ts") or 0.0) if hasattr(q, "_frame_cache") else time.time()
                if img is not None and ts != last_ts:
                    jpg = encode_frame(img)
                    if jpg:
                        S.frame = jpg
                        S.frame_ts = time.time()
                        last_ts = ts
        except Exception:
            pass
        time.sleep(0.05)


def ocr_prewarm_worker():
    """空闲时提前加载 OCR，避免第一次点开始还要等模型初始化。"""
    time.sleep(1.2)
    try:
        if not q.ocr_available():
            return
        q.get_ocr()
        import numpy as np
        q.ocr_nodes(np.zeros((64, 64, 3), dtype=np.uint8))
        S.log("OCR 引擎已预热", "dim")
    except Exception as e:
        S.log(f"OCR 预热失败：{e}", "warn")


def days_bootstrap_worker():
    """启动后校准一次首页天数，修正上次退出时留下的旧缓存。"""
    for delay in (4.0, 8.0, 15.0, 25.0, 40.0):
        time.sleep(delay)
        if S.running:
            return
        try:
            n = q.read_free_days(fast=True)
        except Exception:
            n = None
        if n is not None:
            apply_real_days(n)
            return


# ============================ 点击计数 ============================
_orig_do_click = q.do_click


def _counting_do_click(x, y, target, label, source, screen=None):
    ok = _orig_do_click(x, y, target, label, source, screen)
    if ok:
        S.clicks += 1
        if target == "领取奖励":
            S.rounds += 1
            before = vip_days()
            S.vip["total"] = int(S.vip["total"]) + 1
            save_vip()
            after = vip_days()
            if after != before:
                S.log(f"看完一条 → 估算 {after} 天（手机实测为准，上限 {S.vip['cap']} 天）", "ok")
    return ok


q.do_click = _counting_do_click


# ============================ 主循环 ============================
def worker():
    # 读取机型参数（GUI 保存的配置在这里生效）
    q.load_profile()
    try:
        if q.PROFILE.get("ocr_width"):
            q.OCR_MAX_WIDTH = int(q.PROFILE["ocr_width"])
    except Exception:
        pass
    if q.PLATFORM == "ios":
        info = q.get_ios_device_info(force=True)
        apply_device_info(info)
        try:
            major = int(str(S.device.get("ios") or "").split(".", 1)[0])
        except Exception:
            major = 0
        if (0 < major < 27) or S.device.get("needs_wda"):
            if not q.ios_available():
                S.log("iOS 17–26.x 需要 WebDriverAgent，正在准备兼容通道…", "info")
                ok, err = WDA.ensure_running(dict(S.device or {}))
                if not ok:
                    S.wda_prompt = True
                    S.log(err or "WDA 启动失败", "error")
                    S.running = False
                    return
                q.configure_platform("ios", ios_wda.WDA_URL, q.IOS_BUNDLE_ID)
                q.screen_cache = None
                q._ios_device_cache.update(v=None, ts=0.0)
            S.log("旧版 iPhone 兼容通道已就绪", "ok")
        elif not q.ios_available():
            S.log("iPhone USB 已连接，正在准备免签直连（首次可能需要几分钟）…", "info")
            ok, err, code = q.ios_prepare()
            if not ok and not q.ios_available():
                if code == "developer_mode":
                    S.log("请在 iPhone 打开「设置 → 隐私与安全性 → 开发者模式」，开启并重启后再点开始", "error")
                else:
                    S.log(err or "iPhone 直连准备失败", "error")
                S.running = False
                return
            q.screen_cache = None
            q._ios_device_cache.update(v=None, ts=0.0)
            S.log("iPhone 免签直连已就绪", "ok")
    if not detect_device():
        if q.PLATFORM == "ios":
            S.log(S.device.get("error") or "未检测到 iPhone，请检查 USB、解锁并信任电脑", "error")
        else:
            S.log("未检测到设备：请检查 USB 连接与「USB 调试」授权", "error")
        S.running = False
        return

    sw, sh = q.screen_size()
    S.log(f"设备已连接：{S.device.get('name') or S.device.get('model')}  {sw}x{sh}"
          f"  {'iOS ' + S.device.get('ios', '') if q.PLATFORM == 'ios' else 'Android ' + S.device.get('android', '')}", "ok")
    S.log(f"OCR 主通道已启用，缩放宽度 {q.OCR_MAX_WIDTH}", "info")

    if q.PLATFORM == "ios":
        if not q.ios_launch_app():
            S.log("汽水音乐启动失败：请确认 App 已安装、手机已解锁后重试", "error")
            S.running = False
            return
        time.sleep(1.8)
        S.log("汽水音乐已切换到前台", "dim")

    if q.MUTE_ON_START:
        q.mute_on_start()

    # 手机 + 电脑防休眠必须在本线程里设置（SetThreadExecutionState 是按线程生效的）
    try:
        q.keep_awake()
    except Exception as e:
        S.log(f"防休眠设置失败：{e}", "warn")

    # 只有缓存显示已到上限时才复核，普通启动不再为了读天数而卡住
    if cap_reached():
        try:
            n0 = q.read_free_days(fast=False)
        except Exception:
            n0 = None
        apply_real_days(n0)
    else:
        S.log("启动优化：直接进入广告流程，天数在运行中校验", "dim")

    if cap_reached():
        S.log("🎉 免费听已到上限 %d 天，不用再刷了" % int(S.vip.get("cap", 30)), "ok")
        try:
            q.unmute()
        except Exception:
            pass
        try:
            q.keep_awake(False)
        except Exception:
            pass
        S.running = False
        return

    idle = 0
    feeder_idle = 0
    feed_tries = 0
    live_fails = 0
    S.start_ts = time.time()
    try:
        while not S.stop_flag.is_set():
            if idle % 12 == 0:
                try:
                    q.ensure_awake()
                except Exception:
                    pass
            # 任何路径下只要手机实测天数够上限就收工
            if cap_reached():
                S.log("🎉 免费听已到上限 %d 天，自动停止挂机" % int(S.vip.get("cap", 30)), "ok")
                break

            # 直播间检测：被拖进直播间后永远等不到目标按钮，必须主动逃出
            if (q.PLATFORM != "ios" or idle >= 6) and q.in_live_room():
                S.log("检测到进入直播间，正在退出…", "warn")
                ok = q.escape_live_room()
                idle = 0
                feeder_idle = 0
                if ok:
                    live_fails = 0
                else:
                    live_fails += 1
                    time.sleep(min(15, 3 * live_fails))
                continue

            # 停在首页说明广告流程断了（常见：领完奖励弹「恭喜获得第N天」模态弹窗）
            if "MainActivity" in q.current_focus():
                if (int(S.vip.get("real_days", -1)) < 0
                        or int(S.vip.get("real_days", -1)) >= int(S.vip.get("cap", 30)) - 1):
                    refresh_real_days()
                if cap_reached():
                    S.log("🎉 免费听已到上限 %d 天，自动停止挂机" % int(S.vip.get("cap", 30)), "ok")
                    S.stop_flag.set()
                    break
                feeder_idle += 1
                if feeder_idle >= 1:
                    feeder_idle = 0
                    feed_tries += 1
                    if feed_tries >= 3:
                        # 奖励弹窗点不动 = App UI 线程假死，只有强杀能救
                        S.log("首页弹窗点不动（App 假死），强杀重启 App", "warn")
                        q.restart_app()
                        feed_tries = 0
                    else:
                        S.log("停在首页，接续下一条广告", "warn")
                        q.enter_next_ad()
                        apply_real_days(q.LAST_FREE_DAYS)
                time.sleep(q.POLL_INTERVAL)
                continue
            feeder_idle = 0
            feed_tries = 0

            clicked = False
            screen = q.screenshot()
            if screen is not None:
                S.frame = encode_frame(screen)
                S.frame_ts = time.time()
                try:
                    target, nodes = q.fast_scan_and_click(screen, "ocr", idle=idle)
                    try:
                        n_day = q.parse_free_days(nodes)
                        if n_day is None:
                            n_day = q.parse_reward_days(nodes)
                    except Exception:
                        n_day = None
                    apply_real_days(n_day)
                    if cap_reached():
                        S.log("🎉 免费听已到上限 %d 天，自动停止挂机" % int(S.vip.get("cap", 30)), "ok")
                        S.stop_flag.set()
                        break
                    if target:
                        clicked = True
                except Exception as e:
                    S.log(f"识别/点击异常：{e}", "error")

            if clicked:
                idle = 0
                time.sleep(q.CLICK_COOLDOWN)
            else:
                idle += 1
                if idle % 12 == 0:
                    S.log(f"等待中…（{idle} 轮没找到可点按钮，广告可能还在播）", "dim")
                time.sleep(q.POLL_INTERVAL)
    except Exception as e:
        S.log(f"运行异常：{e}", "error")
    finally:
        try:
            q.unmute()
        except Exception:
            pass
        try:
            q.keep_awake(False)
        except Exception:
            pass
        S.running = False
        S.stop_flag.clear()
        S.log("已停止", "warn")


def start_run():
    if S.running:
        return {"started": False, "running": True}
    if not S.device.get("connected") and not detect_device():
        if q.PLATFORM == "ios":
            S.log(S.device.get("error") or "未检测到 iPhone，请检查 USB 连接并信任电脑", "error")
        else:
            S.log("未检测到设备：请检查 USB 连接与「USB 调试」授权", "error")
        return {"started": False, "running": False}
    if q.PLATFORM == "ios" and S.device.get("needs_wda") and not q.ios_available():
        status = WDA.status(device=dict(S.device or {}), deep=True)
        if not status.get("installed") or status.get("needs_resign"):
            S.wda_prompt = True
            message = ("WDA 签名已过期，请重新安装/续签" if status.get("needs_resign")
                       else "iOS 17–26.x 需要先安装 WDA")
            S.log(message, "warn")
            return {
                "started": False,
                "running": False,
                "needs_wda_setup": True,
                "wda": status,
            }
    S.wda_prompt = False
    S.clicks = 0
    S.rounds = 0
    S.running = True
    S.stop_flag.clear()
    if q.PLATFORM == "android" and (S.stream is None or not S.stream.alive()):
        start_stream()
    S.log("开始运行", "ok")
    threading.Thread(target=worker, daemon=True).start()
    return {"started": True, "running": True}


def _safe_unmute():
    for _ in range(40):
        if not S.running:
            break
        time.sleep(0.25)
    try:
        q.unmute()
    except Exception:
        pass


def stop_run():
    if not S.running:
        return
    S.stop_flag.set()
    S.log("正在停止…", "warn")
    threading.Thread(target=_safe_unmute, daemon=True).start()


# ============================ 页面 ============================
PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>汽水音乐自动化本地部署</title>
<style>
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{
  font:14px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro SC","PingFang SC","Microsoft YaHei",sans-serif;
  color:#0b0d16;overflow:hidden;-webkit-font-smoothing:antialiased;
}
/* 蓝紫渐变背景 + 两团柔光 */
body::before{
  content:"";position:fixed;inset:0;z-index:-2;
  background:linear-gradient(150deg,#dfe6ff 0%,#e9e2ff 38%,#e4ecff 68%,#eee6ff 100%);
}
body::after{
  content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
  background:
    radial-gradient(620px 420px at 14% -6%, rgba(110,140,255,.42), transparent 70%),
    radial-gradient(560px 400px at 88% 4%, rgba(160,110,255,.34), transparent 72%),
    radial-gradient(680px 460px at 62% 104%, rgba(120,180,255,.28), transparent 74%);
}
.wrap{height:100%;max-width:1400px;margin:0 auto;padding:14px;
  display:grid;grid-template-columns:176px minmax(0,1fr) 336px;gap:12px}

/* 液态玻璃卡片 */
.glass{
  background:linear-gradient(160deg,rgba(255,255,255,.44),rgba(255,255,255,.24));
  border:1px solid rgba(255,255,255,.85);
  border-radius:20px;
  box-shadow:0 12px 34px rgba(70,90,160,.16), inset 0 1px 0 rgba(255,255,255,.95);
  
}

/* ── 左列：项目名 ── */
.brand{display:flex;flex-direction:column;padding:18px 15px 15px;gap:0;min-height:0}
.brand .logo{width:34px;height:34px;border-radius:11px;display:grid;place-items:center;
  font-size:15px;font-weight:700;color:#fff;
  background:linear-gradient(150deg,#7c9bff,#8b5cf6);
  box-shadow:0 6px 16px rgba(124,110,255,.4)}
.brand h1{margin:10px 0 0;font-size:21px;line-height:1.5;font-weight:700;color:#080a12;letter-spacing:1px}
.brand .sub{margin-top:8px;font-size:11.5px;line-height:1.75;color:#4a5068}
.chip{display:flex;align-items:center;gap:7px;font-size:11.5px;color:#2a3050;
  padding:7px 9px;border-radius:11px;background:rgba(255,255,255,.38);
  border:1px solid rgba(255,255,255,.9);box-shadow:inset 0 1px 0 #fff}
.dot{width:6px;height:6px;border-radius:50%;background:#97a2c4}
.dot.on{background:#12b76a;box-shadow:0 0 8px rgba(18,183,106,.65)}
.dot.run{background:#7c9bff;box-shadow:0 0 8px rgba(124,155,255,.75);animation:pulse 1.4s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.qq{margin-top:2px;font-size:11px;letter-spacing:.4px;color:#5a6180;text-align:center;user-select:all}
body.dark .qq{color:#7d86a6}
.note{margin-top:10px;padding:8px 9px;border-radius:10px;font-size:10.5px;line-height:1.6;
  color:#7a4a12;background:rgba(255,196,92,.16);border:1px solid rgba(255,180,60,.28)}
body.dark .note{color:#e0b070;background:rgba(255,180,60,.09);border-color:rgba(255,180,60,.18)}

/* ── 中列 ── */
.main{display:flex;flex-direction:column;gap:12px;min-height:0}
.stack{display:flex;flex-direction:column;gap:12px;flex:1 1 auto;min-height:0}
.card{padding:14px 15px}
.card h2,.pv h2{margin:0 0 10px;font-size:11.5px;font-weight:700;letter-spacing:.05em;color:#3d4468}

.btnrow{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.btn{height:40px;border:0;border-radius:13px;font-size:14px;font-weight:700;color:#fff;
  cursor:pointer;transition:.18s;
  background:linear-gradient(150deg,#7c9bff,#6b7dff 45%,#8b5cf6);
  box-shadow:0 8px 22px rgba(110,110,255,.32), inset 0 1px 0 rgba(255,255,255,.45)}
.btn:hover{filter:brightness(1.05)}
.btn:disabled{opacity:.42;cursor:default;filter:none;box-shadow:none}
.btn.stop{background:linear-gradient(150deg,#ff9db0,#f2536f 48%,#d92d55);
  box-shadow:0 8px 22px rgba(242,83,111,.3), inset 0 1px 0 rgba(255,255,255,.4)}
.btn.mini{height:32px;font-size:12.5px;border-radius:11px}
.btn.ghost{background:rgba(255,255,255,.42);color:#20263f;
  box-shadow:inset 0 1px 0 #fff,0 2px 8px rgba(70,90,160,.1)}

.stats{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px}
.stat{padding:9px 10px;border-radius:13px;background:rgba(255,255,255,.40);
  border:1px solid rgba(255,255,255,.9)}
.stat .v{font-size:20px;font-weight:700;color:#080a12;line-height:1.2;font-variant-numeric:tabular-nums}
.stat .v.b{color:#4c5cf0}
.stat .k{font-size:11px;color:#4a5068;margin-top:2px}

.switch{display:flex;align-items:center;justify-content:space-between;margin-top:8px;font-size:13px}
.switch label{color:#151a2e;font-weight:600}
.tog{position:relative;width:42px;height:24px;flex:0 0 42px}
.tog input{position:absolute;inset:0;opacity:0;margin:0;cursor:pointer;z-index:2}
.tog span{position:absolute;inset:0;border-radius:999px;background:rgba(120,130,170,.32);transition:.2s}
.tog span::after{content:"";position:absolute;top:2px;left:2px;width:20px;height:20px;
  border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(20,30,70,.28);transition:.2s}
.tog input:checked + span{background:linear-gradient(150deg,#6b8cff,#8b5cf6)}
.tog input:checked + span::after{transform:translateX(18px)}

.viprow{display:flex;align-items:baseline;gap:8px;margin-top:2px}
.vipdays{font-size:38px;font-weight:800;line-height:1;letter-spacing:-1px;
  font-variant-numeric:tabular-nums;color:#0a0d18}
.vipunit{font-size:12px;color:#4a5068}
.vipcap{margin-left:auto;font-size:11.5px;color:#4a5068}
.bar{height:6px;border-radius:99px;background:rgba(120,140,200,.22);margin:10px 0 8px;overflow:hidden}
.bar i{display:block;height:100%;border-radius:99px;
  background:linear-gradient(90deg,#6b8cff,#8b5cf6);transition:width .4s}
.vipmeta{display:flex;gap:12px;font-size:11.5px;color:#4a5068;flex-wrap:wrap}
.vipmeta b{color:#0b0d16;font-weight:700}
.nums{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px}
.num{display:flex;flex-direction:column;gap:4px}
.num span{font-size:11px;color:#4a5068}
.num input,.cfgrow input,.cfgrow select{width:100%;height:30px;border-radius:10px;padding:0 8px;font-size:12.5px;
  color:#0b0d16;background:rgba(255,255,255,.52);border:1px solid rgba(255,255,255,.8);outline:none;
  box-shadow:inset 0 1px 2px rgba(60,80,140,.06)}
.num input:focus,.cfgrow input:focus,.cfgrow select:focus{border-color:#7c9bff}

.logbox{flex:1 1 auto;min-height:110px;overflow:auto;padding:10px 12px;border-radius:15px;
  font:12px/1.85 ui-monospace,"SF Mono",Consolas,monospace;color:#20263f;
  background:rgba(255,255,255,.36);border:1px solid rgba(255,255,255,.7);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.8)}
.logbox .t{color:#7b83a0;margin-right:6px}
.ok{color:#2f49c8}.warn{color:#a06400}.error{color:#c02b4e}
.dim{color:#5b6484}.info{color:#20263f}

/* ── 右列：参数 + 画面 ── */
.pv{display:flex;flex-direction:column;gap:10px;padding:14px;min-height:0}
.cfg{display:flex;flex-direction:column;gap:7px}
.cfgrow{display:flex;align-items:center;gap:8px;font-size:12px}
.cfgrow span{flex:0 0 44px;color:#4a5068}
.cfgrow input,.cfgrow select{flex:1 1 auto}
.iosrow{display:none}
.cfg2{display:grid;grid-template-columns:1fr 1fr;gap:7px}
.cfg2 .cfgrow span{flex:0 0 30px}
.cfghint{font-size:11px;line-height:1.6;color:#5b6484}
.wifi-block{margin-top:10px;padding:9px 10px;border-radius:12px;
  background:rgba(124,155,255,.08);border:1px solid rgba(124,155,255,.20)}
.wifi-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:7px}
.wifi-head b{font-size:11px;font-weight:600;color:#2c3355}
.wifi-chip{padding:2px 7px;border-radius:999px;font-size:10px;font-weight:600;
  background:rgba(140,150,180,.18);color:#5b6484;white-space:nowrap}
.wifi-chip.on{background:rgba(43,188,120,.16);color:#0f8b52}
.wifi-row{display:grid;grid-template-columns:minmax(0,1fr) 62px;gap:6px;margin-bottom:6px}
.wifi-ip,.wifi-port{padding:6px 8px;border-radius:9px;font-size:12px;color:#20263d;
  background:#fff;border:1px solid rgba(120,140,190,.30);min-width:0}
.wifi-btns{display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px}
.wifi-tip{margin:7px 0 0;font-size:10.5px;line-height:1.55;color:#5b6484}
.wifi-tip.ok{color:#0f8b52}
.wifi-tip.error{color:#c02b4e}
.devmeta{padding:7px 9px;border-radius:10px;background:rgba(124,155,255,.10);
  border:1px solid rgba(124,155,255,.18);font-size:11px;line-height:1.55;color:#3d4468;
  word-break:break-all}
.cfmsg{min-height:15px;font-size:11px;line-height:1.5;color:#5b6484}
.cfmsg.ok{color:#2f49c8}
.cfmsg.error{color:#c02b4e}
.cfgbtns{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:2px}
.preview{position:relative;flex:1 1 auto;min-height:150px;border-radius:15px;overflow:hidden;
  background:linear-gradient(155deg,#f7f8fa,#eceef2);border:1px solid rgba(255,255,255,.9);
  display:grid;place-items:center;box-shadow:0 10px 26px rgba(60,80,150,.10)}
.preview img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;display:block}
.badge{position:absolute;top:8px;left:8px;z-index:2;font-size:10.5px;padding:3px 7px;
  border-radius:8px;color:#fff;background:rgba(20,24,40,.55);
  border:1px solid rgba(255,255,255,.22);}
.empty{font-size:12px;color:#8f97b4;text-align:center;line-height:1.8}
.hint{font-size:11px;color:#5b6484;line-height:1.6;overflow-wrap:anywhere;word-break:break-word}
.ver{display:inline-block;margin-left:7px;padding:1px 6px;border-radius:6px;vertical-align:2px;
  font-size:10px;font-weight:600;letter-spacing:0;color:#0a84ff;
  background:rgba(10,132,255,.12);white-space:nowrap}
body.dark .ver{color:#6cb4ff;background:rgba(10,132,255,.2)}
/* ===== 暗色主题（body.dark 时生效） ===== */
body.dark{color:#e6e8ee}
body.dark::before{background:linear-gradient(150deg,#0a0b12,#0e0b18 40%,#07080f 100%)}
body.dark::after{background:
  radial-gradient(620px 420px at 14% -6%, rgba(96,124,255,.22), transparent 70%),
  radial-gradient(560px 400px at 88% 4%, rgba(150,104,255,.18), transparent 72%),
  radial-gradient(680px 460px at 62% 104%, rgba(80,140,255,.14), transparent 74%)}
body.dark .glass{background:linear-gradient(160deg,rgba(34,36,48,.48),rgba(18,19,26,.38));
  border-color:rgba(255,255,255,.10);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.10),0 14px 36px rgba(0,0,0,.5)}
body.dark .brand h1{color:#f4f6fb}
body.dark .brand .sub,body.dark .stat .k,body.dark .vipunit,body.dark .vipcap,
body.dark .vipmeta,body.dark .num span,body.dark .cfgrow span,
body.dark .cfghint,body.dark .hint,body.dark .cfmsg{color:#8a92ab}
body.dark .devmeta{background:rgba(124,155,255,.08);border-color:rgba(124,155,255,.16);color:#aeb7cf}
body.dark .cfmsg.ok{color:#8ea8ff}
body.dark .cfmsg.error{color:#ff8fa3}
body.dark .chip{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.08);color:#c3c9db;box-shadow:none}
body.dark .card h2,body.dark .pv h2{color:#8d95b0}
body.dark .stat{background:rgba(255,255,255,.05);border-color:rgba(255,255,255,.07)}
body.dark .stat .v{color:#f2f4fa}
body.dark .stat .v.b{color:#8ea8ff}
body.dark .switch label{color:#cfd5e8}
body.dark .vipdays{color:#fff}
body.dark .vipmeta b{color:#dfe3f0}
body.dark .num input,body.dark .cfgrow input,body.dark .cfgrow select{background:rgba(255,255,255,.07);
  border-color:rgba(255,255,255,.10);color:#eef1f8;box-shadow:none}
body.dark .logbox{background:rgba(6,7,12,.42);border-color:rgba(255,255,255,.06);color:#b9c0d0;box-shadow:none}
body.dark .logbox .t{color:#666e86}
body.dark .dim{color:#8b93a6}
body.dark .info{color:#c3c9d8}
body.dark .ok{color:#7fb2ff}
body.dark .warn{color:#ffce7a}
body.dark .error{color:#ff8fa3}
body.dark .btn.ghost{background:rgba(255,255,255,.09);color:#dde2f0;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.12)}
body.dark .bar{background:rgba(255,255,255,.10)}
body.dark .preview{border-color:rgba(255,255,255,.10);box-shadow:0 12px 30px rgba(0,0,0,.45)}
.themebtn{margin:0 0 8px;height:28px;border:1px solid rgba(255,255,255,.9);border-radius:10px;
  background:rgba(255,255,255,.62);color:#20263f;font-size:11.5px;font-weight:600;cursor:pointer;
  box-shadow:inset 0 1px 0 #fff;transition:.18s}
.themebtn:hover{filter:brightness(1.04)}
body.dark .themebtn{background:rgba(255,255,255,.08);border-color:rgba(255,255,255,.12);color:#dde2f0;box-shadow:none}
.steps{margin:16px 0 0;padding:14px 0 0 16px;font-size:11.5px;line-height:1.7;color:#3d4468;border-top:1px solid rgba(120,140,200,.20);list-style:none;counter-reset:st}
.steps li{position:relative;margin-bottom:9px;padding-left:16px;counter-increment:st}
.steps li::before{content:counter(st);position:absolute;left:0;top:1px;width:13px;height:13px;border-radius:50%;background:rgba(124,155,255,.22);color:#4054c8;font-size:9px;font-weight:700;display:grid;place-items:center;line-height:1}
.steps li:last-child{margin-bottom:0}
.bottom{margin-top:auto;padding-top:14px;display:flex;flex-direction:column;gap:8px}
body.dark .steps{color:#98a0b8}
body.dark .steps{border-top-color:rgba(255,255,255,.08)}
body.dark .steps li::before{background:rgba(142,168,255,.20);color:#a9bdff}

/* ================= iOS 风格界面 ================= */
:root{
  --ios-blue:#007aff; --ios-green:#34c759; --ios-red:#ff3b30;
  --ios-orange:#ff9500; --ios-gray:#8e8e93; --ios-bg:#f2f2f7;
  --ios-card:#ffffff; --ios-fill:#f2f2f7; --ios-sep:rgba(60,60,67,.12);
}
body{
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","SF Pro Display",
    "PingFang SC","Microsoft YaHei",sans-serif;
  background:var(--ios-bg);color:#1c1c1e;overflow:hidden;
}
body::before,body::after{display:none}
.bg{position:fixed;inset:0;z-index:0;overflow:hidden;pointer-events:none;
  background:
    radial-gradient(42% 48% at 12% 4%, rgba(90,200,250,.20), transparent 72%),
    radial-gradient(38% 42% at 88% 8%, rgba(191,90,242,.16), transparent 72%),
    radial-gradient(44% 46% at 76% 96%, rgba(255,159,10,.14), transparent 72%),
    radial-gradient(38% 42% at 20% 92%, rgba(52,199,89,.12), transparent 72%),
    linear-gradient(150deg,#f6f8fd 0%,#f1f3fa 46%,#edf0f7 100%)}
.bg::before,.bg::after{content:"";position:absolute;border-radius:50%;
  filter:blur(60px);opacity:.40;will-change:transform}
.bg::before{width:52vw;height:52vw;left:-14vw;top:-22vw;
  background:radial-gradient(circle at 45% 45%,#5ac8fa,transparent 66%);
  animation:glassfloat 26s ease-in-out infinite alternate}
.bg::after{width:46vw;height:46vw;right:-10vw;bottom:-24vw;
  background:radial-gradient(circle at 50% 50%,#bf5af2,transparent 66%);
  animation:glassfloat 32s ease-in-out infinite alternate-reverse}
@keyframes glassfloat{from{transform:translate3d(-1.5%,-1%,0) scale(1.02)}
  to{transform:translate3d(2.5%,2%,0) scale(1.08)}}
@media (prefers-reduced-motion: reduce){.bg::before,.bg::after{animation:none}}
.wrap{height:100%;max-width:1560px;margin:0 auto;padding:14px;
  display:grid;grid-template-columns:204px minmax(0,1fr) 324px;
  grid-template-rows:auto auto minmax(0,1fr);gap:12px;position:relative;z-index:1}
.topbar{grid-column:1/-1;display:flex;align-items:center;gap:16px;
  padding:12px 16px;border-radius:22px}
.statusbar{grid-column:1/-1;display:flex;align-items:center;justify-content:space-between;
  gap:12px;padding:10px 14px;border-radius:18px}
.brand{grid-column:1;grid-row:3;padding:18px 16px 15px}
.main{grid-column:2;grid-row:3;min-height:0;
  display:grid;grid-template-columns:minmax(290px,.9fr) minmax(340px,1.1fr);gap:12px}
.pv{grid-column:3;grid-row:3;padding:12px;gap:8px;min-height:0;overflow-y:auto}
.glass{position:relative;
  background:
    radial-gradient(120% 100% at 0% 0%, rgba(255,255,255,.46), transparent 55%),
    linear-gradient(135deg, rgba(255,255,255,.72), rgba(255,255,255,.50) 52%,
      rgba(255,255,255,.64));
  border:1px solid rgba(255,255,255,.76);border-radius:24px;
  box-shadow:
    inset 0 1px 0 rgba(255,255,255,.92),
    inset 0 -1px 0 rgba(255,255,255,.20),
    0 24px 55px rgba(30,50,90,.13),0 2px 8px rgba(30,50,90,.05);
  }
.glass::after{content:"";position:absolute;left:16px;right:16px;top:0;height:1px;
  border-radius:1px;pointer-events:none;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.96),transparent)}
.topbrand{display:flex;align-items:center;gap:12px;min-width:220px}
.topbrand .logo{width:42px;height:42px;border-radius:13px;display:grid;place-items:center;
  font-size:18px;font-weight:700;color:#fff;
  background:linear-gradient(160deg,#0a84ff,#5e5ce6);
  box-shadow:0 8px 20px rgba(0,122,255,.28)}
.topbrand .logo.avatar{position:relative;overflow:hidden;padding:0;
  border:1.5px solid rgba(255,255,255,.88);
  background:linear-gradient(160deg,#ffb8d2,#ff8fb8);
  box-shadow:0 8px 20px rgba(255,105,160,.25)}
.topbrand .logo.avatar img{position:absolute;inset:0;display:block;
  width:100%;height:100%;object-fit:cover}
.topbrand-text h1{margin:0;font-size:22px;line-height:1.2;font-weight:700;
  letter-spacing:-.5px;color:#1c1c1e}
.topbrand-text .sub{margin-top:3px;font-size:11.5px;color:var(--ios-gray)}
.plat-switch{margin-left:auto;display:flex;gap:4px;padding:4px;
  border-radius:17px;border:1px solid rgba(255,255,255,.66);
  background:linear-gradient(135deg,rgba(255,255,255,.55),rgba(255,255,255,.26));
  box-shadow:inset 0 1px 0 rgba(255,255,255,.85),0 7px 20px rgba(30,50,90,.08);
  }
.plat-btn{display:flex;align-items:center;gap:9px;padding:7px 14px 7px 8px;
  border:0;border-radius:13px;background:transparent;cursor:pointer;
  transition:background .18s,box-shadow .18s,transform .12s}
.plat-btn:active{transform:scale(.98)}
.plat-btn.active{background:linear-gradient(180deg,#fff,rgba(255,255,255,.90));
  box-shadow:0 2px 7px rgba(0,0,0,.14),inset 0 1px 0 #fff}
.plat-ico{width:30px;height:30px;border-radius:10px;display:grid;place-items:center;
  background:#e5e5ea;color:#3a3a3c;font-size:15px;font-weight:800;line-height:1}
.plat-ico svg{width:17px;height:17px;display:block}
.plat-btn.active .plat-ico{background:var(--ios-blue);color:#fff}
.plat-btn[data-platform="android"] .plat-ico{
  background:#e9f8ee;color:#3ddc84;
  box-shadow:inset 0 0 0 1px rgba(52,199,89,.10)}
.plat-btn[data-platform="android"] .plat-ico svg{width:19px;height:19px}
.plat-btn[data-platform="android"].active .plat-ico{
  background:#e1f7e9;color:#20bb59;
  box-shadow:inset 0 0 0 1px rgba(52,199,89,.18),0 2px 7px rgba(52,199,89,.16)}
.plat-txt{display:flex;flex-direction:column;align-items:flex-start;line-height:1.15}
.plat-txt b{font-size:13px;color:#1c1c1e}
.plat-txt small{font-size:10px;color:var(--ios-gray);margin-top:2px}
.themebtn{margin:0;height:34px;padding:0 14px;border-radius:999px;
  border:1px solid rgba(0,0,0,.08);background:rgba(255,255,255,.82);
  color:#1c1c1e;font-size:12px;font-weight:600;cursor:pointer;
  box-shadow:0 1px 2px rgba(0,0,0,.04);transition:background .16s,transform .12s}
.themebtn:active{transform:scale(.97)}
.supportbtn{display:inline-flex;align-items:center;gap:6px;height:34px;padding:0 14px;
  border-radius:999px;border:1px solid rgba(255,149,0,.28);
  background:linear-gradient(180deg,#fff8ec,#ffedd5);color:#9a5600;
  font-size:12px;font-weight:700;cursor:pointer;white-space:nowrap;
  box-shadow:0 1px 2px rgba(255,149,0,.12);transition:filter .16s,transform .12s}
.supportbtn:hover{filter:brightness(1.02)}
.supportbtn:active{transform:scale(.97)}
.supportbtn .ico{display:grid;place-items:center}
.supportbtn .ico svg{width:15px;height:15px}
.status-main{display:flex;align-items:center;gap:10px;min-width:0}
.status-text{display:flex;flex-direction:column;min-width:0}
.status-text b{font-size:14px;color:#1c1c1e;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;max-width:70vw}
.status-text small{font-size:11px;color:var(--ios-gray);margin-top:1px}
.dot{width:8px;height:8px;flex:0 0 8px;border-radius:50%;background:#c7c7cc}
.dot.on{background:var(--ios-green);box-shadow:0 0 0 4px rgba(52,199,89,.14)}
.dot.run{background:var(--ios-blue);box-shadow:0 0 0 4px rgba(0,122,255,.14);
  animation:pulse 1.4s ease-in-out infinite}
.side-title{font-size:11px;font-weight:700;letter-spacing:.1em;
  text-transform:uppercase;color:var(--ios-gray)}
.steps{margin:12px 0 0;padding:12px 0 0;border-top:1px solid var(--ios-sep);
  font-size:12px;line-height:1.65;color:#3a3a3c;list-style:none;counter-reset:st}
.steps li{position:relative;margin-bottom:10px;padding-left:23px}
.steps li::before{width:16px;height:16px;background:var(--ios-blue);color:#fff;
  font-size:9px;font-weight:700;top:1px}
.note{margin-top:12px;padding:9px 10px;border-radius:12px;font-size:10.5px;
  line-height:1.6;color:#6e6e73;background:rgba(118,118,128,.10);
  border:1px solid rgba(118,118,128,.10)}
.card h2,.pv h2{margin:0 0 10px;font-size:11px;font-weight:700;
  letter-spacing:.09em;text-transform:uppercase;color:var(--ios-gray)}
.card{padding:16px}
.stat{background:var(--ios-fill);border:0;border-radius:16px;padding:11px 12px}
.stat .v{color:#1c1c1e;font-size:24px;letter-spacing:-.5px}
.stat .v.b{color:var(--ios-blue)}
.stat .k{color:var(--ios-gray);margin-top:3px}
.switch{font-size:13px}
.switch label{color:#1c1c1e;font-weight:500}
.tog span{background:#e5e5ea}
.tog input:checked + span{background:var(--ios-green)}
.btn{height:46px;border-radius:14px;border:0;color:#fff;
  background:linear-gradient(180deg,#339dff,#007aff 58%,#0068d7);
  font-size:15px;font-weight:600;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.38),0 9px 22px rgba(0,122,255,.28);
  transition:transform .12s,filter .16s}
.btn:active{transform:scale(.985)}
.btn:disabled{opacity:.42;box-shadow:none}
.btn.stop{background:linear-gradient(180deg,#ff6f67,#ff3b30 58%,#d92d25);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.35),0 9px 22px rgba(255,59,48,.24)}
.btn.ghost{background:#e5e5ea;color:#1c1c1e;box-shadow:none}
.btn.mini{height:36px;border-radius:11px;font-size:13px;box-shadow:none}
.vipdays{color:#1c1c1e;font-size:40px;letter-spacing:-1.5px}
.vipunit,.vipcap,.vipmeta,.num span{color:var(--ios-gray)}
.vipmeta b{color:#1c1c1e}
.bar{background:#e5e5ea;height:7px}
.bar i{background:linear-gradient(90deg,#0a84ff,#5e5ce6)}
.num input,.cfgrow input,.cfgrow select{background:var(--ios-fill);border:1px solid transparent;
  border-radius:11px;height:34px;color:#1c1c1e;box-shadow:none}
.num input:focus,.cfgrow input:focus,.cfgrow select:focus{
  border-color:var(--ios-blue);background:#fff}
.cfgrow span{color:var(--ios-gray)}
.cfg2 .cfgrow span{flex:0 0 40px}
.pv .cfg{gap:6px}
.pv .cfgrow{font-size:11.5px}
.pv .cfgrow span{flex-basis:38px}
.pv .cfgrow input,.pv .cfgrow select{height:31px;font-size:12px}
.pv .cfgbtns{gap:6px}
.pv .cfghint{font-size:10.5px;line-height:1.55}
.logbox{background:var(--ios-fill);border:0;border-radius:16px;color:#3a3a3c;
  box-shadow:none;font-size:11.5px;line-height:1.8}
.logbox .t{color:#a1a1a6}
.devmeta{background:var(--ios-fill);border:0;border-radius:12px;color:#3a3a3c;
  white-space:pre-line;max-height:none;overflow:visible;font-size:10.5px;line-height:1.55}
.cfghint,.hint,.cfmsg{color:var(--ios-gray)}
.cfmsg.ok{color:var(--ios-blue)}
.cfmsg.error{color:var(--ios-red)}
.preview{background:linear-gradient(155deg,#f7f8fa,#eceef2);border:0;border-radius:24px;
  box-shadow:inset 0 0 0 1px rgba(255,255,255,.82),0 10px 24px rgba(30,50,90,.07)}
.preview-card{display:flex;flex-direction:column;min-height:0;padding:14px;position:relative}
.preview-head{display:flex;align-items:center;justify-content:space-between;gap:10px}
.preview-head h2{margin:0;font-size:11px;font-weight:700;letter-spacing:.09em;
  text-transform:uppercase;color:var(--ios-gray)}
.preview-expand{height:28px;padding:0 11px;border:1px solid rgba(0,0,0,.07);
  border-radius:999px;background:rgba(255,255,255,.72);color:#3a3a3c;
  font-size:11px;font-weight:600;cursor:pointer}
.preview-expand:active{transform:scale(.97)}
.preview-card .preview{flex:1 1 auto;min-height:320px;margin-top:10px}
.preview-card .hint{margin-top:8px;text-align:center}
.preview-card.zoomed{position:fixed;inset:14px;z-index:75;padding:18px;
  background:linear-gradient(145deg,rgba(252,252,254,.98),rgba(235,237,241,.98));
  border-color:rgba(255,255,255,.92);box-shadow:0 40px 100px rgba(30,41,59,.26)}
.preview-card.zoomed .preview-head h2{color:#6e6e73}
.preview-card.zoomed .preview-expand{background:rgba(255,255,255,.76);
  border-color:rgba(60,60,67,.08);color:#1c1c1e}
.preview-card.zoomed .preview{min-height:0;margin-top:14px}
.preview-card.zoomed .hint{color:#6e6e73}
.badge{background:rgba(0,0,0,.55);border-color:rgba(255,255,255,.16);border-radius:10px}
.empty{color:#8e8e93}
.iosguide{display:none;margin-top:2px;padding:10px 12px;border-radius:12px;
  background:var(--ios-fill);font-size:11.5px;color:#3a3a3c}
.iosguide summary{font-weight:600;cursor:pointer;outline:none}
.iosguide ol{margin:8px 0 0;padding-left:18px;line-height:1.65}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;
  overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.chip{background:var(--ios-fill);border:0;box-shadow:none;color:#3a3a3c;
  border-radius:12px;padding:8px 10px}
.qq{color:var(--ios-gray)}

/* ================= 旧版 iPhone WDA ================= */
.wda-card{display:none;margin-top:9px;padding:11px 12px;border-radius:16px;
  background:linear-gradient(145deg,rgba(0,122,255,.09),rgba(255,255,255,.42));
  border:1px solid rgba(0,122,255,.14)}
.wda-card.show{display:block}
.wda-card-head{display:flex;align-items:center;gap:9px}
.wda-apple{width:31px;height:31px;flex:0 0 31px;border-radius:10px;display:grid;
  place-items:center;background:linear-gradient(160deg,#4b4b50,#1c1c1e);color:#fff;
  box-shadow:0 5px 12px rgba(20,20,25,.18)}
.wda-apple svg{width:17px;height:17px}
.wda-card-title{min-width:0;flex:1;display:flex;flex-direction:column;line-height:1.25}
.wda-card-title b{font-size:12.5px;color:#1c1c1e}
.wda-card-title small{margin-top:2px;font-size:10px;color:var(--ios-gray);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wda-chip{flex:0 0 auto;padding:4px 8px;border-radius:999px;background:rgba(118,118,128,.13);
  color:#6e6e73;font-size:9.5px;font-weight:700}
.wda-chip.ok{background:rgba(52,199,89,.15);color:#248a3d}
.wda-chip.warn{background:rgba(255,149,0,.15);color:#a56400}
.wda-chip.err{background:rgba(255,59,48,.13);color:#c0271f}
.wda-card-copy{margin:8px 0 0;font-size:10.5px;line-height:1.55;color:#5b6484}
.wda-card-btn{width:100%;margin-top:8px;height:32px;border:0;border-radius:10px;
  background:linear-gradient(180deg,#339dff,#007aff);color:#fff;font:inherit;
  font-size:11.5px;font-weight:700;cursor:pointer;box-shadow:0 5px 13px rgba(0,122,255,.20)}
.wda-card-btn:active{transform:scale(.985)}
.wda-card.coredevice{background:linear-gradient(145deg,rgba(52,199,89,.10),rgba(255,255,255,.44));
  border-color:rgba(52,199,89,.16)}
.wda-card.coredevice .wda-card-btn{display:none}
.wda-sheet{width:min(620px,100%)}
.wda-hero{display:flex;align-items:flex-start;gap:13px;padding:1px 28px 0 0}
.wda-hero .wda-apple{width:45px;height:45px;flex-basis:45px;border-radius:14px}
.wda-hero .wda-apple svg{width:24px;height:24px}
.wda-hero h3{margin:0;font-size:20px;letter-spacing:-.3px;color:#1c1c1e}
.wda-hero p{margin:5px 0 0;font-size:11.5px;line-height:1.65;color:#6e6e73}
.wda-warning{display:flex;gap:8px;margin-top:13px;padding:10px 11px;border-radius:12px;
  background:rgba(255,149,0,.11);border:1px solid rgba(255,149,0,.16);
  color:#7a4a12;font-size:10.8px;line-height:1.6}
.wda-warning b{font-weight:700}
.wda-steps{margin:12px 0 0;padding:0;list-style:none;display:grid;
  grid-template-columns:repeat(3,1fr);gap:7px;counter-reset:wda}
.wda-steps li{position:relative;padding:9px 9px 9px 28px;border-radius:11px;
  background:rgba(118,118,128,.08);font-size:10px;line-height:1.45;color:#3a3a3c;
  counter-increment:wda}
.wda-steps li::before{content:counter(wda);position:absolute;left:8px;top:9px;
  width:14px;height:14px;border-radius:50%;display:grid;place-items:center;
  background:rgba(0,122,255,.14);color:#0068d7;font-size:8px;font-weight:800}
.wda-status{display:grid;grid-template-columns:1fr 1fr;gap:7px;margin-top:12px}
.wda-status .item{padding:8px 10px;border-radius:11px;background:var(--ios-fill)}
.wda-status .k{font-size:9.5px;color:var(--ios-gray)}
.wda-status .v{margin-top:2px;font-size:11px;font-weight:600;color:#1c1c1e;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wda-progress{height:5px;margin-top:12px;border-radius:99px;background:rgba(118,118,128,.14);
  overflow:hidden;display:none}
.wda-progress.show{display:block}
.wda-progress i{display:block;height:100%;width:0;border-radius:99px;
  background:linear-gradient(90deg,#0a84ff,#5e5ce6);transition:width .3s}
.wda-actions{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:12px}
.wda-actions .btn{height:39px;font-size:12px;border-radius:11px}
.wda-actions .primary{grid-column:1/-1}
.wda-log{height:132px;margin-top:11px;padding:9px 11px;overflow:auto;border-radius:12px;
  background:rgba(0,0,0,.045);border:1px solid rgba(118,118,128,.08);
  font:10px/1.7 ui-monospace,"SF Mono",Consolas,monospace;color:#4a5068}
.wda-log .dim{color:#8e8e93}.wda-log .ok{color:#248a3d}.wda-log .error{color:#c0271f}
.wda-foot{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:10px}
.wda-foot small{font-size:9.5px;line-height:1.5;color:var(--ios-gray)}
.wda-logout{border:0;background:transparent;color:#8e8e93;font-size:10px;
  text-decoration:underline;cursor:pointer;padding:2px}
body.dark .wda-card{background:linear-gradient(145deg,rgba(10,132,255,.13),rgba(44,44,46,.60));
  border-color:rgba(10,132,255,.20)}
body.dark .wda-card.coredevice{background:linear-gradient(145deg,rgba(52,199,89,.13),rgba(44,44,46,.60));
  border-color:rgba(52,199,89,.20)}
body.dark .wda-card-title b,body.dark .wda-hero h3,body.dark .wda-status .v{color:#f2f2f7}
body.dark .wda-card-copy,body.dark .wda-hero p,body.dark .wda-foot small{color:#aeaeb2}
body.dark .wda-warning{background:rgba(255,159,10,.14);border-color:rgba(255,159,10,.20);color:#ffc46b}
body.dark .wda-steps li{background:rgba(118,118,128,.16);color:#d1d1d6}
body.dark .wda-steps li::before{background:rgba(10,132,255,.20);color:#8ec5ff}
body.dark .wda-status .item{background:#2c2c2e}
body.dark .wda-log{background:rgba(0,0,0,.22);border-color:rgba(255,255,255,.06);color:#c7c7cc}

/* ================= 支持弹窗 ================= */
.modal{position:fixed;inset:0;z-index:80;display:none;align-items:center;justify-content:center;
  padding:18px;background:rgba(12,16,28,.30);}
.modal.show{display:flex}
.sheet{width:min(480px,100%);max-height:calc(100vh - 36px);overflow:auto;position:relative;
  background:linear-gradient(145deg,rgba(255,255,255,.93),rgba(255,255,255,.76));
  border:1px solid rgba(255,255,255,.86);border-radius:28px;padding:22px 22px 18px;
  
  box-shadow:0 40px 100px rgba(20,30,60,.28),inset 0 1px 0 rgba(255,255,255,.96);
  animation:sheetIn .26s cubic-bezier(.22,.9,.24,1)}
@keyframes sheetIn{from{opacity:0;transform:translateY(18px) scale(.98)}
  to{opacity:1;transform:translateY(0) scale(1)}}
.sheet-close{position:absolute;top:13px;right:13px;width:30px;height:30px;border:0;border-radius:50%;
  background:rgba(118,118,128,.14);color:var(--ios-gray);font-size:15px;line-height:1;
  cursor:pointer;display:grid;place-items:center;transition:background .16s}
.sheet-close:hover{background:rgba(118,118,128,.22)}
.support-hero{text-align:center;padding:6px 10px 0}
.support-hero .appmark{width:54px;height:54px;margin:0 auto 10px;border-radius:17px;display:grid;
  place-items:center;color:#fff;font-size:24px;font-weight:700;
  background:linear-gradient(160deg,#0a84ff,#5e5ce6);
  box-shadow:0 10px 24px rgba(0,122,255,.30)}
.support-eyebrow{display:inline-flex;align-items:center;gap:6px;margin-bottom:7px;
  padding:5px 10px;border-radius:999px;background:rgba(118,118,128,.13);
  color:#6e6e73;font-size:10.5px;font-weight:600}
.support-eyebrow.run{background:rgba(52,199,89,.14);color:#248a3d}
.support-eyebrow.run::before{content:"";width:6px;height:6px;border-radius:50%;
  background:#34c759;box-shadow:0 0 0 3px rgba(52,199,89,.16)}
.support-hero h3{margin:0;font-size:21px;font-weight:700;letter-spacing:-.4px;color:#1c1c1e}
.support-hero p{margin:9px 0 0;font-size:12.5px;line-height:1.75;color:#6e6e73;
  text-wrap:pretty}
.support-hero p b{color:#1c1c1e;font-weight:700}
.support-free{display:flex;align-items:center;justify-content:center;gap:7px;
  margin-top:12px;padding:9px 12px;border-radius:12px;
  background:rgba(52,199,89,.13);color:#1f7a37;font-size:12px;font-weight:700;
  line-height:1.4}
.support-ask{display:flex;align-items:center;justify-content:center;gap:8px;
  margin-top:15px;font-size:11.5px;color:var(--ios-gray)}
.support-ask .cup-mini{width:24px;height:24px;flex:0 0 24px;border-radius:8px;display:grid;
  place-items:center;background:linear-gradient(160deg,#ffb340,#ff9500);
  box-shadow:0 4px 10px rgba(255,149,0,.22)}
.support-ask .cup-mini svg{width:14px;height:14px}
.support-continue{width:100%;margin-top:14px}
.pay-tabs{display:flex;gap:4px;padding:4px;margin:12px 0 12px;
  border-radius:14px;background:rgba(118,118,128,.12)}
.pay-tab{flex:1;height:34px;border:0;border-radius:11px;background:transparent;
  color:#3a3a3c;font-size:12.5px;font-weight:600;cursor:pointer;transition:.16s}
.pay-tab.active{background:#fff;box-shadow:0 1px 4px rgba(0,0,0,.14);color:#1c1c1e}
.pay-tab[data-kind="wechat"].active{color:#07a854}
.pay-tab[data-kind="alipay"].active{color:#1677ff}
.qr-stage{position:relative;display:grid;place-items:center;min-height:272px;padding:14px;
  border-radius:20px;background:var(--ios-fill);border:1.5px dashed rgba(118,118,128,.30);
  transition:border-color .16s,background .16s}
.qr-stage.hasimg{border-style:solid;border-color:rgba(0,0,0,.06);background:#fff;padding:12px}
.qr-img{display:none;width:248px;height:248px;object-fit:contain;border-radius:12px;background:#fff}
.qr-empty{text-align:center;color:var(--ios-gray);font-size:11.5px;line-height:1.75}
.qr-empty .big{font-size:30px;line-height:1;margin-bottom:8px}
.qr-empty b{display:block;margin-bottom:3px;color:#3a3a3c;font-size:13px}
.qr-hint{min-height:17px;margin-top:8px;text-align:center;font-size:10.5px;
  line-height:1.6;color:var(--ios-gray)}
.qr-hint.ok{color:#248a3d}
.qr-hint.error{color:var(--ios-red)}

body.dark{background:#000;color:#f2f2f7}
body.dark .bg{background:
    radial-gradient(42% 48% at 12% 4%, rgba(10,132,255,.28), transparent 72%),
    radial-gradient(38% 42% at 88% 8%, rgba(191,90,242,.22), transparent 72%),
    radial-gradient(44% 46% at 76% 96%, rgba(255,159,10,.16), transparent 72%),
    radial-gradient(38% 42% at 20% 92%, rgba(52,199,89,.14), transparent 72%),
    linear-gradient(150deg,#050507 0%,#0b0b0f 52%,#07070a 100%)}
body.dark .glass{background:
    radial-gradient(120% 100% at 0% 0%, rgba(255,255,255,.09), transparent 55%),
    linear-gradient(135deg,rgba(46,46,50,.66),rgba(20,20,24,.50));
  border-color:rgba(255,255,255,.14);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.15),0 26px 60px rgba(0,0,0,.52)}
body.dark .glass::after{background:linear-gradient(90deg,transparent,
  rgba(255,255,255,.26),transparent)}
body.dark .topbrand-text h1,body.dark .status-text b,body.dark .stat .v,
body.dark .switch label,body.dark .vipdays,body.dark .vipmeta b,
body.dark .plat-txt b,body.dark .themebtn{color:#f2f2f7}
body.dark .topbrand-text .sub,body.dark .status-text small,body.dark .stat .k,
body.dark .vipunit,body.dark .vipcap,body.dark .vipmeta,body.dark .num span,
body.dark .cfgrow span,body.dark .cfghint,body.dark .hint,body.dark .cfmsg,
body.dark .side-title,body.dark .qq{color:var(--ios-gray)}
body.dark .plat-switch{background:linear-gradient(135deg,rgba(58,58,62,.58),rgba(28,28,32,.44));
  border-color:rgba(255,255,255,.12);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.14),0 7px 20px rgba(0,0,0,.35)}
body.dark .plat-btn.active{background:linear-gradient(180deg,#48484c,#333337);
  box-shadow:0 2px 7px rgba(0,0,0,.45),inset 0 1px 0 rgba(255,255,255,.16)}
body.dark .plat-ico{background:#3a3a3c;color:#fff}
body.dark .plat-btn[data-platform="android"] .plat-ico{
  background:rgba(52,199,89,.14);color:#3ddc84;
  box-shadow:inset 0 0 0 1px rgba(61,220,132,.10)}
body.dark .plat-btn[data-platform="android"].active .plat-ico{
  background:rgba(52,199,89,.22);color:#4ee58d;
  box-shadow:inset 0 0 0 1px rgba(61,220,132,.20),0 2px 8px rgba(52,199,89,.12)}
body.dark .themebtn{background:#2c2c2e;border-color:rgba(255,255,255,.08)}
body.dark .stat,body.dark .logbox,body.dark .devmeta,body.dark .iosguide,
body.dark .num input,body.dark .cfgrow input,body.dark .cfgrow select{background:#2c2c2e}
body.dark .num input,body.dark .cfgrow input,body.dark .cfgrow select{color:#f2f2f7}
body.dark .logbox{color:#d1d1d6}
body.dark .steps{color:#c7c7cc;border-top-color:var(--ios-sep)}
body.dark .note{background:rgba(118,118,128,.16);border-color:rgba(255,255,255,.06);color:#aeaeb2}
body.dark .card h2,body.dark .pv h2{color:var(--ios-gray)}
body.dark .bar{background:#3a3a3c}
body.dark .btn.ghost{background:#3a3a3c;color:#f2f2f7}
body.dark .progress,body.dark .chip{background:#2c2c2e;color:#d1d1d6}
body.dark .supportbtn{background:rgba(255,149,0,.14);border-color:rgba(255,159,10,.30);color:#ffb340}
body.dark .sheet{background:linear-gradient(145deg,rgba(46,46,50,.94),rgba(24,24,28,.88));
  border-color:rgba(255,255,255,.14);
  box-shadow:0 40px 100px rgba(0,0,0,.72),inset 0 1px 0 rgba(255,255,255,.15)}
body.dark .support-hero h3{color:#f2f2f7}
body.dark .support-hero p{color:#aeaeb2}
body.dark .support-hero p b{color:#f2f2f7}
body.dark .support-eyebrow{background:rgba(118,118,128,.24);color:#aeaeb2}
body.dark .support-eyebrow.run{background:rgba(52,199,89,.18);color:#7ee2a0}
body.dark .support-free{background:rgba(52,199,89,.18);color:#7ee2a0}
body.dark .pay-tabs{background:rgba(118,118,128,.24)}
body.dark .pay-tab{color:#d1d1d6}
body.dark .pay-tab.active{background:#3a3a3c;color:#fff}
body.dark .qr-stage{background:#2c2c2e;border-color:rgba(255,255,255,.14)}
body.dark .qr-stage.hasimg{background:#fff;border-color:transparent}
body.dark .qr-empty b{color:#f2f2f7}
body.dark .preview-expand{background:rgba(255,255,255,.10);
  border-color:rgba(255,255,255,.10);color:#d1d1d6}

/* ================= 三栏工作台布局 ================= */
.wrap{
  max-width:1760px;
  grid-template-columns:minmax(312px,344px) minmax(0,1fr) minmax(286px,316px);
  grid-template-areas:
    "top top top"
    "status status status"
    "rail workspace settings";
  align-items:stretch}
.topbar{grid-area:top;padding:10px 14px;border-radius:20px}
.statusbar{grid-area:status;padding:9px 13px;border-radius:18px}
.rail{grid-area:rail;display:flex;flex-direction:column;gap:10px;min-height:0;
  overflow-y:auto;overscroll-behavior:contain;padding-right:1px}
.rail::-webkit-scrollbar{width:5px}
.rail::-webkit-scrollbar-thumb{background:rgba(118,118,128,.25);border-radius:99px}
.workspace{grid-area:workspace;display:grid;grid-template-columns:minmax(340px,42%) minmax(0,1fr);
  min-height:0;padding:0;overflow:hidden}
.pv{grid-area:settings}
.rail .card{padding:12px 13px}
.rail .control-card,.rail .vip-card{flex:0 0 auto}
.panel-head{display:flex;align-items:center;justify-content:space-between;gap:10px;
  min-height:20px;margin-bottom:10px}
.panel-head h2{margin:0!important}
.panel-chip{display:inline-flex;align-items:center;gap:4px;min-height:23px;padding:0 9px;
  border-radius:999px;background:rgba(0,122,255,.10);color:var(--ios-blue);
  font-size:10.5px;font-weight:700;white-space:nowrap}
.panel-chip.soft{background:var(--ios-fill);color:var(--ios-gray);font-weight:600}
.panel-chip.soft b{color:#1c1c1e;font-weight:700}
.panel-chip.run{background:rgba(52,199,89,.13);color:#248a3d}
.control-card .btnrow{margin-top:0}
.control-card .stats{margin-top:9px}
.control-card .switch{margin-top:7px;padding:2px 1px}
.control-card .quickhelp{margin-top:10px}
.quickhelp{margin-top:10px;padding-top:9px;border-top:1px solid var(--ios-sep)}
.quickhelp summary,.config-details summary{display:flex;align-items:center;
  justify-content:space-between;gap:10px;list-style:none;cursor:pointer;
  color:#3a3a3c;font-size:11.5px;font-weight:600;outline:none;user-select:none}
.quickhelp summary::-webkit-details-marker,.config-details summary::-webkit-details-marker{display:none}
.quickhelp summary::after,.config-details summary::after{content:"";width:7px;height:7px;
  flex:0 0 7px;border-right:1.5px solid var(--ios-gray);border-bottom:1.5px solid var(--ios-gray);
  transform:rotate(45deg) translateY(-2px);transition:transform .18s}
.quickhelp[open] summary::after,.config-details[open] summary::after{
  transform:rotate(225deg) translate(-2px,-2px)}
.quickhelp .steps{margin-top:10px;padding-top:0;border-top:0}
.quickhelp .note{margin-top:8px}
.vip-card .viprow{margin-top:-1px}
.vip-card .vipdays{font-size:36px}
.vip-card .bar{margin:9px 0 7px}
.vip-card .nums{margin-top:8px}
.vip-card .num input{height:32px}
.logcard{min-width:0;min-height:0;display:flex;flex-direction:column;
  padding:0;overflow:hidden;border-left:1px solid var(--ios-sep);border-radius:0 24px 24px 0}
.loghead{height:42px;flex:0 0 42px;padding:0 16px;display:flex;align-items:center;
  justify-content:space-between;gap:12px;border-bottom:1px solid var(--ios-sep);
  color:#3a3a3c;font-size:11px;font-weight:700;letter-spacing:.07em;text-transform:uppercase}
.log-title{display:flex;align-items:center;gap:8px}
.log-live-dot{width:7px;height:7px;border-radius:50%;background:var(--ios-green);
  box-shadow:0 0 0 4px rgba(52,199,89,.12)}
.log-meta{font-size:10px;font-weight:500;letter-spacing:.15px;text-transform:none;
  color:var(--ios-gray);white-space:nowrap}
.logcard .logbox{flex:1 1 auto;min-height:0;margin:10px 12px 12px;padding:10px 12px;
  border:1px solid rgba(118,118,128,.08);border-radius:16px;
  background:rgba(255,255,255,.30);box-shadow:none;font-size:11.5px;line-height:1.9}

/* 左栏紧凑化：保证在常见窗口高度下不需要内部拖动 */
.control-card .stats{gap:6px;margin-top:8px}
.control-card .stat{padding:8px 9px;border-radius:13px}
.control-card .stat .v{font-size:22px}
.switchgrid{display:grid;grid-template-columns:1fr 1fr;gap:7px;margin-top:7px}
.control-card .switchgrid .switch{margin-top:0;gap:6px;font-size:11.5px}
.quickhelp{margin-top:8px;padding-top:8px}
.quickhelp .steps{margin-top:7px;font-size:10.5px;line-height:1.5}
.quickhelp .steps li{margin-bottom:6px;padding-left:18px}
.quickhelp .steps li::before{width:13px;height:13px;font-size:8px}
.quickhelp .note{margin-top:6px;padding:7px 8px;font-size:9.5px;line-height:1.5}
.vip-card .vipdays{font-size:32px}
.vip-card .bar{margin:7px 0 6px}
.vip-card .vipmeta{font-size:10.5px;gap:9px}
.vip-tip{margin-top:5px;padding:5px 7px;border-radius:9px;font-size:9px;
  line-height:1.35;color:#7a5a2e;background:rgba(255,159,10,.09);
  border:1px solid rgba(255,159,10,.14)}
body.dark .vip-tip{color:#c7a574;background:rgba(255,159,10,.07);
  border-color:rgba(255,159,10,.13)}
.vip-card .nums{gap:6px;margin-top:7px}
.vip-card .num input{height:30px}
.donate-card{padding:9px 11px}
.donate-ico{width:30px;height:30px;flex-basis:30px;border-radius:9px}
.donate-main b{font-size:12px}
.donate-main small{font-size:9.5px}

/* iOS 风格细滚动条：去掉经典上下箭头 */
.rail,.logbox,.sheet{
  scrollbar-width:thin;
  scrollbar-color:rgba(142,142,147,.38) transparent}
.rail::-webkit-scrollbar,.logbox::-webkit-scrollbar,.sheet::-webkit-scrollbar{
  width:7px;height:7px}
.rail::-webkit-scrollbar-track,.logbox::-webkit-scrollbar-track,
.sheet::-webkit-scrollbar-track{background:transparent}
.rail::-webkit-scrollbar-thumb,.logbox::-webkit-scrollbar-thumb,
.sheet::-webkit-scrollbar-thumb{
  border-radius:999px;background:rgba(142,142,147,.36);
  border:1.5px solid transparent;background-clip:padding-box}
.rail::-webkit-scrollbar-thumb:hover,.logbox::-webkit-scrollbar-thumb:hover,
.sheet::-webkit-scrollbar-thumb:hover{background:rgba(142,142,147,.58);
  background-clip:padding-box}
.rail::-webkit-scrollbar-button,.logbox::-webkit-scrollbar-button,
.sheet::-webkit-scrollbar-button{display:none;width:0;height:0}
.rail::-webkit-scrollbar-corner,.logbox::-webkit-scrollbar-corner,
.sheet::-webkit-scrollbar-corner{background:transparent}
body.dark .rail,body.dark .logbox,body.dark .sheet{
  scrollbar-color:rgba(235,235,245,.24) transparent}
body.dark .rail::-webkit-scrollbar-thumb,
body.dark .logbox::-webkit-scrollbar-thumb,
body.dark .sheet::-webkit-scrollbar-thumb{background:rgba(235,235,245,.24);
  background-clip:padding-box}
body.dark .rail::-webkit-scrollbar-thumb:hover,
body.dark .logbox::-webkit-scrollbar-thumb:hover,
body.dark .sheet::-webkit-scrollbar-thumb:hover{background:rgba(235,235,245,.36);
  background-clip:padding-box}

.preview-card{
  display:flex;flex-direction:column;min-width:0;min-height:0;padding:14px;
  overflow:hidden;border-right:1px solid var(--ios-sep);border-radius:24px 0 0 24px}
.preview-title{display:flex;align-items:center;gap:8px}
.preview-title h2{margin:0}
.preview-live-dot{width:7px;height:7px;border-radius:50%;background:#c7c7cc;
  box-shadow:0 0 0 3px rgba(199,199,204,.13);transition:.2s}
.preview-card.is-live .preview-live-dot{background:var(--ios-green);
  box-shadow:0 0 0 4px rgba(52,199,89,.14);animation:pulse 1.4s ease-in-out infinite}
.preview-card .preview{
  position:relative;flex:1 1 auto;min-height:0;margin-top:10px;
  display:grid;place-items:center;isolation:isolate;overflow:hidden;border-radius:26px;
  background:
    radial-gradient(56% 48% at 50% 102%, rgba(0,122,255,.10), transparent 72%),
    radial-gradient(42% 38% at 88% 4%, rgba(191,90,242,.08), transparent 76%),
    linear-gradient(155deg,#f8f9fb 0%,#eceef2 52%,#f4f5f7 100%);
  box-shadow:inset 0 0 0 1px rgba(255,255,255,.92),
    inset 0 -28px 60px rgba(60,60,67,.04),0 10px 24px rgba(30,50,90,.05)}
.preview-card .preview::before{
  content:"";position:absolute;z-index:0;left:50%;bottom:-18%;width:62%;height:34%;
  transform:translateX(-50%);border-radius:50%;background:rgba(0,122,255,.10);
  filter:blur(46px);pointer-events:none}
.preview-card .preview::after{
  content:"";position:absolute;z-index:0;inset:0;pointer-events:none;opacity:.55;
  background-image:linear-gradient(rgba(60,60,67,.035) 1px,transparent 1px),
    linear-gradient(90deg,rgba(60,60,67,.035) 1px,transparent 1px);
  background-size:42px 42px;
  mask-image:linear-gradient(to bottom,transparent,#000 24%,#000 76%,transparent)}
.preview-card .preview img{
  position:absolute;z-index:1;inset:auto;left:50%;top:50%;transform:translate(-50%,-50%);
  width:auto;height:calc(100% - 30px);max-width:calc(100% - 50px);
  object-fit:contain;border-radius:27px;
  box-shadow:0 0 0 6px #f5f6f8,0 0 0 7px rgba(60,60,67,.12),
    0 24px 46px rgba(30,41,59,.18),0 5px 14px rgba(30,41,59,.10)}
.preview-card .preview canvas{
  position:absolute;z-index:1;left:50%;top:50%;transform:translate(-50%,-50%);
  width:auto;height:auto;max-width:calc(100% - 50px);max-height:calc(100% - 30px);
  border-radius:27px;cursor:crosshair;touch-action:none;
  user-select:none;-webkit-user-select:none;
  box-shadow:0 0 0 6px #f5f6f8,0 0 0 7px rgba(60,60,67,.12),
    0 24px 46px rgba(30,41,59,.18),0 5px 14px rgba(30,41,59,.10)}
.preview-card .preview canvas:active{filter:brightness(.97)}
.tapdot{position:absolute;z-index:5;width:26px;height:26px;margin:-13px 0 0 -13px;
  border-radius:50%;border:2px solid rgba(255,255,255,.95);pointer-events:none;
  background:rgba(0,122,255,.55);box-shadow:0 0 0 2px rgba(0,122,255,.35),0 4px 12px rgba(0,0,0,.28);
  opacity:0;transform:scale(.6);transition:opacity .28s,transform .28s}
.tapdot.on{opacity:1;transform:scale(1)}
.tapdot.drag{width:34px;height:34px;margin:-17px 0 0 -17px;
  background:rgba(0,122,255,.30);border-color:rgba(0,122,255,.95);
  transition:opacity .1s,transform .1s,width .1s,height .1s,margin .1s}
.calib{margin:10px 0 0;border-radius:14px;background:rgba(255,255,255,.72);
  border:1px solid rgba(60,60,67,.08);overflow:hidden}
.calib>summary{cursor:pointer;padding:9px 12px;font-size:11.5px;font-weight:600;color:#3a3a3c;
  list-style:none;display:flex;align-items:center;justify-content:space-between}
.calib>summary::-webkit-details-marker{display:none}
.calib>summary::after{content:"展开";font-weight:400;font-size:10.5px;color:#8e8e93}
.calib[open]>summary::after{content:"收起"}
.calib-tip{font-weight:400;font-size:10.5px;color:#8e8e93;margin-left:6px;flex:1;text-align:right}
.calib-list{padding:2px 12px 6px;display:flex;flex-direction:column;gap:6px;max-height:210px;overflow:auto}
.calib-row{display:grid;grid-template-columns:1fr 62px 62px 44px;gap:6px;align-items:center}
.calib-name{font-size:11px;color:#1c1c1e;line-height:1.35;min-width:0}
.calib-name i{display:block;font-style:normal;font-size:9.5px;color:#8e8e93;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.calib-row input{height:26px;padding:0 6px;font-size:11px;border-radius:8px;text-align:center;
  border:1px solid rgba(60,60,67,.14);background:#fff;color:#1c1c1e;min-width:0}
.calib-row input:focus{outline:none;border-color:#0a84ff;box-shadow:0 0 0 3px rgba(10,132,255,.14)}
.calib-pick{height:26px;font-size:10.5px;border-radius:8px;cursor:pointer;border:0;
  background:rgba(10,132,255,.12);color:#0a84ff;font-weight:600}
.calib-pick:hover{background:rgba(10,132,255,.2)}
.calib-actions{display:grid;grid-template-columns:1fr 1fr;gap:7px;padding:0 12px 11px}
.calib-actions .btn.mini{height:30px;font-size:11px}
body.dark .calib{background:rgba(28,28,30,.72);border-color:rgba(255,255,255,.08)}
body.dark .calib>summary{color:#f2f2f7}
body.dark .calib-name{color:#f2f2f7}
body.dark .calib-row input{background:rgba(44,44,46,.9);border-color:rgba(255,255,255,.12);color:#f2f2f7}
.preview-card .preview .badge{z-index:3}
.preview-card .preview .empty{z-index:2;position:relative;max-width:280px;padding:18px}
.preview-tools{display:flex;align-items:center;gap:7px}
.lat-chip{font-size:10.5px;font-weight:600;color:#0a7d33;background:rgba(52,199,89,.14);
  padding:3px 8px;border-radius:8px;font-variant-numeric:tabular-nums;white-space:nowrap}
.lat-chip.warn{color:#9a6400;background:rgba(255,159,10,.16)}
.lat-chip.bad{color:#b3261e;background:rgba(255,69,58,.16)}
.tapinfo{min-height:0;font-size:10.5px;color:#8e8e93;text-align:center;margin-top:3px}
body.dark .lat-chip{color:#30d158;background:rgba(48,209,88,.16)}
body.dark .lat-chip.warn{color:#ffd60a;background:rgba(255,214,10,.14)}
body.dark .lat-chip.bad{color:#ff6961;background:rgba(255,105,97,.16)}
.preview-card .hint{position:relative;z-index:4;left:auto;bottom:auto;
  margin:8px auto 0;transform:none;padding:3px 9px;border-radius:8px;white-space:nowrap;
  width:max-content;max-width:100%;
  background:rgba(255,255,255,.72);color:#6e6e73;text-align:center;font-size:10px;
  border:1px solid rgba(60,60,67,.06);}
.preview-card.zoomed .preview img{height:calc(100% - 24px);max-width:calc(100% - 26px)}

/* ---- 侧栏：页面按钮 / 点击记录 / 坐标 ---- */
.side-block{margin-top:13px;padding-top:12px;border-top:1px solid rgba(60,60,67,.1)}
.side-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px}
.ocr-head-right{display:flex;align-items:center;gap:7px;flex:0 0 auto}
/* 小号开关：给「页面按钮识别」开/关用 */
.tog.sm{width:34px;height:19px;flex:0 0 34px}
.tog.sm span::after{width:15px;height:15px;top:2px;left:2px}
.tog.sm input:checked + span::after{transform:translateX(15px)}
#ocrBlock.off .ocr-list{opacity:.4;pointer-events:none}
#ocrBlock.off .side-tip{opacity:.55}
.side-head h3{margin:0;font-size:12.5px;font-weight:700;color:#1c1c1e;letter-spacing:.2px}
.side-chip{font-size:10px;padding:2px 7px;border-radius:7px;
  background:rgba(10,132,255,.13);color:#0a84ff;font-weight:600;white-space:nowrap}
.side-chip.soft{background:rgba(60,60,67,.08);color:#6e6e73}
.side-tip{font-size:10px;line-height:1.55;color:#8e8e93;margin-bottom:7px}
.ocr-list{display:flex;flex-direction:column;gap:4px;max-height:230px;overflow:auto;
  padding-right:2px;border-radius:10px}
.ocr-row{display:grid;grid-template-columns:minmax(0,1fr) auto auto;gap:6px;align-items:center;
  padding:5px 7px;border-radius:9px;background:rgba(255,255,255,.66);
  border:1px solid rgba(60,60,67,.07);cursor:pointer;transition:background .15s,border-color .15s}
.ocr-row:hover{background:rgba(10,132,255,.08);border-color:rgba(10,132,255,.22)}
.ocr-text{font-size:11px;color:#1c1c1e;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ocr-xy{font-size:9.5px;color:#8e8e93;font-variant-numeric:tabular-nums}
.ocr-save{height:22px;padding:0 7px;border:0;border-radius:7px;cursor:pointer;font-size:10px;
  background:rgba(52,199,89,.16);color:#0a7d33;font-weight:700}
.ocr-save:hover{background:rgba(52,199,89,.28)}
.ocr-empty{font-size:10.5px;color:#8e8e93;padding:10px 4px;text-align:center}
.click-list .ocr-row{cursor:pointer}
.pt-head{display:none}
.pt-list{display:flex;flex-direction:column;gap:7px;max-height:min(52vh,420px);overflow:auto;
  padding:2px 2px 2px 0}
.pt-row{display:flex;flex-direction:column;gap:6px;padding:8px 9px;border-radius:11px;
  border:1px solid rgba(60,60,67,.1);background:rgba(255,255,255,.72);min-width:0}
.pt-label{display:block;font-size:11.5px;font-weight:700;color:#1c1c1e;line-height:1.35;
  word-break:break-word}
.pt-desc{display:block;font-size:9.5px;color:#8e8e93;line-height:1.4;margin-top:2px;
  word-break:break-word}
.pt-ctrl{display:grid;grid-template-columns:1fr 1fr 46px;gap:6px;align-items:center;min-width:0}
/* 极窄栏（手机 / 拖窄的窗口）：X、Y 各占一半，取点按钮独占一行，怎么窄都不挤 */
@media (max-width:560px){
  .pt-list{gap:6px;max-height:min(56vh,460px)}
  .pt-row{padding:9px 10px;gap:7px}
  .pt-label{font-size:13px;line-height:1.4}
  .pt-desc{font-size:11px;line-height:1.45}
  .pt-ctrl{grid-template-columns:1fr 1fr;gap:7px}
  .pt-ctrl .pt-pick{grid-column:1 / -1;height:30px;font-size:12px}
  .pt-row input{height:30px;font-size:13px}
}
.pt-row input{height:26px;padding:0 4px;font-size:11px;border-radius:7px;text-align:center;
  border:1px solid rgba(60,60,67,.14);background:#fff;color:#1c1c1e;min-width:0;width:100%;
  font-variant-numeric:tabular-nums}
.pt-row input:focus{outline:none;border-color:#0a84ff;box-shadow:0 0 0 3px rgba(10,132,255,.14)}
.pt-pick{height:26px;font-size:10px;border-radius:7px;cursor:pointer;border:0;
  background:rgba(10,132,255,.12);color:#0a84ff;font-weight:700;padding:0 2px}
.pt-pick:hover{background:rgba(10,132,255,.22)}
.pt-pick.del{background:rgba(255,69,58,.13);color:#d70015}
.pt-add{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px;margin-top:8px}
.pt-add input{height:28px;padding:0 8px;font-size:11px;border-radius:8px;
  border:1px solid rgba(60,60,67,.14);background:#fff;color:#1c1c1e;min-width:0}
.pt-add .btn.mini{height:28px;font-size:10.5px;padding:0 9px}
.pt-actions{display:grid;grid-template-columns:1fr 1fr;gap:7px;margin-top:8px}
.pt-actions .btn.mini{height:30px;font-size:11px}
body.dark .side-block{border-top-color:rgba(255,255,255,.1)}
body.dark .side-head h3{color:#f2f2f7}
body.dark .side-chip{background:rgba(10,132,255,.22);color:#6cb2ff}
body.dark .side-chip.soft{background:rgba(255,255,255,.08);color:#aeaeb2}
body.dark .ocr-row{background:rgba(44,44,46,.72);border-color:rgba(255,255,255,.08)}
body.dark .ocr-row:hover{background:rgba(10,132,255,.16);border-color:rgba(10,132,255,.3)}
body.dark .ocr-text{color:#f2f2f7}
body.dark .pt-label{color:#f2f2f7}
body.dark .pt-row{background:rgba(44,44,46,.6);border-color:rgba(255,255,255,.09)}
body.dark .pt-row input,body.dark .pt-add input{background:rgba(44,44,46,.9);
  border-color:rgba(255,255,255,.12);color:#f2f2f7}
body.dark .wifi-block{background:rgba(10,132,255,.10);border-color:rgba(10,132,255,.22)}
body.dark .wifi-head b{color:#f2f2f7}
body.dark .wifi-ip,body.dark .wifi-port{background:rgba(44,44,46,.9);
  border-color:rgba(255,255,255,.12);color:#f2f2f7}
body.dark .wifi-tip{color:#9a9aa2}

.config-panel{padding:14px;overflow-y:auto;overflow-x:hidden;overscroll-behavior:contain}
.config-panel::-webkit-scrollbar{width:5px}
.config-panel::-webkit-scrollbar-thumb{background:rgba(118,118,128,.25);border-radius:99px}
.config-panel .devmeta{max-height:none;margin:0 0 9px;padding:10px 11px;
  white-space:pre-line;font-size:10.5px;line-height:1.62;border-radius:13px}
.config-actions{display:grid;grid-template-columns:1.08fr .92fr;gap:7px;margin:0}
.config-actions .btn.mini{height:35px;font-size:11.5px}
.config-panel .cfmsg{min-height:17px;margin-top:5px;font-size:10.5px}
.config-panel .cfghint{margin-top:2px;font-size:10.5px;line-height:1.55}
.config-panel .cfg{margin-top:10px;padding-top:10px;border-top:1px solid var(--ios-sep)}

body.dark .panel-chip{background:rgba(10,132,255,.18);color:#8ec5ff}
body.dark .panel-chip.soft{background:#2c2c2e;color:var(--ios-gray)}
body.dark .panel-chip.soft b{color:#f2f2f7}
body.dark .panel-chip.run{background:rgba(52,199,89,.18);color:#7ee2a0}
body.dark .quickhelp summary,body.dark .config-details summary,
body.dark .loghead{color:#d1d1d6}
body.dark .logcard .logbox{background:rgba(0,0,0,.18);border-color:rgba(255,255,255,.05)}
body.dark .preview-card .preview{
  background:
    radial-gradient(56% 48% at 50% 102%, rgba(0,122,255,.20), transparent 72%),
    radial-gradient(42% 38% at 88% 4%, rgba(191,90,242,.15), transparent 76%),
    linear-gradient(155deg,#17181d 0%,#090a0e 52%,#101117 100%);
  box-shadow:inset 0 0 0 1px rgba(255,255,255,.06),
    inset 0 -28px 60px rgba(0,0,0,.22),0 12px 30px rgba(0,0,0,.18)}
body.dark .preview-card .preview::before{background:rgba(0,122,255,.18)}
body.dark .preview-card .preview::after{
  opacity:.22;
  background-image:linear-gradient(rgba(255,255,255,.04) 1px,transparent 1px),
    linear-gradient(90deg,rgba(255,255,255,.04) 1px,transparent 1px)}
body.dark .preview-card .preview img{
  box-shadow:0 0 0 6px #1b1c21,0 0 0 7px rgba(255,255,255,.20),
    0 30px 58px rgba(0,0,0,.58),0 6px 18px rgba(0,0,0,.42)}
body.dark .preview-card .hint{background:rgba(0,0,0,.26);color:#a1a1a6;
  border-color:transparent}
body.dark .preview-card.zoomed{background:linear-gradient(145deg,rgba(26,27,32,.97),rgba(8,9,12,.98));
  border-color:rgba(255,255,255,.14);box-shadow:0 40px 100px rgba(0,0,0,.65)}
body.dark .preview-card.zoomed .preview-head h2{color:#d1d1d6}
body.dark .preview-card.zoomed .preview-expand{background:rgba(255,255,255,.14);
  border-color:rgba(255,255,255,.16);color:#fff}
body.dark .preview-card.zoomed .hint{color:#8e8e93}

.donate-card{width:100%;display:flex;flex-direction:column;justify-content:space-between;
  gap:9px;flex:1 1 auto;min-height:132px;padding:13px 14px;
  text-align:left;color:inherit;font:inherit;overflow:hidden;
  border:1px solid rgba(255,149,0,.20);
  background:
    radial-gradient(90% 70% at 100% 0%, rgba(255,184,77,.15), transparent 68%),
    linear-gradient(135deg,rgba(255,250,241,.76),rgba(255,255,255,.44))}
.donate-head{display:flex;align-items:center;gap:10px;min-width:0}
.donate-ico{width:38px;height:38px;flex:0 0 38px;border-radius:12px;display:grid;
  place-items:center;background:linear-gradient(160deg,#ffb340,#ff9500);
  box-shadow:0 6px 15px rgba(255,149,0,.25)}
.donate-ico svg{width:20px;height:20px}
.donate-heading{display:flex;flex-direction:column;min-width:0;line-height:1.25}
.donate-heading b{font-size:15px;color:#7a4300;letter-spacing:.1px}
.donate-heading small{margin-top:3px;font-size:9.5px;color:#9a8061;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.donate-info{display:flex;flex-direction:column;gap:6px;padding-top:9px;
  border-top:1px solid rgba(255,149,0,.14);min-width:0}
.donate-row{display:flex;align-items:baseline;gap:9px;font-size:10.5px;
  line-height:1.45;min-width:0}
.donate-row em{flex:0 0 4.7em;font-style:normal;color:#9b8a74}
.donate-row b{color:#3d2c1b;font-weight:600;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.donate-actions{display:flex;gap:6px;margin-top:auto;min-width:0}
.donate-action{flex:1 1 0;display:inline-flex;align-items:center;justify-content:center;
  gap:5px;height:30px;padding:0 7px;border-radius:9px;min-width:0;
  font:inherit;font-size:10.5px;font-weight:600;letter-spacing:.1px;
  text-decoration:none;white-space:nowrap;cursor:pointer;
  transition:transform .14s,filter .14s,background .14s}
.donate-action svg{width:13px;height:13px;flex:0 0 13px}
.donate-action:hover{filter:brightness(1.05)}
.donate-action:active{transform:scale(.97)}
.donate-support{color:#6b3a00;border:1px solid transparent;
  background:linear-gradient(180deg,#ffd087,#ffb440);
  box-shadow:0 4px 11px rgba(255,149,0,.24)}
.donate-github{color:#4b3824;border:1px solid rgba(120,90,50,.16);
  background:rgba(255,255,255,.62)}
body.dark .donate-card{
  background:
    radial-gradient(90% 70% at 100% 0%, rgba(255,159,10,.10), transparent 68%),
    linear-gradient(135deg,rgba(66,48,24,.56),rgba(38,32,24,.32));
  border-color:rgba(255,159,10,.22)}
body.dark .donate-heading b{color:#ffc46b}
body.dark .donate-heading small{color:#b9a88f}
body.dark .donate-info{border-top-color:rgba(255,159,10,.15)}
body.dark .donate-row em{color:#a2937c}
body.dark .donate-row b{color:#f1e2cc}
body.dark .donate-support{color:#3a2600;border-color:transparent;
  background:linear-gradient(180deg,#ffcb78,#ffab2e);
  box-shadow:0 4px 12px rgba(255,149,0,.20)}
body.dark .donate-github{color:#f1e2cc;border-color:rgba(255,255,255,.13);
  background:rgba(255,255,255,.09)}

.topbrand{min-width:0}
.topbrand-text h1{white-space:nowrap}
.status-read{height:34px;padding:0 16px;border-radius:12px;font-size:12.5px;
  white-space:nowrap;flex:0 0 auto}

@media(max-height:820px) and (min-width:1121px){
  .wrap{padding:10px;gap:9px}
  .topbar{padding:8px 12px}
  .statusbar{padding:7px 11px}
  .rail{gap:7px}
  .rail .card{padding:10px 11px}
  .panel-head{margin-bottom:7px}
  .control-card .btnrow .btn{height:40px}
  .control-card .stats{margin-top:6px;gap:5px}
  .control-card .stat{padding:7px 8px}
  .control-card .stat .v{font-size:20px}
  .control-card .switch{margin-top:3px}
  .quickhelp{margin-top:6px;padding-top:6px}
  .quickhelp summary{font-size:10.5px}
  .quickhelp .steps{font-size:9.8px;line-height:1.42}
  .quickhelp .steps li{margin-bottom:4px}
  .quickhelp .note{font-size:9px;line-height:1.4;padding:6px 7px}
  .vip-card .vipdays{font-size:28px}
  .vip-card .vipmeta{font-size:9.5px;gap:7px}
  .vip-card .num span{font-size:9.5px}
  .vip-card .num input{height:27px}
  .donate-card{padding:10px 11px;min-height:112px;gap:7px}
  .donate-ico{width:34px;height:34px;flex-basis:34px}
  .donate-heading b{font-size:14px}
  .donate-info{padding-top:7px;gap:4px}
  .donate-row{font-size:9.8px}
  .donate-action{height:27px;font-size:9.5px}
}

@media(max-height:900px) and (min-width:1121px){
  .wrap{padding:12px;gap:10px}
  .topbar{padding:8px 14px;border-radius:18px}
  .statusbar{padding:7px 13px;border-radius:16px}
  .rail{gap:8px}
  .rail .card{padding:11px 12px}
  .quickhelp .steps{font-size:10.2px;line-height:1.45}
  .quickhelp .steps li{margin-bottom:5px}
  .quickhelp .note{font-size:9.2px;line-height:1.42;padding:6px 7px}
  .vip-card .vipdays{font-size:30px}
  .vip-card .bar{margin:6px 0 5px}
  .vip-card .vipmeta{font-size:10px;gap:8px}
  .vip-card .nums{margin-top:6px}
  .vip-card .num input{height:29px}
  .donate-card{min-height:126px;padding:11px 12px;gap:7px}
  .donate-ico{width:32px;height:32px;flex-basis:32px;border-radius:10px}
  .donate-heading b{font-size:14.5px}
  .donate-actions{gap:5px}
  .donate-action{height:28px;font-size:10px}
}

@media(max-height:720px) and (min-width:1121px){
  .wrap{padding:8px;gap:7px}
  .topbar{padding:6px 10px;border-radius:18px}
  .statusbar{padding:5px 9px;border-radius:16px}
  .rail{gap:5px}
  .rail .card{padding:8px 10px}
  .panel-head{margin-bottom:5px}
  .quickhelp{margin-top:5px;padding-top:5px}
  .quickhelp .steps{font-size:9.3px;line-height:1.35}
  .quickhelp .steps li{margin-bottom:3px}
  .quickhelp .note{font-size:8.5px;line-height:1.35;padding:5px 6px}
  .vip-card .vipdays{font-size:26px}
  .vip-card .vipmeta{font-size:8.8px;gap:6px}
  .vip-card .nums{margin-top:5px}
  .donate-card{padding:8px 9px;min-height:96px;gap:5px}
  .donate-ico{width:28px;height:28px;flex-basis:28px;border-radius:8px}
  .donate-ico svg{width:15px;height:15px}
  .donate-heading b{font-size:13px}
  .donate-heading small{font-size:8.5px}
  .donate-info{padding-top:5px;gap:3px}
  .donate-row{font-size:9px}
  .donate-actions{gap:5px}
  .donate-action{height:24px;padding:0 5px;border-radius:7px;font-size:8.8px}
  .donate-action svg{width:11px;height:11px;flex-basis:11px}
}

@media(max-width:1280px){
  .wrap{grid-template-columns:minmax(286px,312px) minmax(0,1fr) minmax(270px,292px)}
  .vip-card .vipmeta{gap:8px}
  .config-actions{grid-template-columns:1fr 1fr}
}
@media(max-width:1120px){
  body{overflow:auto}
  .wrap{height:auto;min-height:100%;grid-template-columns:minmax(0,1fr);
    grid-template-areas:"top" "status" "workspace" "rail" "settings"}
  .topbar{flex-wrap:wrap}
  .plat-switch{margin-left:0;order:3;width:100%;justify-content:center}
  .statusbar{order:2}
  .status-text b{max-width:62vw}
  .workspace{min-height:70vh;grid-template-columns:minmax(300px,40%) minmax(0,1fr)}
  .rail{display:grid;grid-template-columns:1fr 1fr;overflow:visible;padding-right:0}
  .pv{max-height:none;overflow:visible}
}
@media(max-width:760px){
  .rail{grid-template-columns:1fr}
  .workspace{grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(52vh,auto) 240px}
  .preview-card{border-right:0;border-bottom:1px solid var(--ios-sep);
    border-radius:24px 24px 0 0}
  .logcard{border-left:0;border-radius:0 0 24px 24px}
  .pv{overflow:visible}
}
@media(max-width:560px){
  .wrap{padding:10px;gap:10px;grid-template-columns:minmax(0,1fr)}
  .topbar{padding:11px 12px;gap:10px;border-radius:20px;min-width:0}
  .topbrand{min-width:0;flex:1}
  .topbrand .logo{width:38px;height:38px;border-radius:12px}
  .topbrand-text h1{font-size:19px}
  .supportbtn{padding:0 11px}
  .themebtn{padding:0 11px}
  .plat-btn{flex:1;justify-content:center}
  .statusbar{min-width:0;gap:8px}
  .status-text b{max-width:100%}
  /* 窄屏下三列数字块改成两列，标签与输入框不再互相挤 */
  .nums{grid-template-columns:1fr 1fr}
  .vipmeta{gap:8px 12px}
  .modal{padding:10px}
  .sheet{padding:20px 16px 16px;border-radius:24px}
  .qr-stage{min-height:244px}
  .qr-img{width:220px;height:220px}
}
/* ================= 视觉美化 ================= */
.wrap{gap:14px}
.card.glass,.statusbar.glass,.topbar.glass,.workspace.glass{
  border-radius:20px;
  box-shadow:0 12px 32px -18px rgba(15,23,42,.28), 0 1px 0 rgba(255,255,255,.06) inset;
  transition:box-shadow .28s ease;
}
.card.glass:hover{box-shadow:0 18px 44px -20px rgba(15,23,42,.34), 0 1px 0 rgba(255,255,255,.06) inset}
.topbrand .logo{width:44px;height:44px;border-radius:14px;overflow:hidden;
  background:linear-gradient(135deg,#22c1a4,#0ea5e9);
  box-shadow:0 8px 20px -10px rgba(14,165,233,.8);
  color:#fff;font-weight:700;font-size:19px;display:grid;place-items:center}
.topbrand .logo span{line-height:1;letter-spacing:0}
.btn{border-radius:14px;font-weight:600;letter-spacing:.4px;
  box-shadow:0 8px 20px -14px rgba(0,0,0,.6);
  transition:transform .16s ease,filter .16s ease,box-shadow .16s ease}
.btn:hover{filter:brightness(1.06);box-shadow:0 10px 26px -14px rgba(0,0,0,.55)}
.btn:active{transform:translateY(1px) scale(.99)}
.btn:disabled{filter:saturate(.5);box-shadow:none}
.stat .v,.vipdays,.vipmeta b{font-variant-numeric:tabular-nums}
.ovbar{height:6px;margin-top:10px;border-radius:99px;overflow:hidden;background:rgba(0,0,0,.07)}
.ovbar i{display:block;height:100%;width:0;border-radius:99px;
  background:linear-gradient(90deg,#34c759,#0ea5e9);transition:width .7s cubic-bezier(.22,1,.36,1)}
.ovtip{margin-top:9px;font-size:11px;line-height:1.6;color:#6e6e73}
body.dark .ovbar{background:rgba(255,255,255,.10)}
body.dark .ovtip{color:#aeaeb2}
.panel-chip.run{background:rgba(52,199,89,.16);color:#1f8a3d;font-weight:600}
body.dark .panel-chip.run{background:rgba(52,199,89,.22);color:#7ee2a0}
::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-thumb{border-radius:99px;background:rgba(0,0,0,.18)}
body.dark ::-webkit-scrollbar-thumb{background:rgba(255,255,255,.16)}
/* ================= 视觉美化结束 ================= */
/* ================= 日志排版 ================= */
.logbox .ln{
  display:grid;grid-template-columns:66px 1fr;align-items:baseline;
  column-gap:10px;padding:3px 8px 3px 10px;border-radius:8px;
  border-left:2px solid transparent;transition:background .15s ease;
}
.logbox .ln:hover{background:rgba(0,0,0,.035)}
.logbox .ln .t{font-size:11px;color:#9a9aa0;font-variant-numeric:tabular-nums;letter-spacing:.2px}
.logbox .ln .m{font-size:12.5px;line-height:1.65;word-break:break-word}
.logbox .ln.ok{border-left-color:#34c759}
.logbox .ln.ok .m{color:#1f7a3c;font-weight:500}
.logbox .ln.warn{border-left-color:#ff9f0a}
.logbox .ln.warn .m{color:#a86500}
.logbox .ln.dim .m{color:#86868b}
.logbox .ln.info .m{color:#3c3c43}
body.dark .logbox .ln:hover{background:rgba(255,255,255,.05)}
body.dark .logbox .ln .t{color:#8e8e93}
body.dark .logbox .ln.ok .m{color:#7ee2a0}
body.dark .logbox .ln.warn .m{color:#ffc46b}
body.dark .logbox .ln.dim .m{color:#98989d}
body.dark .logbox .ln.info .m{color:#e5e5ea}
/* ================= 日志排版结束 ================= */
/* ================= 布局微调 ================= */
@media (max-width:1540px) and (min-width:761px){
  .workspace{grid-template-columns:minmax(292px,38%) minmax(0,1fr)}
}
.logbox{padding:8px 4px 10px}
.logbox .ln{grid-template-columns:54px minmax(0,1fr);column-gap:8px;padding:3px 6px}
.logbox .ln .t{font-size:10.5px;white-space:nowrap}
.logbox .ln .m{font-size:12px;line-height:1.7}
.loghead{padding-bottom:8px;border-bottom:1px solid rgba(0,0,0,.05)}
body.dark .loghead{border-bottom-color:rgba(255,255,255,.08)}
.preview{border-radius:16px;overflow:hidden;background:rgba(0,0,0,.03)}
body.dark .preview{background:rgba(255,255,255,.03)}
/* ================= 布局微调结束 ================= */
/* 参数卡按内容高度 */
/* 右栏撑满整列高度并自己滚动：原来 align-self:start + overflow:visible，
   窗口高度不够时「页面按钮识别 / 点击坐标 / 保存按钮」会被直接裁掉且滚不到 */
aside.config-panel{align-self:stretch;min-height:0;max-height:100%}
/* 极矮窗口（笔记本 768 高、或把窗口压扁）整页兜底可滚，免得内容被裁 */
@media (max-height:680px) and (min-width:1121px){
  html,body{overflow:auto}
  .wrap{height:auto;min-height:100%}
  .rail,.config-panel{max-height:none;overflow:visible}
}
/* 卡片压在背景层之上，避免被 .bg 盖住 */
.card, .workspace, .logcard, .rail, .config-panel{position:relative;z-index:1}
/* 背景层永远垫底 */
.bg{position:fixed;inset:0;z-index:-1;pointer-events:none}
/* 玻璃卡片补一层实底色，避免背景层透出导致看不清 */
.card.glass,.statusbar.glass,.topbar.glass,.workspace.glass,.logcard,.sheet{
  background-color:rgba(255,255,255,.86);
}
body.dark .card.glass,body.dark .statusbar.glass,body.dark .topbar.glass,
body.dark .workspace.glass,body.dark .logcard,body.dark .sheet{
  background-color:rgba(24,24,27,.82);
}
</style>
</head>
<body>
<div class="bg"></div>

<div class="wrap">
  <header class="topbar glass">
    <div class="topbrand">
      <div class="logo" aria-hidden="true"><span>汽</span></div>
      <div class="topbrand-text">
        <h1>汽水音乐自动化<span class="ver" id="appVer" title="页面版本，看不到 v1.6.0 就是缓存了旧页面">v1.6.0</span></h1>
        <div class="sub">Android + iPhone 双平台控制台</div>
      </div>
    </div>
    <div class="plat-switch" id="platSwitch" role="tablist" aria-label="选择设备平台">
      <button class="plat-btn active" data-platform="android" type="button">
        <span class="plat-ico"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M6.6 8.7 5.0 6.3c-.2-.3.2-.7.5-.4l1.9 2.6C8.8 7.8 10.3 7.4 12 7.4s3.2.4 4.6 1.1l1.9-2.6c.3-.3.7.1.5.4l-1.6 2.4c1.5 1.1 2.5 2.7 2.7 4.6H3.9c.2-1.9 1.2-3.5 2.7-4.6Z"/>
          <circle cx="8.8" cy="9.9" r=".95" fill="#fff"/>
          <circle cx="15.2" cy="9.9" r=".95" fill="#fff"/>
          <path d="M7 14.1h10v4.2c0 1-.8 1.8-1.8 1.8H8.8c-1 0-1.8-.8-1.8-1.8v-4.2Z"/>
          <rect x="4.6" y="14.1" width="1.7" height="5.1" rx=".85"/>
          <rect x="17.7" y="14.1" width="1.7" height="5.1" rx=".85"/>
          <rect x="8.4" y="20.1" width="1.7" height="2.2" rx=".85"/>
          <rect x="13.9" y="20.1" width="1.7" height="2.2" rx=".85"/>
        </svg></span>
        <span class="plat-txt"><b>Android</b><small>USB · ADB</small></span>
      </button>
      <button class="plat-btn" data-platform="ios" type="button">
        <span class="plat-ico"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M18.71 19.5c-.83 1.24-1.71 2.45-3.05 2.47-1.34.03-1.77-.79-3.29-.79-1.53 0-2 .77-3.27.82-1.31.05-2.3-1.32-3.14-2.53C4.25 17 2.94 12.45 4.7 9.39c.87-1.52 2.43-2.48 4.12-2.51 1.28-.02 2.5.87 3.29.87.78 0 2.26-1.07 3.81-.91.65.03 2.47.26 3.64 1.98-.09.06-2.17 1.28-2.15 3.81.03 3.02 2.65 4.03 2.68 4.04-.03.07-.42 1.44-1.38 2.83M13 3.5c.73-.83 1.94-1.46 2.94-1.5.13 1.17-.34 2.35-1.04 3.19-.69.85-1.83 1.51-2.95 1.42-.15-1.15.41-2.35 1.05-3.11z"/>
        </svg></span>
        <span class="plat-txt"><b>iPhone</b><small>iOS 17+ · USB</small></span>
      </button>
    </div>
    <button class="themebtn" id="themebtn">切换暗色</button>
  </header>

  <div class="statusbar glass">
    <div class="status-main">
      <span class="dot" id="dot"></span>
      <div class="status-text">
        <b id="devtxt">正在检测设备…</b>
        <small id="devsub">选择平台后读取设备</small>
      </div>
    </div>
    <button class="btn mini status-read" id="heroRead">读取当前设备</button>
  </div>

  <section class="rail">
    <div class="card glass control-card">
      <div class="panel-head">
        <h2>控制中心</h2>
        <span class="panel-chip" id="runState">待机</span>
      </div>
      <div class="btnrow">
        <button class="btn" id="startBtn">开 始</button>
        <button class="btn stop" id="stopBtn" disabled>停 止</button>
      </div>
      <div class="stats">
        <div class="stat"><div class="v" id="clicks">0</div><div class="k">点击次数</div></div>
        <div class="stat"><div class="v b" id="rounds">0</div><div class="k">看完广告</div></div>
      </div>
      <div class="switchgrid">
        <div class="switch">
          <label>广告静音</label>
          <div class="tog"><input type="checkbox" id="mute"><span></span></div>
        </div>
        <div class="switch">
          <label>允许跳过</label>
          <div class="tog"><input type="checkbox" id="skip"><span></span></div>
        </div>
        <div class="switch">
          <label title="优先识别跳过按钮，减少广告播放期间的无效扫描">广告极速</label>
          <div class="tog"><input type="checkbox" id="fastad"><span></span></div>
        </div>
      </div>
      <details class="quickhelp">
        <summary>连接步骤与使用说明</summary>
        <ol class="steps" id="guideSteps"></ol>
        <div class="note" id="guideNote"></div>
      </details>
    </div>

    <div class="card glass vip-card">
      <div class="panel-head">
        <h2>免费听天数</h2>
        <span class="panel-chip soft">停止上限 <b id="vipcap">30</b> 天</span>
      </div>
      <div class="viprow">
        <div class="vipdays" id="vipdays">--</div>
        <div class="vipunit">天 / <b id="vipsrc">读取中</b></div>
      </div>
      <div class="bar"><i id="vipbar"></i></div>
      <div class="vipmeta">
        <span>本次累计 <b id="viptotal">0</b> 条</span>
        <span>按条数估算 <b id="vipest">0</b> 天</span>
        <span>起始 <b id="vipstart">0</b> 天</span>
      </div>
      <div class="vip-tip" id="vipTip">首次使用先读取手机；30 天是停止上限，不是初始天数。</div>
      <div class="nums">
        <div class="num"><span>手动起始</span><input type="number" id="inStart" min="0" max="60" step="1"></div>
        <div class="num"><span>估算比例</span><input type="number" id="inPer" min="1" max="20" step="1"></div>
        <div class="num"><span>自动停止</span><input type="number" id="inCap" min="1" max="365" step="1"></div>
      </div>
    </div>

    <div class="card glass live-card">
      <div class="panel-head">
        <h2>运行概览</h2>
        <span class="panel-chip soft" id="ovChip">待机</span>
      </div>
      <div class="stats stats3">
        <div class="stat"><div class="v" id="ovTime">00:00</div><div class="k">已运行</div></div>
        <div class="stat"><div class="v b" id="ovRate">—</div><div class="k">轮 / 分钟</div></div>
        <div class="stat"><div class="v" id="ovLeft">—</div><div class="k">距上限</div></div>
      </div>
      <div class="ovbar"><i id="ovbar"></i></div>
      <div class="ovtip" id="ovTip">开始后显示实时进度与预估</div>
    </div>

  </section>

  <section class="workspace glass">
    <section class="preview-card" id="previewCard">
      <div class="preview-head">
        <div class="preview-title">
          <span class="preview-live-dot" aria-hidden="true"></span>
          <h2>手机画面</h2>
        </div>
        <div class="preview-tools">
          <span class="lat-chip" id="latChip" title="从手机采集到显示在你屏幕上耗时">— ms</span>
          <button class="preview-expand" id="previewExpand" type="button">全屏预览</button>
        </div>
      </div>
      <div class="preview">
        <span class="badge" id="pbadge">预览</span>
        <div class="empty" id="pempty">等待画面…<br>Android 检查 USB 调试，iPhone 检查 USB 信任</div>
        <img id="pimg" style="display:none" alt="手机画面">
        <canvas id="pcanvas" style="display:none"></canvas>
        <div class="tapdot" id="tapdot"></div>
      </div>
      <div class="hint" id="previewHint">点一下 = 点手机 · 按住不动 ≥0.65 秒 = 长按 · 按住拖动 = 滑动（刷视频/滚列表）</div>
      <div class="tapinfo" id="tapInfo"></div>
    </section>

    <section class="logcard">
      <div class="loghead">
        <div class="log-title"><span class="log-live-dot" aria-hidden="true"></span><span>运行日志</span></div>
        <span class="log-meta">实时同步</span>
      </div>
      <div class="logbox" id="logbox"></div>
    </section>
  </section>

  <aside class="card glass pv config-panel">
    <div class="panel-head">
      <h2>设备与参数</h2>
      <span class="panel-chip" id="cfgPlatformLabel">Android</span>
    </div>
    <select id="cfPlatform" class="sr-only" aria-hidden="true">
      <option value="android">Android（ADB）</option>
      <option value="ios">iPhone（iOS 27+ 免签 / 17–26 WDA）</option>
    </select>
    <div class="devmeta" id="devmeta">未读取设备信息</div>
    <div class="cfgbtns config-actions">
      <button class="btn mini" id="cfRead">读取当前手机</button>
      <button class="btn mini ghost" id="cfSave">保存参数</button>
    </div>
    <div class="cfmsg" id="cfmsg"></div>
    <div class="cfghint" id="cfgHint">Android：插 USB → 点「读取 Android 手机」→「保存参数」。</div>

    <div class="wifi-block" id="wifiBlock">
      <div class="wifi-head">
        <b>无线调试（同一 Wi-Fi）</b>
        <span class="wifi-chip" id="wifiChip">未连接</span>
      </div>
      <div class="wifi-row">
        <input class="wifi-ip" id="wifiIp" type="text" inputmode="decimal"
               placeholder="手机 IP，如 192.168.1.106" autocomplete="off">
        <input class="wifi-port" id="wifiPort" type="number" min="1" max="65535" value="5555">
      </div>
      <div class="wifi-btns">
        <button class="btn mini" id="wifiStart" type="button">USB 开无线</button>
        <button class="btn mini ghost" id="wifiConnect" type="button">连接</button>
        <button class="btn mini ghost" id="wifiDrop" type="button">断开</button>
      </div>
      <p class="wifi-tip" id="wifiMsg">
        先用 USB 连一次 →「USB 开无线」→ 拔线后点「连接」。手机和电脑要在同一个 Wi-Fi。
      </p>
    </div>

    <div class="wda-card" id="wdaCard" role="button" tabindex="0"
      aria-label="打开旧版 iPhone 兼容配置">
      <div class="wda-card-head">
        <span class="wda-apple" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="currentColor">
            <path d="M18.71 19.5c-.83 1.24-1.71 2.45-3.05 2.47-1.34.03-1.77-.79-3.29-.79-1.53 0-2 .77-3.27.82-1.31.05-2.3-1.32-3.14-2.53C4.25 17 2.94 12.45 4.7 9.39c.87-1.52 2.43-2.48 4.12-2.51 1.28-.02 2.5.87 3.29.87.78 0 2.26-1.07 3.81-.91.65.03 2.47.26 3.64 1.98-.09.06-2.17 1.28-2.15 3.81.03 3.02 2.65 4.03 2.68 4.04-.03.07-.42 1.44-1.38 2.83M13 3.5c.73-.83 1.94-1.46 2.94-1.5.13 1.17-.34 2.35-1.04 3.19-.69.85-1.83 1.51-2.95 1.42-.15-1.15.41-2.35 1.05-3.11z"/>
          </svg>
        </span>
        <span class="wda-card-title">
          <b id="wdaCardTitle">检查 iPhone 兼容模式</b>
          <small id="wdaCardSub">连接并读取 iPhone 后自动判断</small>
        </span>
        <span class="wda-chip" id="wdaCardChip">检查中</span>
      </div>
      <p class="wda-card-copy" id="wdaCardCopy">
        iOS 27 及以上免签直连；iOS 17–26 可在这里一键安装并启动 WDA。
      </p>
      <button class="wda-card-btn" id="wdaCardBtn" type="button">打开兼容配置</button>
    </div>

    <div class="cfg">
      <div class="cfgrow"><span>机型</span><input id="cfName" placeholder="如 HONOR TFY-AN00"></div>
      <div class="cfg2">
        <div class="cfgrow"><span>宽</span><input id="cfW" type="number" min="320" max="4000"></div>
        <div class="cfgrow"><span>高</span><input id="cfH" type="number" min="480" max="6000"></div>
      </div>
      <div class="cfgrow"><span>OCR宽</span><input id="cfOcr" type="number" min="360" max="1600"></div>
      <div class="cfgrow androidrow"><span>序列号</span><input id="cfSn" placeholder="留空=唯一设备"></div>
      <div class="cfgrow androidrow"><span>ADB</span><input id="cfAdb" placeholder="platform-tools\adb.exe"></div>
      <div class="cfgrow iosrow"><span>WDA 地址</span><input id="cfWda" placeholder="自动使用 http://127.0.0.1:8100"></div>
      <div class="cfgrow iosrow"><span>Bundle</span><input id="cfBundle" placeholder="com.soda.music"></div>
    </div>

    <div class="side-block" id="ocrBlock">
      <div class="side-head">
        <h3>页面按钮识别</h3>
        <div class="ocr-head-right">
          <span class="side-chip" id="ocrChip">等待画面</span>
          <label class="tog sm" title="关掉后不再截图跑 OCR：省 CPU，点画面也更跟手">
            <input type="checkbox" id="ocrOn" checked><span></span>
          </label>
        </div>
      </div>
      <div class="side-tip">每 0.6 秒识别一次当前页面，点任意一行就直接点手机；「存」把它记成坐标点。</div>
      <div class="ocr-list" id="ocrList"></div>
    </div>

    <div class="side-block">
      <div class="side-head">
        <h3>点击记录</h3>
        <span class="side-chip soft" id="clickChip">0 次</span>
      </div>
      <div class="ocr-list click-list" id="clickList"></div>
    </div>

    <div class="side-block">
      <div class="side-head">
        <h3>点击坐标</h3>
        <span class="side-chip soft" id="pointChip">全部默认</span>
      </div>
      <div class="side-tip">单位是手机像素，点「取点」用最近一次点击的坐标填进去。</div>
      <div class="pt-head"><span>事件 / 点位</span><span>X</span><span>Y</span><span></span></div>
      <div class="pt-list" id="ptList"></div>
      <div class="pt-add">
        <input id="ptAddName" placeholder="新增点位名称" maxlength="24">
        <button class="btn mini ghost" id="ptAddBtn" type="button">记下当前位置</button>
      </div>
      <div class="pt-actions">
        <button class="btn mini" id="ptSave" type="button">保存坐标</button>
        <button class="btn mini ghost" id="ptReset" type="button">恢复默认</button>
      </div>
    </div>
  </aside>
</div>

<div class="modal" id="wdaModal" role="dialog" aria-modal="true" aria-labelledby="wdaTitle">
  <div class="sheet wda-sheet">
    <button class="sheet-close" id="wdaClose" type="button" aria-label="关闭">✕</button>
    <div class="wda-hero">
      <span class="wda-apple" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="currentColor">
          <path d="M18.71 19.5c-.83 1.24-1.71 2.45-3.05 2.47-1.34.03-1.77-.79-3.29-.79-1.53 0-2 .77-3.27.82-1.31.05-2.3-1.32-3.14-2.53C4.25 17 2.94 12.45 4.7 9.39c.87-1.52 2.43-2.48 4.12-2.51 1.28-.02 2.5.87 3.29.87.78 0 2.26-1.07 3.81-.91.65.03 2.47.26 3.64 1.98-.09.06-2.17 1.28-2.15 3.81.03 3.02 2.65 4.03 2.68 4.04-.03.07-.42 1.44-1.38 2.83M13 3.5c.73-.83 1.94-1.46 2.94-1.5.13 1.17-.34 2.35-1.04 3.19-.69.85-1.83 1.51-2.95 1.42-.15-1.15.41-2.35 1.05-3.11z"/>
        </svg>
      </span>
      <div>
        <h3 id="wdaTitle">旧版 iPhone 兼容配置</h3>
        <p>适用 iOS 17.0–26.x。向导会自动准备工具、签名安装并启动 WDA。</p>
      </div>
    </div>

    <div class="wda-warning">
      <span>ⓘ</span>
      <div>免费 Apple ID 签名通常只有 <b>约 7 天有效期</b>，这不是永久免签。
        到期后回到这里点「安装 / 续签 WDA」即可；iOS 27 及以上无需此步骤。</div>
    </div>

    <ol class="wda-steps">
      <li>打开登录入口，在 Impactor 窗口登录 Apple ID</li>
      <li>回到这里点「安装 / 续签 WDA」并等待完成</li>
      <li>点「启动 WDA」，看到已就绪后返回开始任务</li>
    </ol>

    <div class="wda-status">
      <div class="item"><div class="k">iPhone 系统</div><div class="v" id="wdaVersion">--</div></div>
      <div class="item"><div class="k">Apple ID</div><div class="v" id="wdaAccount">未登录</div></div>
      <div class="item"><div class="k">WDA 安装</div><div class="v" id="wdaInstalled">未安装</div></div>
      <div class="item"><div class="k">WDA 运行</div><div class="v" id="wdaRunning">未启动</div></div>
      <div class="item"><div class="k">签名剩余</div><div class="v" id="wdaDays">--</div></div>
      <div class="item"><div class="k">当前步骤</div><div class="v" id="wdaStep">等待检查</div></div>
    </div>

    <div class="wda-progress" id="wdaProgress"><i id="wdaProgressBar"></i></div>

    <div class="wda-actions">
      <button class="btn primary" id="wdaInstall" type="button">安装 / 续签 WDA</button>
      <button class="btn ghost" id="wdaLogin" type="button">打开 Apple ID 登录入口</button>
      <button class="btn ghost" id="wdaStart" type="button">启动 WDA</button>
      <button class="btn ghost" id="wdaCheck" type="button">检查状态</button>
      <button class="btn ghost" id="wdaStop" type="button">停止 WDA</button>
    </div>

    <div class="wda-log" id="wdaLog"></div>
    <div class="wda-foot">
      <small>密码只在 Impactor 窗口输入，本程序不读取、不保存 Apple ID 密码。</small>
      <button class="wda-logout" id="wdaLogout" type="button">清除本机登录</button>
    </div>
  </div>
</div>

<script>
let since = 0;
let currentPlatform = 'android';
let statusBusy = false;
let lastRunning = null;
let manualStopPending = false;
let wdaStatus = {};
let wdaFetchBusy = false;
let wdaFetchTs = 0;
let wdaRequestBusy = false;
let wdaLogSince = 0;
let wdaLogBusy = false;
let wdaPromptShown = false;
const wdaCard = document.getElementById('wdaCard');
const wdaModal = document.getElementById('wdaModal');
const wdaLog = document.getElementById('wdaLog');

async function j(url, opt){
  let r;
  try{
    r = await fetch(url, opt);
  }catch(e){
    throw new Error('控制台连接已断开：请保持黑色启动窗口打开，再刷新本页或重新运行一键启动');
  }
  let data = null;
  try{ data = await r.json(); }catch(e){}
  if(!r.ok) throw new Error((data && data.error) || ('HTTP ' + r.status));
  return data;
}

async function refresh(){
  if(statusBusy) return;
  statusBusy = true;
  try{
    const s = await j('/api/status');
    const wasRunning = lastRunning;
    lastRunning = !!s.running;
    document.getElementById('dot').className = 'dot ' + (s.running ? 'run' : (s.device.connected ? 'on' : ''));
    const devtxt = document.getElementById('devtxt');
    const devsub = document.getElementById('devsub');
    if(s.device.connected){
      devtxt.textContent = (s.device.name || s.device.model) + '  ' + s.device.w + '×' + s.device.h;
      if(s.device.w && s.device.h && (s.device.w !== devW || s.device.h !== devH)){
        devW = s.device.w; devH = s.device.h; renderPoints();
      }
      devsub.textContent = s.device.platform === 'ios'
        ? ('iPhone · iOS ' + (s.device.ios || '?')
           + ' · ' + (s.device.driver || (s.device.ready ? 'USB 直连' : 'USB'))
           + (s.device.ready || s.device.needs_wda ? '' : ' · 点开始自动准备'))
        : 'Android ' + (s.device.android || '') + ' · ADB';
    }else if(s.device.state === 'unauthorized'){
      devtxt.textContent = '设备未授权';
      devsub.textContent = '请在手机上点「允许 USB 调试」';
    }else if(s.device.state === 'offline'){
      devtxt.textContent = '设备离线';
      devsub.textContent = '请重新插拔数据线';
    }else{
      devtxt.textContent = '未连接设备';
      devsub.textContent = s.device.error || '连接设备后点「读取当前设备」';
    }
    devtxt.title = s.device.error || '';
    devsub.title = s.device.error || '';
    document.getElementById('clicks').textContent = s.clicks;
    document.getElementById('rounds').textContent = s.rounds;
    const startBtn = document.getElementById('startBtn');
    startBtn.disabled = !!s.running;
    startBtn.title = s.device.platform === 'ios' && s.device.needs_wda
      ? '点开始后会自动打开 iOS 17–26 兼容向导'
      : '';
    document.getElementById('stopBtn').disabled = !s.running;
    // 画面徽标由播放器自己维护（连接中/实时/解码失败），这里别抢
    if(!liveOn){
      document.getElementById('pbadge').textContent = s.running ? '运行中' : '预览';
    }
    document.getElementById('pbadge').className = 'badge' + (s.running ? ' live' : '');
    const runState = document.getElementById('runState');
    runState.textContent = s.running ? '运行中' : (s.device.connected ? '已连接' : '待机');
    runState.className = 'panel-chip' + (s.running ? ' run' : ' soft');
    document.getElementById('previewCard').classList.toggle('is-live', !!s.running);
    document.getElementById('mute').checked = s.settings.mute;
    document.getElementById('skip').checked = s.settings.skip;
    document.getElementById('fastad').checked = s.settings.fast_ad;
    if(typeof s.settings.page_ocr === 'boolean' && s.settings.page_ocr !== ocrOn){
      applyOcrSwitch(s.settings.page_ocr, true);
    }

    const v = s.vip;
    window.__QS_STATUS = s;
    if(wasRunning === true && !s.running){
      if(manualStopPending){
        manualStopPending = false;
      }else if(v.cap > 0 && v.real_days >= v.cap){
        cfgMsg('免费听天数已达上限 ' + v.cap + ' 天，本次已自动停止', 'warn');
      }
    }
    const hasReading = v.real_days >= 0;
    const hasFallback = hasReading || v.total > 0 || v.start_days > 0;
    document.getElementById('vipdays').textContent = hasFallback ? v.days : '--';
    document.getElementById('vipcap').textContent = v.cap;
    document.getElementById('viptotal').textContent = v.total;
    document.getElementById('vipest').textContent = v.estimate;
    document.getElementById('vipstart').textContent = v.start_days;
    document.getElementById('vipsrc').textContent = hasReading ? '手机实测'
      : (v.total > 0 ? '估算' : '待读取');
    document.getElementById('vipTip').style.display = hasReading ? 'none' : 'block';
    document.getElementById('vipbar').style.width =
      (hasFallback ? Math.min(100, v.days / v.cap * 100) : 0) + '%';
    if(document.activeElement !== document.getElementById('inStart'))
      document.getElementById('inStart').value = v.start_days;
    if(document.activeElement !== document.getElementById('inPer'))
      document.getElementById('inPer').value = v.per;
    if(document.activeElement !== document.getElementById('inCap'))
      document.getElementById('inCap').value = v.cap;
    if(s.wda) renderWdaCard(s.wda);
    if(s.wda_prompt && !wdaPromptShown){
      wdaPromptShown = true;
      openWda();
    }else if(!s.wda_prompt){
      wdaPromptShown = false;
    }
    if(currentPlatform === 'ios' && Date.now() - wdaFetchTs > 4500) refreshWda();
  }catch(e){}finally{ statusBusy = false; }
}

async function pullLog(){
  try{
    const d = await j('/api/log?since=' + since);
    if(d.items && d.items.length){
      const box = document.getElementById('logbox');
      const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
      for(const it of d.items){
        const div = document.createElement('div');
        div.className = 'ln ' + it[1];
        div.innerHTML = '<span class="t">' + it[0] + '</span><span class="m"></span>';
        div.querySelector('.m').textContent = it[2];
        box.appendChild(div);
      }
      while(box.childElementCount > 400) box.removeChild(box.firstChild);
      if(stick) box.scrollTop = box.scrollHeight;
    }
    since = d.total;
  }catch(e){}
}

let frameBusy = false;
async function pullFrame(){
  if(frameBusy || liveOn) return;
  if(!document.getElementById('devtxt').textContent.includes('×')) return;
  frameBusy = true;
  const img = document.getElementById('pimg');
  const probe = new Image();
  probe.onload = () => { img.src = probe.src; img.style.display='block';
                         document.getElementById('pempty').style.display='none'; frameBusy=false; };
  probe.onerror = () => { frameBusy = false; };
  probe.src = '/api/frame?t=' + Date.now();
}

/* ---------------- 实时视频（WebCodecs） ---------------- */
const pcanvas = document.getElementById('pcanvas');
const pctx = pcanvas.getContext('2d', {alpha:false, desynchronized:true});
const tapdot = document.getElementById('tapdot');
let liveOn = false, vdec = null, liveCfg = false, liveLastPts = 0;
let liveFrames = 0, livePackets = 0, liveErrors = 0, liveCodec = '';
let lastTap = null;
let devW = 1200, devH = 2608;          // 手机真实分辨率，点击坐标按这个算
let liveLat = 0, latShown = 0;

function u8concat(a, b){
  const out = new Uint8Array(a.length + b.length);
  out.set(a, 0); out.set(b, a.length);
  return out;
}

function esc(s){
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

/* 服务端已经转成 4 字节长度前缀，浏览器只负责喂解码器 */
function drawVideoFrame(f){
  const fw = f.displayWidth, fh = f.displayHeight;
  if(pcanvas.width !== fw || pcanvas.height !== fh){
    pcanvas.width = fw;
    pcanvas.height = fh;
  }
  try{ pctx.drawImage(f, 0, 0, fw, fh); }catch(e){
    setBadge('绘制失败');
    return;
  }
  liveFrames++;
  if(pcanvas.style.display !== 'block'){
    pcanvas.style.display = 'block';
    document.getElementById('pempty').style.display = 'none';
    document.getElementById('pimg').style.display = 'none';
  }
  // 帧里带的 pts 是采集时刻的 epoch 毫秒，减一下就是端到端延迟
  const pts = Math.round(f.timestamp / 1000) >>> 0;
  if(pts){
    const lat = ((Date.now() & 0xFFFFFFFF) - pts) >>> 0;
    if(lat < 5000) liveLat = liveLat ? liveLat * 0.82 + lat * 0.18 : lat;
  }
  if(liveFrames === 1) setBadge('实时 ' + fw + '×' + fh);
}

function paintLatency(){
  const el = document.getElementById('latChip');
  if(!liveFrames || !liveLat){ el.textContent = '— ms'; el.className = 'lat-chip'; return; }
  const ms = Math.round(liveLat);
  el.textContent = ms + ' ms';
  el.className = 'lat-chip' + (ms > 700 ? ' bad' : (ms > 350 ? ' warn' : ''));
  latShown = ms;
}
setInterval(paintLatency, 500);

function setBadge(text){
  document.getElementById('pbadge').textContent = text;
}

function handleLivePacket(type, pts, data){
  if(!vdec) return;
  livePackets++;

  if(type === 1){                              // avcC 参数集
    if(!data || data.length < 7) return;
    const hex = n => n.toString(16).toUpperCase().padStart(2, '0');
    const codec = 'avc1.' + hex(data[1]) + hex(data[2]) + hex(data[3]);
    if(liveCfg && codec === liveCodec) return;
    try{
      vdec.configure({codec: codec, description: data, optimizeForLatency: true});
      liveCfg = true;
      liveCodec = codec;
    }catch(e){
      setBadge('解码不支持 ' + codec);
      console.warn('解码器配置失败', codec, e);
    }
    return;
  }

  if(!liveCfg) return;                         // 参数集还没到，先丢
  const ts = Math.max(liveLastPts + 1, (pts >>> 0) * 1000);
  liveLastPts = ts;
  try{
    vdec.decode(new EncodedVideoChunk({
      type: type === 2 ? 'key' : 'delta', timestamp: ts, data: data
    }));
  }catch(e){
    liveErrors++;
    if(liveErrors === 1) console.warn('解码丢帧', e);
    if(liveErrors > 30) setBadge('解码失败');
  }
}

async function startLive(){
  if(!window.VideoDecoder || !window.fetch || liveOn) return;
  liveOn = true;
  liveCfg = false; liveLastPts = 0; liveErrors = 0;
  liveFrames = 0; livePackets = 0; liveCodec = ''; liveLat = 0;
  setBadge('连接中');
  vdec = new VideoDecoder({
    output: f => { drawVideoFrame(f); f.close(); },
    error: e => { setBadge('解码器异常'); console.warn('解码异常', e); }
  });
  try{
    const resp = await fetch('/api/live', {cache: 'no-store'});
    if(!resp.ok || !resp.body) throw new Error('HTTP ' + resp.status);
    const reader = resp.body.getReader();
    let buf = new Uint8Array(0);
    while(liveOn){
      const {value, done} = await reader.read();
      if(done) break;
      buf = u8concat(buf, value);
      while(buf.length >= 9){
        const type = buf[0];
        const pts = ((buf[1]<<24) | (buf[2]<<16) | (buf[3]<<8) | buf[4]) >>> 0;
        const size = ((buf[5]<<24) | (buf[6]<<16) | (buf[7]<<8) | buf[8]) >>> 0;
        if(size > 8 * 1024 * 1024){ buf = new Uint8Array(0); break; }
        if(buf.length < 9 + size) break;
        handleLivePacket(type, pts, buf.slice(9, 9 + size));
        buf = buf.slice(9 + size);
      }
    }
  }catch(e){
    console.warn('实时流断开', e);
  }finally{
    liveOn = false;
    try{ if(vdec && vdec.state !== 'closed') vdec.close(); }catch(e){}
    vdec = null;
    if(liveFrames === 0) setBadge(liveCodec ? '解码无输出' : '预览');
    setTimeout(() => { if(!liveOn) startLive(); }, 1500);
  }
}

/* 画面 / 列表点击 → 手机真实点击 */
async function tapAt(x, y, hold){
  const info = document.getElementById('tapInfo');
  try{
    const r = await fetch('/api/tap', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({x: x, y: y, hold: hold || 0})
    });
    const d = await r.json();
    if(!d.ok){
      cfgMsg('点击没送达：' + (d.error || '未知原因'), 'error');
      if(info) info.textContent = '点击失败：' + (d.error || '未知原因');
    }else if(info){
      info.textContent = (hold >= 300 ? '已长按 (' : '已点 (') + x + ', ' + y + ')';
    }
    return d;
  }catch(e){
    cfgMsg('点击没送达：' + (e.message || e), 'error');
    if(info) info.textContent = '点击失败：' + (e.message || e);
  }
}

/* 拖拽 → 手机滑动（上下刷视频、滚列表、切页） */
async function swipeAt(x1, y1, x2, y2, duration){
  const info = document.getElementById('tapInfo');
  if(info) info.textContent = '滑动中 (' + x1 + ',' + y1 + ') → (' + x2 + ',' + y2 + ')';
  try{
    const r = await fetch('/api/swipe', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({x1: x1, y1: y1, x2: x2, y2: y2, duration: duration})
    });
    const d = await r.json();
    if(!d.ok){
      cfgMsg('滑动没送达：' + (d.error || '未知原因'), 'error');
      if(info) info.textContent = '滑动失败：' + (d.error || '未知原因');
    }else if(info){
      info.textContent = '已滑动 (' + x1 + ',' + y1 + ') → (' + x2 + ',' + y2 + ')';
    }
    return d;
  }catch(e){
    cfgMsg('滑动没送达：' + (e.message || e), 'error');
    if(info) info.textContent = '滑动失败：' + (e.message || e);
  }
}

function flashTap(clientX, clientY, ratioX, ratioY){
  const box = pcanvas.parentElement.getBoundingClientRect();
  tapdot.style.left = (clientX - box.left) + 'px';
  tapdot.style.top = (clientY - box.top) + 'px';
  tapdot.classList.add('on');
  clearTimeout(flashTap.t);
  flashTap.t = setTimeout(() => tapdot.classList.remove('on'), 340);
  lastTap = {x: ratioX, y: ratioY};
}

/* 按住拖动时圆点跟随（滑动轨迹的可视反馈） */
function trailTo(clientX, clientY){
  const box = pcanvas.parentElement.getBoundingClientRect();
  tapdot.style.left = (clientX - box.left) + 'px';
  tapdot.style.top = (clientY - box.top) + 'px';
  tapdot.classList.add('on', 'drag');
  clearTimeout(flashTap.t);
}
function trailOff(){ tapdot.classList.remove('drag'); }

/* 鼠标/触屏统一按指针事件处理：
   - 按下后位移 < 9px 且很快抬手 → 点击
   - 按住 > 650ms 不动           → 长按（input swipe 原地停留）
   - 拖动                         → 滑动（时长取实际拖动耗时） */
let pdrag = null;
const DRAG_PX = 9;

function canvasRatio(ev){
  const r = pcanvas.getBoundingClientRect();
  if(!r.width || !r.height) return null;
  return {r: r, rx: (ev.clientX - r.left) / r.width, ry: (ev.clientY - r.top) / r.height};
}

pcanvas.addEventListener('pointerdown', ev => {
  const c = canvasRatio(ev);
  if(!c) return;
  if(ev.pointerType === 'mouse' && ev.button !== 0) return;
  pdrag = {sx: ev.clientX, sy: ev.clientY, rx0: c.rx, ry0: c.ry,
           t0: Date.now(), moved: false, id: ev.pointerId};
  try { pcanvas.setPointerCapture(ev.pointerId); } catch(e) {}
  trailTo(ev.clientX, ev.clientY);
});

pcanvas.addEventListener('pointermove', ev => {
  if(!pdrag) return;
  if(Math.hypot(ev.clientX - pdrag.sx, ev.clientY - pdrag.sy) > DRAG_PX) pdrag.moved = true;
  if(pdrag.moved) trailTo(ev.clientX, ev.clientY);
});

pcanvas.addEventListener('pointerup', ev => {
  if(!pdrag) return;
  const d = pdrag; pdrag = null;
  trailOff();
  const c = canvasRatio(ev);
  if(!c) return;
  const dt = Date.now() - d.t0;
  const rx1 = c.rx, ry1 = c.ry;
  const x1 = Math.round(d.rx0 * devW), y1 = Math.round(d.ry0 * devH);
  const x2 = Math.round(rx1 * devW), y2 = Math.round(ry1 * devH);
  flashTap(ev.clientX, ev.clientY, rx1, ry1);
  if(d.moved){
    // 手机端 input swipe 用真实拖动耗时，手感才跟手；
    // 太短会被当成点击，太长（慢拖）会被 clamp，避免一次滑动卡住 1 秒以上
    swipeAt(x1, y1, x2, y2, Math.max(120, Math.min(900, dt)));
  }else if(dt >= 650){
    tapAt(x2, y2, dt);
  }else{
    tapAt(x2, y2, 0);
  }
});

pcanvas.addEventListener('pointercancel', () => {
  if(pdrag){ pdrag = null; trailOff(); }
});

/* ---------------- 页面按钮识别 ---------------- */
var ocrSeq = -1, ocrBusy = false, ocrOn = true;

function applyOcrSwitch(on, quiet){
  ocrOn = !!on;
  const box = document.getElementById('ocrBlock');
  const chip = document.getElementById('ocrChip');
  const tog = document.getElementById('ocrOn');
  if(tog) tog.checked = ocrOn;
  if(box) box.classList.toggle('off', !ocrOn);
  if(!ocrOn){
    if(chip) chip.textContent = '已关闭';
    const list = document.getElementById('ocrList');
    if(list) list.innerHTML = '<div class="ocr-empty">已关闭 · 打开右上角开关继续识别</div>';
  }else if(!quiet && chip){
    chip.textContent = '等待画面';
  }
}

document.getElementById('ocrOn').addEventListener('change', async ev => {
  const want = ev.target.checked;
  applyOcrSwitch(want, true);
  try{
    const r = await fetch('/api/page_ocr', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({on: want})
    });
    const d = await r.json();
    applyOcrSwitch(!!d.on);
    if(!d.on) ocrSeq = -1;
  }catch(e){
    applyOcrSwitch(!want, true);
    alert('开关没送达：' + (e.message || e));
  }
});

async function pullOcr(){
  if(!ocrOn) return;
  if(ocrBusy) return;
  ocrBusy = true;
  try{
    const d = await (await fetch('/api/ocr', {cache: 'no-store'})).json();
    // 服务端也关了：同步 UI，别让面板显示过期内容
    if(d.on === false){
      if(ocrOn) applyOcrSwitch(false, true);
      return;
    }
    if(!ocrOn) applyOcrSwitch(true, true);
    const chip = document.getElementById('ocrChip');
    if(d.seq === ocrSeq){ ocrBusy = false; return; }
    ocrSeq = d.seq;
    if(!d.items || !d.items.length){
      chip.textContent = d.age != null && d.age > 3 ? '识别停滞' : '未识别到文字';
      document.getElementById('ocrList').innerHTML =
        '<div class="ocr-empty">' + (d.error ? esc(d.error) : '当前页面没有识别到按钮文字') + '</div>';
      return;
    }
    // 跑任务时也照常刷列表（否则一边跑一边看面板会整段冻住）
    chip.textContent = (d.running ? '任务中 · ' : '') + d.items.length + ' 个 · ' + (d.ms || 0) + 'ms';
    renderOcr(d.items);
  }catch(e){}finally{ ocrBusy = false; }
}

function renderOcr(items){
  const box = document.getElementById('ocrList');
  const frag = document.createDocumentFragment();
  // 同一段文字只留一个，避免整屏重复
  const seen = new Set();
  let shown = 0;
  for(const it of items){
    const text = (it.text || '').trim();
    if(!text || seen.has(text)) continue;
    seen.add(text);
    const row = document.createElement('div');
    row.className = 'ocr-row';
    row.title = text + '  (' + it.x + ', ' + it.y + ')';
    row.innerHTML = '<span class="ocr-text"></span><span class="ocr-xy">' +
                    it.x + ',' + it.y + '</span><button class="ocr-save" type="button">存</button>';
    row.querySelector('.ocr-text').textContent = text;
    row.onclick = ev => {
      if(ev.target.classList.contains('ocr-save')) return;
      tapAt(it.x, it.y);
    };
    row.querySelector('.ocr-save').onclick = ev => {
      ev.stopPropagation();
      customList.push({name: text.slice(0, 24), x: it.xr, y: it.yr});
      renderPoints();
      cfgMsg('已加入「' + text.slice(0, 12) + '」，记得点保存坐标', 'ok');
    };
    frag.appendChild(row);
    if(++shown >= 60) break;
  }
  box.innerHTML = '';
  if(shown) box.appendChild(frag);
  else box.innerHTML = '<div class="ocr-empty">当前页面没有识别到按钮文字</div>';
}

/* ---------------- 点击记录 ---------------- */
let clickSig = '';

async function pullClicks(){
  try{
    const d = await (await fetch('/api/clicks', {cache: 'no-store'})).json();
    const rows = d.items || [];
    const sig = rows.length + ':' + (rows[0] ? rows[0].seq : 0);
    document.getElementById('clickChip').textContent = (d.total || rows.length) + ' 次';
    if(sig === clickSig) return;
    clickSig = sig;
    const box = document.getElementById('clickList');
    if(!rows.length){
      box.innerHTML = '<div class="ocr-empty">还没点过手机</div>';
      return;
    }
    const frag = document.createDocumentFragment();
    for(const it of rows.slice(0, 40)){
      const row = document.createElement('div');
      row.className = 'ocr-row';
      row.title = (it.label || '') + '  (' + it.x + ', ' + it.y + ')';
      row.innerHTML = '<span class="ocr-text"></span><span class="ocr-xy">' +
                      it.x + ',' + it.y + '</span>' +
                      '<button class="ocr-save" type="button" style="background:rgba(10,132,255,.14);color:#0a84ff">再点</button>';
      row.querySelector('.ocr-text').textContent = it.time + ' ' + (it.target || it.label || '点击');
      row.onclick = ev => {
        if(ev.target.tagName === 'BUTTON') return;
        tapAt(it.x, it.y);
      };
      row.querySelector('button').onclick = ev => { ev.stopPropagation(); tapAt(it.x, it.y); };
      frag.appendChild(row);
    }
    box.innerHTML = '';
    box.appendChild(frag);
  }catch(e){}
}

/* ---------------- 点击坐标（可编辑 + 自定义点位） ---------------- */
let ptRows = [];          // 后端返回的完整表
let customList = [];       // [{name, x, y}]，比例坐标

async function loadPoints(){
  try{
    const d = await (await fetch('/api/points')).json();
    ptRows = d.points || [];
    customList = ptRows.filter(p => p.extra).map(p => ({name: p.name, x: p.x, y: p.y}));
    renderPoints();
  }catch(e){}
}

function renderPoints(){
  const box = document.getElementById('ptList');
  const builtins = ptRows.filter(p => !p.extra);
  const frag = document.createDocumentFragment();

  const addRow = (key, name, desc, px, py, isExtra, extraIdx) => {
    const row = document.createElement('div');
    row.className = 'pt-row';
    row.dataset.key = key;
    row.dataset.extra = isExtra ? '1' : '0';
    row.innerHTML =
      '<div class="pt-info">' +
        '<span class="pt-label"></span>' +
        (desc ? '<span class="pt-desc"></span>' : '') +
      '</div>' +
      '<div class="pt-ctrl">' +
        '<input class="px" type="number" step="1" min="0" placeholder="X" title="X 像素">' +
        '<input class="py" type="number" step="1" min="0" placeholder="Y" title="Y 像素">' +
        '<button class="pt-pick" type="button">' + (isExtra ? '删' : '取点') + '</button>' +
      '</div>';
    row.querySelector('.pt-label').textContent = name;
    if(desc) row.querySelector('.pt-desc').textContent = desc;
    if(isExtra) row.querySelector('.pt-pick').classList.add('del');
    row.querySelector('.px').value = px;
    row.querySelector('.py').value = py;
    row.querySelector('.pt-pick').onclick = () => {
      if(isExtra){
        customList.splice(extraIdx, 1);
        renderPoints();
        return;
      }
      if(!lastTap){ cfgMsg('先在画面上点一下，再点「取点」', 'warn'); return; }
      row.querySelector('.px').value = Math.round(lastTap.x * devW);
      row.querySelector('.py').value = Math.round(lastTap.y * devH);
      cfgMsg('已取点，记得保存', 'ok');
    };
    frag.appendChild(row);
    return row;
  };

  for(const p of builtins){
    addRow(p.key, p.name, p.desc, Math.round(p.x * devW), Math.round(p.y * devH), false, -1);
  }
  customList.forEach((c, i) => {
    addRow('custom', c.name, '自定义', Math.round(c.x * devW), Math.round(c.y * devH), true, i);
  });
  box.innerHTML = '';
  box.appendChild(frag);

  const customized = ptRows.filter(p => p.custom).length;
  document.getElementById('pointChip').textContent =
    customized || customList.length ? ((customized + customList.length) + ' 项自定义') : '全部默认';
}

document.getElementById('ptSave').onclick = async () => {
  const points = {};
  const customs = [];
  document.querySelectorAll('#ptList .pt-row').forEach(row => {
    const x = parseFloat(row.querySelector('.px').value);
    const y = parseFloat(row.querySelector('.py').value);
    if(!isFinite(x) || !isFinite(y)) return;
    const isExtra = row.dataset.extra === '1';
    if(isExtra){
      const name = row.querySelector('.pt-name').firstChild.textContent;
      customs.push({name: name, x: +(x / devW).toFixed(4), y: +(y / devH).toFixed(4)});
    }else{
      points[row.dataset.key] = {x: +(x / devW).toFixed(4), y: +(y / devH).toFixed(4)};
    }
  });
  try{
    const d = await (await fetch('/api/points', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({points: points, custom: customs})
    })).json();
    if(d.ok){
      ptRows = d.points || [];
      customList = ptRows.filter(p => p.extra).map(p => ({name: p.name, x: p.x, y: p.y}));
      renderPoints();
      cfgMsg('坐标已保存', 'ok');
    }else{
      cfgMsg('保存失败：' + (d.error || ''), 'error');
    }
  }catch(e){ cfgMsg('保存失败：' + (e.message || e), 'error'); }
};

document.getElementById('ptReset').onclick = async () => {
  try{
    const d = await (await fetch('/api/points', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({reset: true})
    })).json();
    if(d.ok){
      ptRows = d.points || [];
      customList = [];
      renderPoints();
      cfgMsg('已恢复默认坐标', 'ok');
    }
  }catch(e){}
};

document.getElementById('ptAddBtn').onclick = () => {
  const input = document.getElementById('ptAddName');
  const name = (input.value || '').trim();
  if(!name){ cfgMsg('先给点位起个名字', 'warn'); return; }
  if(!lastTap){ cfgMsg('先在画面上点一下，或在按钮列表里点「存」', 'warn'); return; }
  customList.push({name: name.slice(0, 24), x: lastTap.x, y: lastTap.y});
  input.value = '';
  renderPoints();
  cfgMsg('已加入「' + name.slice(0, 12) + '」，记得保存坐标', 'ok');
};

/* ---------------- 无线调试 ---------------- */
let wifiBusy = false;

async function pullWifi(){
  if(wifiBusy) return;
  try{
    const d = await (await fetch('/api/wifi', {cache:'no-store'})).json();
    const chip = document.getElementById('wifiChip');
    const ipEl = document.getElementById('wifiIp');
    if(d.ip && !ipEl.value) ipEl.value = d.ip;
    if(d.connected){
      chip.textContent = '已连接 ' + d.wifi[0];
      chip.classList.add('on');
    }else if(d.usb && d.usb.length){
      chip.textContent = 'USB 已连';
      chip.classList.remove('on');
    }else{
      chip.textContent = '未连接';
      chip.classList.remove('on');
    }
  }catch(e){}
}

function wifiMsg(text, type){
  const el = document.getElementById('wifiMsg');
  el.textContent = text;
  el.className = 'wifi-tip' + (type ? ' ' + type : '');
}

async function wifiDo(action){
  if(wifiBusy) return;
  wifiBusy = true;
  const ip = document.getElementById('wifiIp').value.trim();
  const port = parseInt(document.getElementById('wifiPort').value || '5555', 10);
  wifiMsg(action === 'tcpip' ? '正在切到无线模式，约 2 秒…' : '正在连接…');
  try{
    const r = await fetch('/api/wifi', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({action: action, ip: ip, port: port})
    });
    const d = await r.json();
    if(d.ok){
      wifiMsg(d.message || '完成', 'ok');
      if(d.ip) document.getElementById('wifiIp').value = d.ip;
    }else{
      wifiMsg('失败：' + (d.error || d.message || '未知原因'), 'error');
    }
  }catch(e){
    wifiMsg('失败：' + (e.message || e), 'error');
  }finally{
    wifiBusy = false;
    pullWifi();
  }
}

document.getElementById('wifiStart').onclick = () => wifiDo('tcpip');
document.getElementById('wifiConnect').onclick = () => wifiDo('connect');
document.getElementById('wifiDrop').onclick = () => wifiDo('disconnect');

async function bootLive(){
  loadPoints();
  // 页面可能比视频流先就绪，所以这里等流起来再接入，最多等 60 秒
  for(let i = 0; i < 40; i++){
    try{
      const st = await (await fetch('/api/stream', {cache: 'no-store'})).json();
      // 注意：/api/stream 的 size 是推流尺寸（手机端缩过的），坐标一律用 /api/status
      // 里的 device.w/h（手机真实分辨率），别拿这里覆盖 devW/devH
      if(st && st.ok){ startLive(); break; }
      if(st && st.state === 'off'){ setBadge('实时流未启动'); }
    }catch(e){}
    await new Promise(r => setTimeout(r, 1500));
  }
  pullOcr();
  pullClicks();
}

const previewCard = document.getElementById('previewCard');
const previewExpand = document.getElementById('previewExpand');
function setPreviewZoom(on){
  previewCard.classList.toggle('zoomed', !!on);
  previewExpand.textContent = on ? '退出全屏' : '全屏预览';
}
previewExpand.onclick = () => setPreviewZoom(!previewCard.classList.contains('zoomed'));

document.getElementById('startBtn').onclick = async () => {
  try{
    manualStopPending = false;
    const d = await j('/api/start', {method:'POST'});
    await refresh();
    if(d && d.needs_wda_setup){
      cfgMsg('iOS 17–26 需要先完成 WDA 配置，已打开兼容向导', 'warn');
      openWda();
      startWdaPolling();
    }else if(d && d.running){
      // 点了开始直接跑，不弹任何模态框
    }else{
      cfgMsg('任务未启动：请先连接并读取手机', 'error');
    }
  }catch(e){
    cfgMsg(e.message || '启动失败', 'error');
  }
};
document.getElementById('stopBtn').onclick = async () => {
  try{
    manualStopPending = true;
    await j('/api/stop', {method:'POST'});
    await refresh();
  }catch(e){
    manualStopPending = false;
    cfgMsg(e.message || '停止失败', 'error');
  }
};
document.getElementById('mute').onchange = e => j('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({mute:e.target.checked})});
document.getElementById('skip').onchange = e => j('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({skip:e.target.checked})});
document.getElementById('fastad').onchange = e => j('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({fast_ad:e.target.checked})});

function pushVip(){
  const body = {
    start_days: +document.getElementById('inStart').value || 0,
    per: Math.max(1, +document.getElementById('inPer').value || 3),
    cap: Math.max(1, +document.getElementById('inCap').value || 30),
  };
  j('/api/vip', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)}).then(refresh);
}
['inStart','inPer','inCap'].forEach(id => document.getElementById(id).onchange = pushVip);

refresh(); pullLog(); pullFrame(); bootLive();
setInterval(refresh, 800);
setInterval(pullLog, 400);
setInterval(pullFrame, 900);
setInterval(pollWda, 1200);
setInterval(pullOcr, 700);
setInterval(pullClicks, 1000);
setInterval(pullWifi, 3000);
pullWifi();
/* ================= 机型参数 ================= */
function setPlatformUI(platform){
  currentPlatform = platform === 'ios' ? 'ios' : 'android';
  const ios = currentPlatform === 'ios';
  document.getElementById('cfPlatform').value = currentPlatform;
  document.querySelectorAll('.plat-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.platform === currentPlatform);
  });
  document.querySelectorAll('.androidrow').forEach(el => el.style.display = ios ? 'none' : 'flex');
  document.querySelectorAll('.iosrow').forEach(el => el.style.display = ios ? 'flex' : 'none');
  const guideSteps = ios ? [
    'USB 连接 iPhone，解锁并信任电脑',
    '开启「设置 → 隐私与安全性 → 开发者模式」',
    '顶部选 iPhone，点「读取 iPhone」确认型号与系统',
    'iOS 27+ 直接开始；iOS 17–26 按右侧兼容卡片配置一次 WDA'
  ] : [
    '开启「开发者选项 → USB 调试」',
    'USB 连接电脑，在手机弹窗点「允许调试」',
    '顶部选 Android，点「读取 Android 手机」',
    '打开汽水音乐广告页，点「开始」'
  ];
  const guideNote = ios
    ? 'iOS 27.0+ 免签直连；iOS 17.0–26.x 首次需登录免费 Apple ID 安装 WDA，签名约 7 天后到期续签。'
    : '荣耀等机型若无授权弹窗，请重插数据线，并把 USB 用途切为「传输文件」。';
  document.getElementById('guideSteps').innerHTML = guideSteps.map(s => '<li>' + s + '</li>').join('');
  document.getElementById('guideNote').textContent = guideNote;
  if(ios){
    const wda = document.getElementById('cfWda');
    const bundle = document.getElementById('cfBundle');
    if(!wda.value) wda.value = 'http://127.0.0.1:8100';
    if(!bundle.value) bundle.value = 'com.soda.music';
    wdaCard.classList.add('show');
    refreshWda();
  }else{
    wdaCard.classList.remove('show');
  }
  document.getElementById('cfgHint').textContent = ios
    ? 'iPhone：iOS 27+ 免签直连；iOS 17–26.x 点兼容卡片，一键安装并启动 WDA。'
    : 'Android：插 USB → 点「读取 Android 手机」→「保存参数」，坐标按比例算。';
  document.getElementById('cfgPlatformLabel').textContent = ios ? 'iPhone · USB' : 'Android · ADB';
  document.getElementById('cfRead').textContent = ios ? '读取 iPhone' : '读取 Android 手机';
  document.getElementById('heroRead').textContent = ios ? '读取 iPhone' : '读取 Android 手机';
  const mute = document.getElementById('mute');
  mute.disabled = ios;
  const muteRow = mute.closest('.switch');
  if(muteRow){
    muteRow.style.opacity = ios ? '.45' : '1';
    muteRow.title = ios ? 'iOS 需要手动调节手机音量' : '';
  }
}
async function loadProfile(){
  try{
    const p = await j('/api/profile');
    document.getElementById('cfPlatform').value = p.platform || 'android';
    document.getElementById('cfName').value = p.name || '';
    document.getElementById('cfW').value    = p.width  || '';
    document.getElementById('cfH').value    = p.height || '';
    document.getElementById('cfOcr').value  = p.ocr_width || 720;
    document.getElementById('cfAdb').value  = p.adb || '';
    document.getElementById('cfSn').value   = p.serial || '';
    document.getElementById('cfWda').value  = p.ios_wda || '';
    document.getElementById('cfBundle').value = p.ios_bundle || '';
    setPlatformUI(p.platform || 'android');
    return p;
  }catch(e){ return null; }
}
function profileBody(){
  return {
    platform: document.getElementById('cfPlatform').value,
    name: document.getElementById('cfName').value.trim(),
    width: parseInt(document.getElementById('cfW').value)||0,
    height: parseInt(document.getElementById('cfH').value)||0,
    ocr_width: parseInt(document.getElementById('cfOcr').value)||720,
    adb: document.getElementById('cfAdb').value.trim(),
    serial: document.getElementById('cfSn').value.trim(),
    ios_wda: document.getElementById('cfWda').value.trim(),
    ios_bundle: document.getElementById('cfBundle').value.trim()
  };
}
function cfgMsg(text, level){
  const el = document.getElementById('cfmsg');
  el.textContent = text || '';
  el.className = 'cfmsg' + (level ? ' ' + level : '');
}
function deviceLine(p){
  if(!p || !p.connected) return (p && p.error) ? p.error : '未读取设备信息';
  const mask = s => {
    s = String(s || '');
    return s.length > 4 ? '****' + s.slice(-4) : s;
  };
  const lines = [];
  if(p.platform === 'ios' || p.ios){
    lines.push((p.name || p.model || 'iPhone') + ' · iOS ' + (p.ios || '?'));
    const second = [];
    if(p.width && p.height) second.push(p.width + '×' + p.height);
    if(p.points_width && p.points_height &&
       (p.points_width !== p.width || p.points_height !== p.height))
      second.push('逻辑 ' + p.points_width + '×' + p.points_height);
    if(p.scale) second.push(p.scale + 'x');
    if(p.build) second.push('Build ' + p.build);
    if(second.length) lines.push(second.join(' · '));
    const third = [];
    if(p.model && p.model !== p.name) third.push(p.model);
    if(p.driver) third.push(p.driver);
    if(p.developer_mode === false) third.push('开发者模式未开启');
    if(p.serial) third.push('UDID ' + mask(p.serial));
    if(third.length) lines.push(third.join(' · '));
  }else{
    lines.push((p.name || p.model || 'Android 设备') + ' · Android ' + (p.android || '?'));
    const second = [];
    if(p.width && p.height) second.push(p.width + '×' + p.height);
    if(p.sdk) second.push('SDK ' + p.sdk);
    if(p.build) second.push('Build ' + p.build);
    if(second.length) lines.push(second.join(' · '));
    const third = [];
    if(p.model && p.model !== p.name) third.push(p.model);
    if(p.density) third.push('DPI ' + p.density);
    if(p.serial) third.push('序列号 ' + mask(p.serial));
    if(third.length) lines.push(third.join(' · '));
  }
  return lines.join('\n');
}
async function readDevice(auto){
  const btn = document.getElementById('cfRead');
  const old = btn.textContent;
  if(!auto){ btn.disabled = true; btn.textContent = '读取中…'; cfgMsg('正在读取手机信息…'); }
  try{
    const qs = new URLSearchParams({
      read: '1',
      platform: document.getElementById('cfPlatform').value,
      wda: document.getElementById('cfWda').value.trim(),
      bundle: document.getElementById('cfBundle').value.trim()
    });
    const p = await j('/api/profile?' + qs.toString());
    if(!p || !p.connected) throw new Error((p && p.error) || '未检测到已授权设备');
    document.getElementById('cfName').value = p.name || p.model || '';
    document.getElementById('cfW').value = p.width || '';
    document.getElementById('cfH').value = p.height || '';
    if(p.platform === 'ios'){
      if(p.wda) document.getElementById('cfWda').value = p.wda;
      if(p.bundle) document.getElementById('cfBundle').value = p.bundle;
      if(p.serial) document.getElementById('cfSn').value = p.serial;
      setPlatformUI('ios');
    }
    const meta = document.getElementById('devmeta');
    meta.textContent = deviceLine(p);
    meta.title = meta.textContent;
    cfgMsg(auto ? '设备信息已自动刷新' : '已读取；换机或修改后请点「保存参数」', 'ok');
    refresh();
  }catch(e){
    document.getElementById('devmeta').textContent = '读取失败';
    document.getElementById('devmeta').title = '';
    cfgMsg(e.message || '读取失败', 'error');
  }finally{
    if(!auto){ btn.disabled = false; btn.textContent = old; }
  }
}
document.getElementById('cfSave').onclick = async () => {
  try{
    await j('/api/profile', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(profileBody())});
    await loadProfile(); cfgMsg('参数已保存', 'ok'); refresh();
  }catch(e){ cfgMsg(e.message || '保存失败', 'error'); }
};
document.getElementById('cfRead').onclick = () => readDevice(false);
document.getElementById('heroRead').onclick = () => readDevice(false);
async function choosePlatform(platform){
  const changed = platform !== currentPlatform;
  setPlatformUI(platform);
  if(!changed) return;
  cfgMsg(platform === 'ios' ? '正在切换到 iPhone…' : '正在切换到 Android…');
  try{
    const d = await j('/api/profile', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        select_only: true,
        platform: platform,
        ios_wda: document.getElementById('cfWda').value.trim(),
        ios_bundle: document.getElementById('cfBundle').value.trim()
      })
    });
    const p = d.profile || {};
    document.getElementById('cfName').value = p.name || '';
    document.getElementById('cfW').value = p.width || '';
    document.getElementById('cfH').value = p.height || '';
    document.getElementById('cfOcr').value = p.ocr_width || 720;
    document.getElementById('cfAdb').value = p.adb || '';
    document.getElementById('cfSn').value = p.serial || '';
    document.getElementById('cfWda').value = p.ios_wda || 'http://127.0.0.1:8100';
    document.getElementById('cfBundle').value = p.ios_bundle || 'com.soda.music';
    document.getElementById('devmeta').textContent = '未读取设备信息';
    document.getElementById('devmeta').title = '';
    cfgMsg(platform === 'ios'
      ? '已切换到 iPhone，正在读取 USB 设备…'
      : '已切换到 Android，正在读取 USB 设备…');
    await readDevice(true);
  }catch(e){ cfgMsg(e.message || '平台切换失败', 'error'); }
}
document.querySelectorAll('.plat-btn').forEach(btn => {
  btn.addEventListener('click', () => choosePlatform(btn.dataset.platform));
});
loadProfile().then(p => {
  if(p && (p.width || p.height || p.serial || (p.platform === 'ios' && p.ios_wda)))
    setTimeout(() => readDevice(true), 650);
});
/* ================= 机型参数结束 ================= */
/* ================= 旧版 iPhone WDA ================= */
const wdaStateLabels = {
  ready:['已就绪','ok'],
  expired:['需续签','err'],
  no_account:['需登录','warn'],
  not_installed:['需安装','warn'],
  stopped:['待启动',''],
  unsupported:['不支持','err'],
  coredevice:['免签直连','ok'],
  unknown:['待读取','']
};

function wdaStateView(st){
  st = st || {};
  const item = wdaStateLabels[st.state] || ['待检查',''];
  return {label:item[0], level:item[1]};
}

function renderWdaCard(st){
  if(!st || typeof st !== 'object') return;
  wdaStatus = st;
  const ios = currentPlatform === 'ios';
  wdaCard.classList.toggle('show', ios);
  if(!ios) return;

  const mode = st.mode || 'unknown';
  const view = wdaStateView(st);
  wdaCard.classList.toggle('coredevice', mode === 'coredevice');
  const title = document.getElementById('wdaCardTitle');
  const sub = document.getElementById('wdaCardSub');
  const copy = document.getElementById('wdaCardCopy');
  const chip = document.getElementById('wdaCardChip');
  const btn = document.getElementById('wdaCardBtn');

  if(mode === 'coredevice'){
    title.textContent = 'iPhone 免签直连';
    sub.textContent = 'iOS ' + (st.ios || '27+') + ' · 无需安装 WDA';
    copy.textContent = '这台 iPhone 可直接开始任务，不需要 Apple ID、证书或续签。';
    chip.textContent = '免签直连';
    chip.className = 'wda-chip ok';
    btn.textContent = '无需配置';
    return;
  }
  if(mode === 'unsupported'){
    title.textContent = 'iPhone 系统版本过低';
    sub.textContent = 'iOS ' + (st.ios || '?') + ' · 未纳入当前兼容范围';
    copy.textContent = '当前版本支持 iOS 17.0 及以上；请先升级 iPhone 系统。';
    chip.textContent = '不支持';
    chip.className = 'wda-chip err';
    btn.textContent = '查看兼容说明';
    return;
  }
  if(mode === 'wda'){
    title.textContent = '旧版 iPhone 兼容通道';
    sub.textContent = 'iOS ' + (st.ios || '17–26') + ' · 免费签名约 7 天';
    copy.textContent = st.busy
      ? (st.step || '正在处理 WDA，请稍候…')
      : (st.message || '点开后按向导安装并启动 WDA。');
    chip.textContent = st.busy ? '处理中' : view.label;
    chip.className = 'wda-chip ' + (st.busy ? 'warn' : view.level);
    btn.textContent = st.running ? '查看 WDA 状态' : '打开 WDA 配置';
    return;
  }

  title.textContent = 'iPhone 兼容模式';
  sub.textContent = st.ios ? ('iOS ' + st.ios + ' · 等待检测') : '连接并读取 iPhone 后自动判断';
  copy.textContent = st.message || 'iOS 27+ 免签直连；iOS 17–26 可在这里一键安装 WDA。';
  chip.textContent = view.label;
  chip.className = 'wda-chip ' + view.level;
  btn.textContent = '打开兼容配置';
}

function renderWdaModal(st){
  if(!st || typeof st !== 'object') return;
  const locked = !!st.busy || wdaRequestBusy;
  const mode = st.mode || 'unknown';
  const view = wdaStateView(st);
  const account = st.account_logged_in
    ? ('已登录 ' + (st.account_masked || '')) : '未登录';
  document.getElementById('wdaVersion').textContent =
    st.ios ? ('iOS ' + st.ios) : '未读取';
  document.getElementById('wdaAccount').textContent = account;
  document.getElementById('wdaInstalled').textContent =
    st.installed ? '已安装' : (mode === 'coredevice' ? '无需安装' : '未安装');
  document.getElementById('wdaRunning').textContent =
    st.running ? '已就绪' : '未启动';
  document.getElementById('wdaInstalled').title = st.bundle_id || '';
  let days = '尚未安装';
  if(mode === 'coredevice') days = '无需签名';
  else if(st.needs_resign) days = '已过期';
  else if(st.days_left !== null && st.days_left !== undefined) days = '约 ' + st.days_left + ' 天';
  else if(st.installed) days = '待检测';
  document.getElementById('wdaDays').textContent = days;
  document.getElementById('wdaDays').title = st.expires_at || '';
  document.getElementById('wdaStep').textContent =
    locked ? (st.step || '处理中…') : view.label;
  document.getElementById('wdaStep').title = st.message || st.error || '';

  const bar = document.getElementById('wdaProgress');
  const fill = document.getElementById('wdaProgressBar');
  const progress = (typeof st.progress === 'number') ? st.progress : null;
  bar.classList.toggle('show', !!st.busy || progress !== null);
  fill.style.width = Math.max(0, Math.min(100, progress === null ? 0 : progress)) + '%';

  const install = document.getElementById('wdaInstall');
  install.textContent = st.needs_resign ? '续签 WDA'
    : (st.installed ? '重新安装 / 续签 WDA' : '安装 / 续签 WDA');
  install.disabled = locked || mode === 'coredevice' || mode === 'unsupported';
  document.getElementById('wdaLogin').disabled = locked || mode === 'coredevice';
  document.getElementById('wdaCheck').disabled = locked;
  document.getElementById('wdaStart').disabled =
    locked || mode !== 'wda' || !st.installed || !!st.running || !!st.needs_resign;
  document.getElementById('wdaStop').disabled = locked || mode !== 'wda' || !st.running;
  document.getElementById('wdaLogout').disabled = locked;
}

async function refreshWda(force){
  if(wdaFetchBusy) return;
  if(!force && Date.now() - wdaFetchTs < 1600) return;
  wdaFetchBusy = true;
  wdaFetchTs = Date.now();
  try{
    const st = await j('/api/wda/status');
    renderWdaCard(st);
    renderWdaModal(st);
  }catch(e){
    if(wdaModal.classList.contains('show'))
      wdaLogLine('读取 WDA 状态失败：' + (e.message || '未知错误'), 'error');
  }finally{
    wdaFetchBusy = false;
  }
}

function wdaLogLine(text, level){
  if(!wdaLog) return;
  const stick = wdaLog.scrollHeight - wdaLog.scrollTop - wdaLog.clientHeight < 45;
  const line = document.createElement('div');
  if(level) line.className = level;
  line.textContent = '[' + new Date().toLocaleTimeString('zh-CN', {hour12:false}) + '] ' + text;
  wdaLog.appendChild(line);
  while(wdaLog.childElementCount > 240) wdaLog.removeChild(wdaLog.firstChild);
  if(stick) wdaLog.scrollTop = wdaLog.scrollHeight;
}

async function pullWdaLog(){
  if(wdaLogBusy || !wdaModal.classList.contains('show')) return;
  wdaLogBusy = true;
  try{
    const d = await j('/api/wda/log?since=' + wdaLogSince);
    if(d.items && d.items.length){
      for(const it of d.items) wdaLogLine(it[2], it[1]);
    }
    wdaLogSince = d.total;
  }catch(e){
  }finally{
    wdaLogBusy = false;
  }
}

function startWdaPolling(){
  wdaLogSince = 0;
  if(wdaLog) wdaLog.innerHTML = '';
  refreshWda(true);
  pullWdaLog();
}

function openWda(){
  if(wdaStatus.mode === 'coredevice'){
    cfgMsg('这台 iPhone 使用 iOS 27+ 免签直连，不需要安装 WDA', 'ok');
    return;
  }
  wdaModal.classList.add('show');
  document.body.style.overflow = 'hidden';
  renderWdaModal(wdaStatus);
  startWdaPolling();
}

function closeWda(){
  wdaModal.classList.remove('show');
  document.body.style.overflow = '';
}

function pollWda(){
  if(!wdaModal.classList.contains('show')) return;
  refreshWda(false);
  pullWdaLog();
}

async function wdaAction(action){
  if(wdaRequestBusy) return;
  wdaRequestBusy = true;
  renderWdaModal(wdaStatus);
  try{
    const d = await j('/api/wda/action', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action})
    });
    if(d.status){
      wdaStatus = d.status;
      renderWdaCard(d.status);
      renderWdaModal(d.status);
    }
    if(action === 'check'){
      cfgMsg('WDA 状态已刷新', 'ok');
    }else if(action === 'login'){
      cfgMsg('已打开 Impactor；登录完成后回到这里点「检查状态」', 'ok');
    }else if(action === 'stop'){
      cfgMsg('WDA 已停止', 'ok');
    }else if(action === 'logout'){
      cfgMsg('本机 Apple ID 登录信息已清除', 'ok');
    }
    setTimeout(() => refreshWda(true), 350);
  }catch(e){
    wdaLogLine(e.message || 'WDA 操作失败', 'error');
    cfgMsg(e.message || 'WDA 操作失败', 'error');
    setTimeout(() => refreshWda(true), 500);
  }finally{
    wdaRequestBusy = false;
    renderWdaModal(wdaStatus);
  }
}

wdaCard.addEventListener('click', openWda);
wdaCard.addEventListener('keydown', e => {
  if(e.key === 'Enter' || e.key === ' '){
    e.preventDefault();
    openWda();
  }
});
document.getElementById('wdaClose').onclick = closeWda;
document.getElementById('wdaInstall').onclick = () => wdaAction('install');
document.getElementById('wdaLogin').onclick = () => wdaAction('login');
document.getElementById('wdaStart').onclick = () => wdaAction('start');
document.getElementById('wdaCheck').onclick = () => wdaAction('check');
document.getElementById('wdaStop').onclick = () => wdaAction('stop');
document.getElementById('wdaLogout').onclick = () => {
  if(confirm('确定清除保存在本机的 Apple ID 登录信息？')) wdaAction('logout');
};
wdaModal.addEventListener('click', e => {
  if(e.target === wdaModal) closeWda();
});
/* ================= 旧版 iPhone WDA 结束 ================= */
/* ================= 运行概览 ================= */
let ovStartedAt = 0;
function ovFmt(sec){
  sec = Math.max(0, Math.floor(sec));
  const m = Math.floor(sec / 60), s = sec % 60;
  return (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
}
function tickOverview(){
  const st = window.__QS_STATUS || {running:false, clicks:0, rounds:0, vip:{}};
  const chip = document.getElementById('ovChip');
  const t = document.getElementById('ovTime');
  const rate = document.getElementById('ovRate');
  const left = document.getElementById('ovLeft');
  const ovbar = document.getElementById('ovbar');
  const tip = document.getElementById('ovTip');
  if(!chip || !t) return;
  const running = !!st.running;
  if(running && !ovStartedAt) ovStartedAt = Date.now();
  if(!running) ovStartedAt = 0;
  const sec = ovStartedAt ? (Date.now() - ovStartedAt) / 1000 : 0;
  chip.textContent = running ? '运行中' : '待机';
  chip.classList.toggle('run', running);
  t.textContent = ovFmt(sec);
  if(rate){
    const mins = sec / 60;
    rate.textContent = (running && mins >= 0.5) ? (st.rounds / mins).toFixed(1) : '—';
  }
  const cap = +((st.vip && st.vip.cap) || 30) || 30;
  const est = +((st.vip && st.vip.estimate) || 0) || 0;
  if(left) left.textContent = Math.max(0, cap - est) + ' 天';
  if(ovbar) ovbar.style.width = Math.min(100, Math.round(est / cap * 100)) + '%';
  if(tip) tip.textContent = running
    ? '已点击 ' + (st.clicks || 0) + ' 次 · 完成 ' + (st.rounds || 0) + ' 轮 · 预计新增 ' + est + ' 天'
    : '开始后显示实时进度与预估';
}
setInterval(tickOverview, 1000);
/* ================= 运行概览结束 ================= */
/* ================= 明暗主题 ================= */
function applyTheme(t){
  document.body.classList.toggle('dark', t === 'dark');
  const b = document.getElementById('themebtn');
  if (b) b.textContent = (t === 'dark') ? '切换亮色' : '切换暗色';
  try{ localStorage.setItem('qishui_theme2', t); }catch(e){}
}
document.getElementById('themebtn').onclick = () => {
  applyTheme(document.body.classList.contains('dark') ? 'light' : 'dark');
};
let savedTheme = 'light';
try{ savedTheme = localStorage.getItem('qishui_theme2') || 'light'; }catch(e){}
applyTheme(savedTheme);
/* ================= 明暗主题结束 ================= */
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True   # 点击是毫秒级小包，别让 Nagle 攒包

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _serve_live(self):
        """按 chunked 推 H.264：每帧是 [1字节类型][4字节pts ms][4字节长度][数据]。

        浏览器用 fetch 的 ReadableStream 逐帧读出来，喂给 WebCodecs 解码，
        所以不需要转码/封装 mp4，延迟就是一个编码帧。
        """
        stream = S.stream
        if stream is None:
            return self._send(503, json.dumps(
                {"ok": False, "error": S.stream_error or "视频流未启动"}, ensure_ascii=False))
        if not stream.alive():
            return self._send(503, json.dumps(
                {"ok": False, "error": stream.state().get("error") or "视频流未就绪"},
                ensure_ascii=False))

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        def write_chunk(data):
            self.wfile.write(b"%x\r\n" % len(data))
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
            self.wfile.flush()

        sub = stream.subscribe()
        idle = 0
        try:
            while not S.stop_flag.is_set():
                try:
                    payload = sub.get(timeout=1.2)
                except queue.Empty:
                    idle += 1
                    # 连 10 秒没有数据，说明这条连接已经被顶掉或者浏览器走了
                    if idle >= 8:
                        break
                    continue
                idle = 0
                write_chunk(payload)
                if not stream.alive():
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception as exc:
            S.log("实时画面中断：%s: %s" % (type(exc).__name__, exc), "warn")
        finally:
            stream.unsubscribe(sub)
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except Exception:
                pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/status":
            if not S.running and time.time() - S.device_ts > 2.0:
                detect_device()
            return self._send(200, json.dumps({
                "running": S.running,
                "clicks": S.clicks,
                "rounds": S.rounds,
                "device": S.device,
                "wda_prompt": bool(S.wda_prompt),
                "wda": WDA.peek() if q.PLATFORM == "ios" else None,
                "settings": {"mute": bool(q.MUTE_ON_START),
                             "skip": bool(q.ENABLE_SKIP),
                             "fast_ad": bool(q.AD_FAST_MODE),
                             "ocr_width": q.OCR_MAX_WIDTH,
                             "page_ocr": bool(S.page_ocr_on)},
                "vip": {"days": vip_days(), "total": int(S.vip["total"]),
                        "per": int(S.vip["per"]), "cap": int(S.vip["cap"]),
                        "start_days": int(S.vip["start_days"]),
                        "real_days": int(S.vip.get("real_days", -1)),
                        "estimate": vip_estimate()},
            }, ensure_ascii=False))

        if path == "/api/log":
            since = 0
            if "since=" in self.path:
                try:
                    since = int(self.path.split("since=")[1].split("&")[0])
                except Exception:
                    since = 0
            total, items = S.snapshot_logs(since)
            return self._send(200, json.dumps({"total": total, "items": items},
                                              ensure_ascii=False))

        if path == "/api/profile":
            if "read=1" in self.path:
                params = parse_qs(urlparse(self.path).query)
                platform = (params.get("platform") or [""])[0]
                wda = (params.get("wda") or [""])[0]
                bundle = (params.get("bundle") or [""])[0]
                if platform:
                    q.configure_platform(platform, wda, bundle)
                q.screen_cache = None          # 强制重新读 wm size，换手机时不会拿到旧值
                q._auto_serial["ts"] = 0.0     # 顺便重新枚举设备
                info = q.get_device_info(force=True)
                apply_device_info(info)
                return self._send(200, json.dumps(info, ensure_ascii=False))
            params = parse_qs(urlparse(self.path).query)
            platform = (params.get("platform") or [""])[0]
            return self._send(200, json.dumps(q.read_profile(platform or None),
                                              ensure_ascii=False))

        if path == "/api/frame":
            if S.frame:
                return self._send(200, S.frame, "image/jpeg")
            return self._send(204, b"", "image/jpeg")

        if path == "/api/stream":
            return self._send(200, json.dumps(stream_status(), ensure_ascii=False))

        if path == "/api/live":
            return self._serve_live()

        if path == "/api/ocr":
            snap = dict(S.page_ocr)
            snap["ok"] = bool(snap.get("items")) or not snap.get("error")
            snap["seq"] = S.page_ocr_seq
            snap["age"] = round(time.time() - snap.get("ts", 0), 2) if snap.get("ts") else None
            snap["running"] = S.running
            snap["on"] = S.page_ocr_on
            if not S.page_ocr_on:
                snap["items"] = []
                snap["off"] = True
            return self._send(200, json.dumps(snap, ensure_ascii=False))

        if path == "/api/page_ocr":
            # 页面按钮识别的总开关：body {"on": false} 关掉（前端用 POST，见 do_POST）
            return self._send(200, json.dumps({"ok": True, "on": S.page_ocr_on},
                                              ensure_ascii=False))

        if path == "/api/wifi":
            try:
                info = wifi_info()
            except Exception as exc:
                info = {"ok": False, "error": str(exc)[:120]}
            return self._send(200, json.dumps(info, ensure_ascii=False))

        if path == "/api/clicks":
            items = q.click_history()
            return self._send(200, json.dumps(
                {"ok": True, "total": getattr(q, "click_seq", len(items)), "items": items},
                ensure_ascii=False))

        if path == "/api/points":
            return self._send(200, json.dumps(
                {"ok": True, "points": q.points_table()}, ensure_ascii=False))

        if path == "/api/wda/status":
            deep = "deep=1" in self.path
            status = WDA.status(device=dict(S.device or {}), deep=deep)
            return self._send(200, json.dumps(status, ensure_ascii=False))

        if path == "/api/wda/log":
            since = 0
            if "since=" in self.path:
                try:
                    since = int(self.path.split("since=")[1].split("&")[0])
                except Exception:
                    since = 0
            total, items = WDA.snapshot_logs(since)
            return self._send(200, json.dumps({"total": total, "items": items},
                                              ensure_ascii=False))

        return self._send(404, json.dumps({"ok": False}))

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {}

        if path == "/api/start":
            result = start_run()
            return self._send(200, json.dumps(result, ensure_ascii=False))

        if path == "/api/stop":
            stop_run()
            return self._send(200, json.dumps({"ok": True}))

        if path == "/api/page_ocr":
            # 页面按钮识别总开关：关掉后 page_ocr_loop 完全不截图、不跑 OCR
            if "on" in data:
                want = bool(data.get("on"))
                if want != S.page_ocr_on:
                    S.page_ocr_on = want
                    if not want:
                        S.page_ocr = dict(S.page_ocr, items=[], error="")
                        S.page_ocr_seq += 1
                        S.log("页面按钮识别：已关闭（不再截图跑 OCR，点画面更跟手）", "warn")
                    else:
                        S.log("页面按钮识别：已开启", "ok")
            return self._send(200, json.dumps({"ok": True, "on": S.page_ocr_on},
                                              ensure_ascii=False))

        if path == "/api/wifi":
            try:
                res = wifi_action(str(data.get("action") or ""),
                                  str(data.get("ip") or ""),
                                  int(data.get("port") or WIFI_PORT_DEFAULT))
            except Exception as exc:
                res = {"ok": False, "error": str(exc)[:120]}
            return self._send(200 if res.get("ok") else 400,
                              json.dumps(res, ensure_ascii=False))

        if path == "/api/tap":
            try:
                x = int(round(float(data.get("x"))))
                y = int(round(float(data.get("y"))))
            except Exception:
                return self._send(400, json.dumps({"ok": False, "error": "坐标无效"},
                                                  ensure_ascii=False))
            w, h = q.screen_size()
            if not (0 <= x <= w and 0 <= y <= h):
                return self._send(400, json.dumps(
                    {"ok": False, "error": "坐标超出屏幕 %dx%d" % (w, h)}, ensure_ascii=False))
            try:
                hold = int(round(float(data.get("hold") or 0)))
            except Exception:
                hold = 0
            if hold >= 300:
                # 长按：原地停留，等价 input swipe x y x y 时长
                ok = q.swipe_device(x, y, x, y, max(300, min(2500, hold)))
            else:
                ok = q.tap_device(x, y)
            if ok:
                q.note_click(x, y, "控制台长按" if hold >= 300 else "控制台点击", "", "画面")
            S.log("鼠标%s → (%d, %d)" % ("长按" if hold >= 300 else "点击", x, y), "ok")
            return self._send(200, json.dumps({"ok": bool(ok), "x": x, "y": y}))

        if path == "/api/swipe":
            try:
                x1 = int(round(float(data.get("x1"))))
                y1 = int(round(float(data.get("y1"))))
                x2 = int(round(float(data.get("x2"))))
                y2 = int(round(float(data.get("y2"))))
                dur = int(round(float(data.get("duration") or 240)))
            except Exception:
                return self._send(400, json.dumps({"ok": False, "error": "坐标无效"},
                                                  ensure_ascii=False))
            w, h = q.screen_size()
            x1 = max(0, min(w, x1)); x2 = max(0, min(w, x2))
            y1 = max(0, min(h, y1)); y2 = max(0, min(h, y2))
            dur = max(80, min(2000, dur))
            ok = q.swipe_device(x1, y1, x2, y2, dur)
            if ok:
                q.note_click(x2, y2, "控制台滑动",
                             "%d,%d → %d,%d" % (x1, y1, x2, y2), "画面")
            S.log("鼠标滑动 → (%d,%d) → (%d,%d) %dms" % (x1, y1, x2, y2, dur), "ok")
            return self._send(200, json.dumps({"ok": bool(ok)}))

        if path == "/api/points":
            try:
                if data.get("reset"):
                    try:
                        os.remove(q.CLICK_POINTS_PATH)
                    except FileNotFoundError:
                        pass
                    q.load_click_points()
                    S.log("点击坐标已恢复默认", "dim")
                elif "points" in data or "custom" in data:
                    payload = dict(data.get("points") or {})
                    payload["custom"] = data.get("custom") or []
                    q.save_click_points(payload)
                    S.log("点击坐标已保存：内置 %d 项 · 自定义 %d 项"
                          % (len(data.get("points") or {}), len(data.get("custom") or [])), "ok")
            except Exception as exc:
                return self._send(400, json.dumps({"ok": False, "error": str(exc)},
                                                  ensure_ascii=False))
            return self._send(200, json.dumps({"ok": True, "points": q.points_table()},
                                              ensure_ascii=False))

        if path == "/api/stream":
            # 手动重连：设备拔插后不用重启整个控制台
            try:
                if S.stream is not None:
                    S.stream.stop()
                    S.stream = None
                    q.set_device_stream(None)
                start_stream()
            except Exception as exc:
                S.log("重启视频流失败：%s" % exc, "warn")
            return self._send(200, json.dumps(stream_status(), ensure_ascii=False))

        if path == "/api/wda/action":
            action = str(data.get("action") or "").strip().lower()
            result = WDA.action(action, dict(S.device or {}))
            if result.get("ok"):
                S.wda_prompt = False
            code = 200 if result.get("ok") else 400
            return self._send(code, json.dumps(result, ensure_ascii=False))

        if path == "/api/settings":
            if "mute" in data:
                q.MUTE_ON_START = bool(data["mute"])
                S.log(f"设置：静音 = {'开' if q.MUTE_ON_START else '关'}", "dim")
            if "skip" in data:
                q.ENABLE_SKIP = bool(data["skip"])
                S.log(f"设置：允许跳过 = {'开' if q.ENABLE_SKIP else '关'}", "dim")
            if "fast_ad" in data:
                q.AD_FAST_MODE = bool(data["fast_ad"])
                S.log(f"设置：广告极速 = {'开' if q.AD_FAST_MODE else '关'}", "dim")
            if "ocr_width" in data:
                try:
                    q.OCR_MAX_WIDTH = max(600, min(1200, int(data["ocr_width"])))
                    S.log(f"设置：OCR 宽度 = {q.OCR_MAX_WIDTH}", "dim")
                except Exception:
                    pass
            return self._send(200, json.dumps({"ok": True}))

        if path == "/api/profile":
            if data.get("select_only"):
                platform = str(data.get("platform") or "").strip().lower()
                if platform not in ("android", "ios"):
                    return self._send(400, json.dumps({"ok": False, "error": "未知平台"},
                                                      ensure_ascii=False))
                current = q.read_profile(platform)
                current["platform"] = platform
                if platform == "ios":
                    current["ios_wda"] = str(data.get("ios_wda") or current.get("ios_wda")
                                               or q.IOS_WDA_URL).strip().rstrip("/")
                    current["ios_bundle"] = str(data.get("ios_bundle")
                                                  or current.get("ios_bundle")
                                                  or q.IOS_BUNDLE_ID).strip()
                q.save_profile(current)
                S.log("平台已切换：" + ("iPhone / USB 免签直连" if platform == "ios"
                                         else "Android / ADB"), "dim")
                return self._send(200, json.dumps({"ok": True, "profile": q.read_profile(platform)},
                                                  ensure_ascii=False))
            ok = q.save_profile(data)
            q.screen_cache = None
            try:
                if data.get("ocr_width"):
                    q.OCR_MAX_WIDTH = int(data["ocr_width"])
            except Exception:
                pass
            S.log("⚙️ 机型参数已保存：%s %sx%s，OCR宽 %s" % (
                data.get("name") or "自定义",
                data.get("width") or "?", data.get("height") or "?",
                data.get("ocr_width") or q.OCR_MAX_WIDTH))
            return self._send(200, json.dumps({"ok": ok}))

        if path == "/api/vip":
            try:
                if "start_days" in data:
                    S.vip["start_days"] = max(0, int(data["start_days"]))
                if "per" in data:
                    S.vip["per"] = max(1, int(data["per"]))
                if "cap" in data:
                    S.vip["cap"] = max(1, int(data["cap"]))
                if "total" in data:
                    S.vip["total"] = max(0, int(data["total"]))
                if "real_days" in data:
                    S.vip["real_days"] = int(data["real_days"])
                save_vip()
                S.log(f"设置：起始 {S.vip['start_days']} 天 / 每 {S.vip['per']} 条 1 天 / 上限 {S.vip['cap']} 天", "dim")
            except Exception as e:
                S.log(f"天数设置失败：{e}", "error")
            return self._send(200, json.dumps({"ok": True}))

        return self._send(404, json.dumps({"ok": False}))


def main():
    real_stdout = sys.stdout
    try:
        sys.stdout = Tee(real_stdout)
    except Exception:
        pass

    load_vip()
    q.load_profile()
    S.log("控制台已启动", "ok")

    # ---- 环境自检：换电脑/换手机时，缺什么直接写在日志里 ----
    if q.PLATFORM == "ios":
        S.log("平台：iPhone / USB 免签直连（iOS 27.0+；低版本使用 WDA）", "dim")
    else:
        try:
            ap = q.adb_path()
            if ap == "adb" or not os.path.exists(ap):
                S.log("没找到 adb.exe：请确认 platform-tools 目录完整，或在右侧「ADB」填绝对路径", "error")
            else:
                S.log(f"adb：{ap}", "dim")
            ver = q.adb(["version"]) or ""
            m = re.search(r"version\s+([\d.]+)", ver)
            if m:
                S.log(f"adb 版本：{m.group(1)}", "dim")
            else:
                S.log("adb 无法执行：检查数据线、驱动，或手机是否点了「允许调试」", "warn")
        except Exception as e:
            S.log(f"环境自检异常：{e}", "warn")

    if detect_device():
        if q.PLATFORM == "ios":
            S.log(f"设备：{S.device.get('name')}  iOS {S.device.get('ios')}"
                  f"  Build {S.device.get('build') or '?'}  {S.device.get('driver') or 'USB'}", "ok")
            if S.device.get("developer_mode") is False:
                S.log("开发者模式未开启：进入「设置 → 隐私与安全性 → 开发者模式」开启并重启", "warn")
            elif S.device.get("needs_wda"):
                S.log(S.device.get("hint") or "iOS 26.x 及以下需要 WebDriverAgent 才能自动点击", "warn")
            elif not S.device.get("ready"):
                S.log("iPhone 参数已读取。点「开始」会自动准备免签直连，首次可能需要几分钟", "info")
        else:
            S.log(f"设备：{S.device.get('model')}  {S.device.get('w')}×{S.device.get('h')}  Android {S.device.get('android')}", "ok")
    else:
        if q.PLATFORM == "ios":
            S.log(S.device.get("error") or "未检测到 iPhone：请插 USB、解锁并点「信任此电脑」", "warn")
        else:
            S.log("未检测到设备，请插好 USB 并允许调试", "warn")
    S.log(f"免费听天数：预计 {vip_days()} 天（累计 {S.vip['total']} 条，上限 {S.vip['cap']} 天）", "info")

    threading.Thread(target=preview_worker, daemon=True).start()
    threading.Thread(target=ocr_prewarm_worker, daemon=True).start()
    threading.Thread(target=days_bootstrap_worker, daemon=True).start()

    if q.PLATFORM == "android" and S.device.get("connected"):
        start_stream()

    port = PORT
    for p in range(PORT, PORT + 12):
        try:
            with socket.socket() as sk:
                sk.bind(("127.0.0.1", p))
            port = p
            break
        except OSError:
            continue
    if port != PORT:
        S.log(f"端口 {PORT} 被占用，已改用 {port}", "warn")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"

    # 预热：screen_size 走一次 adb（首次约 90ms），提前跑掉它，
    # 否则「第一次点画面」会明显比后面几次慢。
    def _warm_tap():
        try:
            q.screen_size()
            q.adb(["shell", "true"])
        except Exception:
            pass
    threading.Thread(target=_warm_tap, daemon=True).start()

    print(f"\n  控制台已就绪 -> {url}")
    print("  关闭这个窗口即退出\n")
    try:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    except Exception:
        pass

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        S.stop_flag.set()
        if S.stream is not None:
            try:
                S.stream.stop()
            except Exception:
                pass
        srv.server_close()


if __name__ == "__main__":
    main()
