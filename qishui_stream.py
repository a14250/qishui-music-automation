# -*- coding: utf-8 -*-
"""实时视频流：用 scrcpy-server 走 H.264 硬编码流，替代反复 screencap 截图。

职责划分：
  · 手机端只用 MediaCodec 编码一路 H.264，带宽 3–6 Mbps；
  · 电脑端用 PyAV 解码成 BGR 帧，供 OCR / 识别使用（不再走 adb 截图）；
  · 同一份 H.264 原始数据广播给浏览器，由 WebCodecs 硬解后画到 canvas。

这样识别与预览共用一路流，手机侧只编码一次，电脑侧只解码一次。
"""
from __future__ import annotations

import os
import queue
import socket
import subprocess
import threading
import time

NAME_LEN = 64
CODEC_LEN = 4
META_LEN = 12          # 4 字节 flags + 4 字节宽 + 4 字节高
PACKET_FLAG_CONFIG = 1 << 63
PACKET_FLAG_KEY = 1 << 62

# 浏览器侧帧类型
PKT_CONFIG = 1
PKT_KEY = 2
PKT_DELTA = 3


def _read_exact(sock, size, timeout=8.0):
    """读满 size 字节，超时返回已读到的部分。"""
    buf = b""
    end = time.time() + timeout
    while len(buf) < size:
        left = end - time.time()
        if left <= 0:
            break
        sock.settimeout(max(0.2, left))
        try:
            chunk = sock.recv(size - len(buf))
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk
    return buf


class BrowserEncoder:
    """把解码后的 BGR 帧重新编码成低延迟 H.264，专供浏览器播放。

    直接转发手机端的 H.264 做不到：scrcpy 只在会话开头发一次 IDR，
    之后的 P 帧全都引用它，中途接入的浏览器拿不到起点，Chrome 会判定
    「没有关键帧」而一帧都不输出。自己编码后每 10 帧强制一个 IDR，
    并且带 repeat-headers，关键帧自带 SPS/PPS，浏览器随时接入都能出画。
    """

    def __init__(self, width, height, fps, bit_rate, gop):
        import av
        from fractions import Fraction
        codec = av.CodecContext.create("libx264", "w")
        codec.width = width
        codec.height = height
        codec.pix_fmt = "yuv420p"
        codec.time_base = Fraction(1, fps)
        codec.framerate = Fraction(fps, 1)
        codec.bit_rate = int(bit_rate)
        codec.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "g": str(gop),
            "keyint_min": str(gop),
            "sc_threshold": "0",
            "bf": "0",
            "refs": "1",
            "x264-params": "repeat-headers=1:sliced-threads=1",
        }
        codec.open()
        self._av = av
        self._codec = codec
        self.width = width
        self.height = height
        self.pts = 0
        self.sps = b""
        self.pps = b""

    def avc_config(self):
        """avcC 描述符，浏览器 configure 时用。"""
        if not (self.sps and self.pps):
            return b""
        return (b"\x01" + self.sps[1:4] + b"\xff\xe1"
                + len(self.sps).to_bytes(2, "big") + self.sps
                + b"\x01" + len(self.pps).to_bytes(2, "big") + self.pps)

    def encode(self, img):
        """返回 [(is_key, avcc_payload)]，payload 已是 4 字节长度前缀格式。"""
        av = self._av
        h, w = img.shape[:2]
        if (w, h) != (self.width, self.height):
            # 先缩到目标尺寸再转 YUV：cv2 的线性插值比 swscale 快，30fps 才跟得上
            import cv2
            img = cv2.resize(img, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
        vf = av.VideoFrame.from_ndarray(img, format="bgr24").reformat(format="yuv420p")
        vf.pts = self.pts
        self.pts += 1
        out = []
        for pkt in self._codec.encode(vf):
            vcl = []
            for nalu in _split_nalus(bytes(pkt)):
                nalu_type = nalu[0] & 0x1F
                if nalu_type == 7:
                    self.sps = nalu
                    continue
                if nalu_type == 8:
                    self.pps = nalu
                    continue
                if nalu_type == 6:
                    continue                     # SEI 对播放无用
                vcl.append(nalu)
            if not vcl:
                continue
            is_key = any((n[0] & 0x1F) == 5 for n in vcl)
            payload = b"".join(len(n).to_bytes(4, "big") + n for n in vcl)
            out.append((is_key, payload))
        return out


class DeviceStream:
    """一条常驻的视频流。断线自动重连，最后一次有效帧始终可读。"""

    def __init__(self, adb_path, serial, jar_path, logger=None,
                 max_size=1200, max_fps=30, bit_rate=8000000, port=27183,
                 encode=True, enc_bitrate=3000000, enc_fps=30, enc_gop=30,
                 enc_width=720):
        self.adb_path = adb_path
        self.serial = serial
        self.jar_path = jar_path
        self.log = logger or (lambda text, level="info": None)
        self.max_size = max_size
        self.max_fps = max_fps
        self.bit_rate = bit_rate
        self.port = port
        self.encode = encode
        self.enc_bitrate = enc_bitrate
        self.enc_fps = enc_fps
        self.enc_gop = enc_gop
        self.enc_width = enc_width
        self._enc = None
        self._enc_frames = 0
        self._enc_fail = 0
        self._enc_cfg = b""
        self._enc_reset = True
        self._enc_ts = 0.0
        self.gap_ms = 0.0        # 相邻两包到达间隔（≈手机端出帧节奏）
        self.dec_ms = 0.0        # 单帧解码耗时
        self.enc_ms = 0.0        # 单帧转码耗时
        self._enc_pending = None     # (img, arrive) 等转码的最新一帧
        self._enc_event = threading.Event()
        self._enc_thread = None

        self._lock = threading.Lock()
        self._frame = None
        self._frame_ts = 0.0
        self._prev_arrive = 0.0
        self._frame_id = 0
        self._size = (0, 0)
        self.codec_string = "avc1.42E01E"
        self._config_data = b""
        self._last_key = None
        self._last_idr_ts = 0.0
        self._subs = []
        self._stop = threading.Event()
        self._threads = []
        self._proc = None
        self._state = "idle"
        self._error = ""
        self._fps = 0.0
        self._decoded = 0
        self._bytes = 0
        self._decode_err = ""
        self._decode_fail = 0

    # ---------------- 对外接口 ----------------
    def start(self):
        if self._state in ("running", "starting"):
            return True
        self._stop.clear()
        self._state = "starting"
        t = threading.Thread(target=self._supervise, name="qishui-stream", daemon=True)
        self._threads = [t]
        t.start()
        g = threading.Thread(target=self._guard_loop, name="qishui-guard", daemon=True)
        self._threads.append(g)
        g.start()
        if self.encode and (self._enc_thread is None or not self._enc_thread.is_alive()):
            self._enc_thread = threading.Thread(target=self._encode_loop,
                                                name="qishui-encode", daemon=True)
            self._enc_thread.start()
        return True

    def stop(self):
        self._stop.set()
        self._kill_server()
        self._state = "idle"

    def alive(self):
        return self._state == "running"

    def state(self):
        enc = self._enc
        return {"state": self._state, "error": self._error,
                "fps": round(self._fps, 1), "size": list(self._size),
                "codec": self.codec_string, "bytes": self._bytes,
                "decoded": self._decoded, "decode_fail": self._decode_fail,
                "decode_err": self._decode_err,
                "max_fps": self.max_fps, "max_size": self.max_size,
                "bit_rate": self.bit_rate, "encode": self.encode,
                "enc_frames": self._enc_frames, "enc_fail": self._enc_fail,
                "enc_size": [enc.width, enc.height] if enc else [],
                "enc_fps": self.enc_fps, "enc_kbps": self.enc_bitrate // 1000,
                "enc_age": round(time.time() - self._enc_ts, 2) if self._enc_ts else None,
                "gap_ms": round(self.gap_ms, 1), "dec_ms": round(self.dec_ms, 1),
                "enc_ms": round(self.enc_ms, 1),
                "subs": len(self._subs)}

    def viewers(self):
        """当前有几路浏览器在看画面。"""
        with self._lock:
            return len(self._subs)

    def frame(self):
        """返回 (图像, 时间戳)。图像为 None 表示还没有可用帧。"""
        with self._lock:
            return self._frame, self._frame_ts

    def wait_frame(self, after=0.0, timeout=1.0):
        """等一帧比 after 更新的画面。流在跑时几乎立刻返回。"""
        end = time.time() + timeout
        while True:
            with self._lock:
                if self._frame is not None and self._frame_ts > after:
                    return self._frame, self._frame_ts
            if time.time() >= end:
                with self._lock:
                    return self._frame, self._frame_ts
            time.sleep(0.008)

    def subscribe(self, maxsize=2):
        q = queue.Queue(maxsize=maxsize)
        dropped = 0
        with self._lock:
            # 浏览器刷新会留下写不出去的旧连接，超过 4 个就把最老的顶掉，
            # 否则每个僵尸订阅都要吃一份码率
            while len(self._subs) >= 4:
                self._subs.pop(0)
                dropped += 1
            self._subs.append(q)
            cfg = self._enc_cfg if self.encode else self._config_data
            key = self._last_key
            # 刚出过 IDR 就不用重开编码器：老的关键帧对新来的客户端依然有效，
            # 否则每来个连接就重建 x264，画面会周期性卡一下（GOP 已经压到 0.5 秒）
            if self.encode and (time.time() - self._last_idr_ts) > 0.6:
                self._enc_reset = True
        if dropped:
            self.log("清理 %d 个失效画面连接" % dropped, "dim")
        # 先补参数集：浏览器要靠 avcC 才能 configure 解码器
        if cfg:
            try:
                q.put_nowait(self._pack(PKT_CONFIG, 0, cfg))
            except queue.Full:
                pass
        if key and not self.encode:
            try:
                q.put_nowait(self._pack(PKT_KEY, key[0], key[1]))
            except queue.Full:
                pass
        return q

    @staticmethod
    def _pack(kind, pts_ms, data):
        return (bytes([kind])
                + int(pts_ms & 0xFFFFFFFF).to_bytes(4, "big")
                + len(data).to_bytes(4, "big")
                + data)

    def unsubscribe(self, q):
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    # ---------------- 内部实现 ----------------
    def _adb(self, *args, timeout=20, binary=False):
        out = subprocess.run([self.adb_path, "-s", self.serial, *args],
                             capture_output=True, timeout=timeout)
        return out.stdout if binary else out.stdout.decode("utf-8", "replace")

    def _forward(self):
        """重建 127.0.0.1:port → 设备 localabstract:scrcpy 的端口转发。
        无线调试下 transport 一断（息屏/切网/重连 adbd），旧规则就失效，
        必须在连接失败时反复重建，而不是只在启动前建一次。"""
        try:
            self._adb("forward", "--remove", "tcp:%d" % self.port, timeout=8)
        except Exception:
            pass
        try:
            self._adb("forward", "tcp:%d" % self.port, "localabstract:scrcpy", timeout=8)
            return True
        except Exception:
            return False

    def _ensure_serial(self):
        """USB 拔掉或用无线重连后序列号会变（9b3db682 ↔ 192.168.x.x:5555），
        这里自动接管还活着的那台，避免对着空气推 jar。"""
        try:
            out = subprocess.run([self.adb_path, "devices"], capture_output=True,
                                 timeout=10).stdout.decode("utf-8", "replace")
        except Exception:
            return True
        alive = []
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                alive.append(parts[0])
        if self.serial in alive:
            return True
        if not alive:
            self._error = "adb 里没有在线设备（USB 掉了/无线没连上）"
            return False
        old, self.serial = self.serial, alive[0]
        self.log("设备序列号变了：%s → %s，自动接管" % (old, self.serial), "warn")
        self._forward()
        return True

    def _kill_server(self):
        for proc in (self._proc,):
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        self._proc = None
        try:
            self._adb("shell", "pkill", "-f", "scrcpy.Server", timeout=8)
        except Exception:
            pass
        try:
            self._adb("forward", "--remove", "tcp:%d" % self.port, timeout=8)
        except Exception:
            pass

    def _screen_black(self):
        """截图几乎全黑 → 判为熄屏。黑屏 PNG 极小（<60KB），亮屏一般 150KB+。"""
        try:
            out = subprocess.run([self.adb_path, "-s", self.serial, "exec-out",
                                  "screencap", "-p"], capture_output=True, timeout=15).stdout
        except Exception:
            return False
        i = out.find(b"\x89PNG")
        if i < 0:
            return False
        return (len(out) - i) < 60000

    def _keyguard_showing(self):
        try:
            out = self._adb("shell", "dumpsys", "window", timeout=10)
        except Exception:
            return False
        return "isKeyguardShowing=true" in out

    def _unlock(self):
        """锁屏时画面是静止的锁屏页，OCR 全是「上滑解锁」，必须解开。
        设了密码的设备脚本解不开，60 秒内只提示一次。"""
        if not self._keyguard_showing():
            return True
        if time.time() - getattr(self, "_unlock_fail_ts", 0.0) < 60.0:
            return False
        try:
            self._adb("shell", "wm", "dismiss-keyguard", timeout=8)
            time.sleep(0.5)
            self._adb("shell", "input", "swipe", "600", "2600", "600", "700", "400",
                      timeout=8)
            time.sleep(0.8)
        except Exception:
            pass
        if self._keyguard_showing():
            self._unlock_fail_ts = time.time()
            self.log("手机锁屏中（设了密码脚本解不开），请手动解锁并保持亮屏", "warn")
            return False
        self.log("已解开锁屏", "ok")
        return True

    def _wake(self):
        """点亮屏幕。手机息屏会进 Doze，scrcpy 几乎不出帧（实测掉到 3~5 fps），
        这是「延迟大/帧率不够」最常见的原因，无线调试时尤其容易息屏。
        注意：这台折叠屏不认 KEYCODE_WAKEUP(224)，只能靠电源键切回亮屏，
        所以先用截图确认真的黑着，再按电源键，避免把亮着的屏按灭。"""
        try:
            self._adb("shell", "input", "keyevent", "224", timeout=6)
        except Exception:
            pass
        if self._screen_black():
            for _ in range(3):
                try:
                    self._adb("shell", "input", "keyevent", "26", timeout=6)
                    time.sleep(0.9)
                except Exception:
                    pass
                if not self._screen_black():
                    self.log("屏幕原本是熄的，已用电源键点亮", "ok")
                    break
            else:
                self.log("屏幕仍是黑的，请手动点亮手机", "warn")
        self._unlock()

    def _keep_awake(self):
        """不插电（无线调试）时 svc power stayon 不生效，要把息屏超时调掉。"""
        if getattr(self, "_awake_done", False):
            return
        try:
            self._adb("shell", "svc", "power", "stayon", "true", timeout=6)
            self._adb("shell", "settings", "put", "system", "screen_off_timeout",
                      "2147483647", timeout=6)
            self._awake_done = True
        except Exception:
            pass

    def _guard_loop(self):
        """帧率看门狗：连续偏低就点亮屏幕并重设保持常亮。"""
        low = 0
        last_try = 0.0
        while not self._stop.wait(4.0):
            if self._state != "running":
                low = 0
                continue
            fps = self._fps or 0.0
            if fps < 8.0:
                low += 1
            else:
                low = 0
            if low >= 2 and time.time() - last_try > 20.0:
                last_try = time.time()
                if self._screen_black():
                    self.log("帧率偏低（%.1f fps）且屏幕是黑的，点亮屏幕" % fps, "warn")
                    self._wake()
                    self._awake_done = False
                    self._keep_awake()
                else:
                    self.log("帧率 %.1f fps：屏幕是亮的，画面静止时 scrcpy 本来就不发帧"
                             % fps, "dim")
                low = 0

    def _supervise(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                ok = self._session()
                if not ok:
                    raise RuntimeError(self._error or "连接中断")
                backoff = 1.0
            except Exception as exc:
                self._state = "error"
                self._error = str(exc)[:160]
                self.log("视频流中断：%s，%.0f 秒后重连" % (self._error, backoff), "warn")
                self._kill_server()
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 1.8, 8.0)
        self._state = "idle"

    def _session(self):
        if not os.path.isfile(self.jar_path):
            self._error = "缺少 scrcpy-server：%s" % os.path.basename(self.jar_path)
            return False
        if not self._ensure_serial():
            return False
        remote = "/data/local/tmp/scrcpy-server.jar"
        self._adb("push", self.jar_path, remote, timeout=40)
        # 起流前先保证屏幕亮着：握手之后再跑 screencap 会堵住 socket 读取
        try:
            self._keep_awake()
            self._wake()
        except Exception:
            pass
        # 上一轮的 server 会占着 localabstract:scrcpy，新实例起来就退，
        # 表现为「连上了却一帧都不出」（无线调试时尤其容易撞上）
        try:
            self._adb("shell", "pkill", "-f", "scrcpy.Server", timeout=8)
            time.sleep(0.4)
        except Exception:
            pass
        self._forward()
        size_opt = "" if not self.max_size else " max_size=%d" % self.max_size
        cmd = ("CLASSPATH=%s app_process / com.genymobile.scrcpy.Server %s "
               "log_level=error%s max_fps=%d tunnel_forward=true "
               "video_bit_rate=%d audio=false control=false cleanup=false"
               % (remote, self._version(), size_opt, self.max_fps, self.bit_rate))
        devnull = subprocess.DEVNULL
        self._proc = subprocess.Popen([self.adb_path, "-s", self.serial, "shell", cmd],
                                      stdout=devnull, stderr=devnull)

        sock = self._connect(sock_ready=0.6, refresh=self._forward)
        if sock is None:
            self._error = "无法连接视频端口 %d（%s）" % (self.port, self.serial)
            return False

        if not self._handshake(sock):
            try:
                sock.close()
            except Exception:
                pass
            return False

        self._state = "running"
        self._error = ""
        self.log("视频流已连接：%s  %dx%d  %dfps  %.1f Mbps" % (
            self.codec_string, self._size[0], self._size[1],
            self.max_fps, self.bit_rate / 1e6), "ok")
        self._decode_loop(sock)
        try:
            sock.close()
        except Exception:
            pass
        return False

    def _version(self):
        base = os.path.basename(self.jar_path)
        # 文件名形如 scrcpy-server-v4.0.jar
        name = base.replace("scrcpy-server-", "").replace(".jar", "")
        return name[1:] if name.lower().startswith("v") else name

    def _connect(self, sock_ready=0.6, refresh=None):
        """连上 forward 端口并确认 server 真的在输出数据。

        adb 的 forward 在设备端 socket 尚未监听时也会接受本地连接然后立刻关闭，
        所以要 peek 一下：立刻 EOF 就重试，避免握手读到 0 字节。
        refresh 每隔几秒被调用一次（重建 forward），无线调试下 transport
        抖动导致的「端口连不上」就靠它自愈。
        """
        deadline = time.time() + 25.0
        time.sleep(min(max(sock_ready, 0.0), 3.0))
        last_refresh = time.time()
        while time.time() < deadline and not self._stop.is_set():
            if refresh is not None and time.time() - last_refresh > 3.0:
                last_refresh = time.time()
                refresh()
            try:
                sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            except OSError:
                time.sleep(0.3)
                continue
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            try:
                sock.settimeout(2.5)
                probe = sock.recv(1, socket.MSG_PEEK)
            except (socket.timeout, OSError):
                sock.close()
                time.sleep(0.3)
                continue
            if probe:
                return sock
            sock.close()
            time.sleep(0.3)
        return None

    def _handshake(self, sock):
        flag = _read_exact(sock, 1, 6.0)
        if len(flag) < 1:
            self._error = "握手超时：server 未启动"
            return False
        name = _read_exact(sock, NAME_LEN, 6.0)
        codec = _read_exact(sock, CODEC_LEN, 6.0)
        meta = _read_exact(sock, META_LEN, 6.0)
        if len(name) < NAME_LEN or len(codec) < CODEC_LEN or len(meta) < META_LEN:
            self._error = "握手数据不完整"
            return False
        codec_name = codec.decode("ascii", "replace").strip("\x00")
        width = int.from_bytes(meta[4:8], "big")
        height = int.from_bytes(meta[8:12], "big")
        self._device_name = name.rstrip(b"\x00").decode("utf-8", "replace")
        self._size = (width, height)
        self.codec_string = "avc1.42E01E"
        return True

    def _decode_loop(self, sock):
        codec = None
        pending = b""
        fps_t0 = time.time()
        fps_n = 0
        while not self._stop.is_set():
            try:
                sock.settimeout(2.0)
                chunk = sock.recv(262144)
            except socket.timeout:
                continue
            except OSError:
                return
            if not chunk:
                return
            self._bytes += len(chunk)
            pending += chunk
            while True:
                if len(pending) < META_LEN:
                    break
                raw_pts = int.from_bytes(pending[0:8], "big")
                size = int.from_bytes(pending[8:12], "big")
                if size <= 0 or size > 12 * 1024 * 1024:
                    # 数据错位，丢弃本次缓冲重新同步
                    pending = b""
                    break
                if len(pending) < META_LEN + size:
                    break
                data = pending[META_LEN:META_LEN + size]
                pending = pending[META_LEN + size:]

                is_config = bool(raw_pts & PACKET_FLAG_CONFIG)
                is_key = bool(raw_pts & PACKET_FLAG_KEY)
                pts = raw_pts & 0x3FFFFFFFFFFFFFFF

                if is_config:
                    with self._lock:
                        self._config_data = data
                        self.codec_string = self._guess_codec(data)
                    self._broadcast(PKT_CONFIG, 0, data)
                    # config 里带 SPS/PPS，必须喂给解码器，否则后续帧全部解不出来
                    codec = codec or self._new_codec()
                    try:
                        codec.decode(_packet(data))
                    except Exception:
                        pass          # 纯参数集包报 Invalid data 属正常
                    continue

                if not self.encode:
                    # 不转码时直接把原始 H.264 转发给浏览器（只能在会话最初接入）
                    self._broadcast(PKT_KEY if is_key else PKT_DELTA, pts // 1000, data)
                    if is_key and _has_idr(data):
                        with self._lock:
                            self._last_key = (pts // 1000, data)

                if codec is None:
                    codec = self._new_codec()
                arrive = time.time()      # 包到达时刻，用来量解码+转码+传输的整段延迟
                if self._prev_arrive:
                    gap = (arrive - self._prev_arrive) * 1000.0
                    if 0 < gap < 5000:
                        self.gap_ms = self.gap_ms * 0.9 + gap * 0.1
                self._prev_arrive = arrive
                t_dec = time.time()
                try:
                    for frame in codec.decode(_packet(data)):
                        t_mid = time.time()
                        self.dec_ms = self.dec_ms * 0.9 + (t_mid - t_dec) * 1000.0 * 0.1
                        self._store(frame, arrive)
                        fps_n += 1
                        t_dec = time.time()
                except Exception as exc:
                    self._decode_err = str(exc)[:80]
                    self._decode_fail += 1
                    if self._decode_fail == 1:
                        # scrcpy 首个包只有参数集，没有图像帧，属于正常现象
                        self.log("首包为参数集，等待关键帧", "dim")
                    elif self._decode_fail <= 3:
                        self.log("解码异常(%d)：%s" % (self._decode_fail, self._decode_err), "warn")
                    continue
                dec = time.time() - t_dec
                if 0 < dec < 5:
                    self.dec_ms = self.dec_ms * 0.9 + dec * 1000.0 * 0.1
                now = time.time()
                if now - fps_t0 >= 1.0:
                    self._fps = fps_n / (now - fps_t0)
                    fps_n = 0
                    fps_t0 = now
                    self._stat_t = getattr(self, "_stat_t", 0) + 1
                    if self._stat_t % 5 == 0:
                        self.log("流统计：%.1f fps · 包间隔 %.0f ms · 解码 %.1f ms · 转码 %.1f ms · 观众 %d"
                                 % (self._fps, self.gap_ms, self.dec_ms, self.enc_ms,
                                    len(self._subs)), "dim")

    @staticmethod
    def _new_codec():
        import av
        codec = av.CodecContext.create("h264", "r")
        try:
            codec.thread_type = "AUTO"
            codec.thread_count = 0
        except Exception:
            pass
        return codec

    @staticmethod
    def _guess_codec(config):
        """从 config 包里的 SPS 取 profile/level，拼出 avc1.XXXXXX。"""
        idx = config.find(b"\x00\x00\x00\x01\x67")
        if idx < 0 or len(config) < idx + 8:
            idx = config.find(b"\x00\x00\x01\x67")
            if idx < 0 or len(config) < idx + 7:
                return "avc1.42E01E"
            base = idx + 3
        else:
            base = idx + 4
        try:
            profile = config[base + 1]
            constraint = config[base + 2]
            level = config[base + 3]
            return "avc1.%02X%02X%02X" % (profile, constraint, level)
        except Exception:
            return "avc1.42E01E"

    def _store(self, frame, arrive=None):
        try:
            img = frame.to_ndarray(format="bgr24")
        except Exception:
            return
        with self._lock:
            self._frame = img
            self._frame_ts = time.time()
            self._frame_id += 1
            self._decoded += 1
        if self.encode:
            # 转码放到独立线程做：接收线程只管收包解码，30fps 才不被人挡住；
            # 编码慢的时候只保留最新一帧，绝不排队攒延迟
            self._enc_pending = (img, arrive)
            self._enc_event.set()

    def _encode_loop(self):
        while not self._stop.is_set():
            if not self._enc_event.wait(0.5):
                continue
            self._enc_event.clear()
            item = self._enc_pending
            self._enc_pending = None
            if item is None:
                continue
            try:
                self._push_encoded(item[0], item[1])
            except Exception as exc:
                self._enc_fail += 1
                if self._enc_fail <= 3:
                    self.log("转码线程异常(%d)：%s" % (self._enc_fail, exc), "warn")

    def _push_encoded(self, img, arrive=None):
        """把最新一帧编码后广播给浏览器。每 enc_gop 帧一个 IDR。

        没有人看画面时干脆不编码，省掉一路 30fps 的 x264；有新客户端接入时
        重开编码器，第一帧就是 IDR，保证从干净的状态开始解。
        """
        with self._lock:
            nsubs = len(self._subs)
            reset = self._enc_reset
            self._enc_reset = False
        if nsubs == 0:
            return
        try:
            if reset:
                self._enc = None
            if self._enc is None:
                height, width = img.shape[:2]
                out_w = min(int(self.enc_width or width), width)
                out_h = int(round(height * out_w / float(width) / 2.0)) * 2
                self._enc = BrowserEncoder(out_w, out_h, self.enc_fps,
                                           self.enc_bitrate, self.enc_gop)
                self._enc_cfg = b""
                self.log("浏览器推流：%dx%d @%dfps %d kbps gop=%d"
                         % (out_w, out_h, self.enc_fps,
                            self.enc_bitrate // 1000, self.enc_gop), "dim")
            t_enc = time.time()
            packets = list(self._enc.encode(img))
            cost = (time.time() - t_enc) * 1000.0
            if 0 < cost < 2000:
                self.enc_ms = self.enc_ms * 0.9 + cost * 0.1
            for is_key, payload in packets:
                cfg = self._enc.avc_config()
                if cfg and cfg != self._enc_cfg:
                    self._enc_cfg = cfg
                    self.codec_string = "avc1.%02X%02X%02X" % (cfg[1], cfg[2], cfg[3])
                    self.log("浏览器流参数集：%s %dx%d"
                             % (self.codec_string, self._enc.width, self._enc.height), "dim")
                    self._broadcast(PKT_CONFIG, 0, cfg)
                # pts 用「包到达电脑」的时刻：浏览器 Date.now() 减它就是
                # 解码 + 转码 + 传输 + 浏览器排队的真实延迟
                pts_ms = int((arrive or time.time()) * 1000) & 0xFFFFFFFF
                self._enc_ts = time.time()
                self._bytes += len(payload)
                self._enc_frames += 1
                if is_key:
                    with self._lock:
                        self._last_key = (pts_ms, payload)
                        self._last_idr_ts = time.time()
                self._broadcast(PKT_KEY if is_key else PKT_DELTA, pts_ms, payload)
        except Exception as exc:
            self._enc_fail += 1
            if self._enc_fail <= 3:
                self.log("浏览器编码异常(%d)：%s: %s"
                         % (self._enc_fail, type(exc).__name__, exc), "warn")

    def _broadcast(self, kind, pts_ms, data):
        payload = self._pack(kind, pts_ms, data)
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            # 队列只留最新的：读得慢就丢旧的，绝不攒延迟
            while True:
                try:
                    q.put_nowait(payload)
                    break
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break


def _packet(data):
    import av
    pkt = av.Packet(data)
    return pkt


def _split_nalus(data):
    """按 Annex-B 起始码切出裸 NALU 列表（不含起始码）。"""
    n = len(data)
    starts = []          # (NALU 数据起点, 起始码起点)
    i = 0
    while i + 3 <= n:
        if i + 4 <= n and data[i] == 0 and data[i+1] == 0 and data[i+2] == 0 and data[i+3] == 1:
            starts.append((i + 4, i))
            i += 4
            continue
        if data[i] == 0 and data[i+1] == 0 and data[i+2] == 1:
            starts.append((i + 3, i))
            i += 3
            continue
        i += 1
    out = []
    for k, (start, _code) in enumerate(starts):
        end = starts[k + 1][1] if k + 1 < len(starts) else n
        if end > start:
            out.append(data[start:end])
    return out


def _has_idr(data):
    """判定这一包是不是真正的关键帧（含 IDR NALU，type 5）。"""
    idx = data.find(b"\x00\x00\x00\x01")
    while idx >= 0 and idx + 4 < len(data):
        if (data[idx + 4] & 0x1F) == 5:
            return True
        idx = data.find(b"\x00\x00\x00\x01", idx + 4)
    idx = data.find(b"\x00\x00\x01")
    while idx >= 0 and idx + 3 < len(data):
        if (data[idx + 3] & 0x1F) == 5:
            return True
        idx = data.find(b"\x00\x00\x01", idx + 3)
    return False