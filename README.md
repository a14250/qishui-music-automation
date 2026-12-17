# 汽水音乐自动脚本 · v1.6.0 增强分支

面向 Windows 的汽水音乐桌面辅助工具，Android / iPhone 双平台，USB 与 Wi-Fi 均可连接。提供设备识别、实时画面预览（可在画面上直接点按 / 长按 / 滑动）、任务控制、页面按钮 OCR 识别、可编辑点位表、运行日志与免费听时长管理。

> 当前版本：`v1.6.0`
>
> 支持平台：Windows 10 / 11（64 位）、Android 7.0+、iPhone iOS 17.0+
>
> **本仓库不是原作者的官方仓库**，是以上游代码为基线、针对实际使用中暴露的问题做的增强分支，详见下方「来源与致谢」与「相对上游的改动」。

![v1.6.0 控制台实际界面](assets/screenshot-light.webp)

*v1.6.0 实际界面（浅色主题，待机状态、未连接设备）。右上角「切换暗色」可即时切到深色主题。*

## 来源与致谢

本项目为二次开发版本，**不是**原作者官方发布，也不代表原作者立场。

| 项目 | 说明 |
| --- | --- |
| 原始项目 | [`guyue1337/qishui-music-automation`](https://github.com/guyue1337/qishui-music-automation)，作者 **guyue1337** |
| 现存镜像 / 继任仓库 | [`GIT-homeine/qishui-music-automation`](https://github.com/GIT-homeine/qishui-music-automation) |
| 本仓库基线提交 | `4497cb5` fix: 兼容 Android 多显示屏设备的 screencap 警告污染（2026-11-27） |
| 许可 | 沿用上游「非商业使用许可 1.0」，`LICENSE` 与原作者署名**原样保留、未做任何删改** |

关于上游地址的说明：

- 原始仓库 `guyue1337/qishui-music-automation` 目前访问返回 404（仓库已不可见），因此本仓库以上面列出的镜像仓库为基线。
- 镜像仓库的提交历史中，`aa08235 feat: 完善安卓/iOS 双平台、广告极速与便携版说明 (v1.4.0)` 由 **guyue1337** 本人提交；`4497cb5` 由 zengjian 追加。
- 上游另致谢 [`cvabm/qishui`](https://github.com/cvabm/qishui) 提供的早期开源实现。

本仓库保留上游的完整提交历史（`git log` 可直接追溯），本分支的改动以独立提交叠加在 `4497cb5` 之后，`git diff 4497cb5..v1.6.0` 即为全部差异。

## 相对上游的改动

基线 `4497cb5`（上游 v1.4.0）→ 本仓库 `v1.6.0`：

| 指标 | 数值 |
| --- | --- |
| 相对上游全部变更 | 15 个文件，**+4529 / −452** |
| 其中代码改动 | 9 个文件，+3446 / −333（`qishui_gui.py`、`qishui_auto.py`、`qishui_stream.py`、`launcher.py`、`_build_package.py`、`requirements.txt`、三个 `.bat`） |
| 新增文件 | `qishui_stream.py`（858 行）、`一键启动.bat`、`使用说明-先读我.txt`、`部署与修复记录.md`（802 行）、`.editorconfig` |
| 新增依赖 | `av>=14`（scrcpy H.264 解码，实时预览与识别取帧共用） |
| 新增接口 | `GET /api/stream`、`GET /api/live`、`POST /api/tap`、`POST /api/swipe`、`POST /api/page_ocr`、`POST /api/stream`、`POST /api/points`、`/api/ocr` 扩展 |

按主题归类：

### 一、实时画面（新增能力）

- 新增 `qishui_stream.py`：基于 scrcpy-server v4.0 + PyAV 的 H.264 拉流与解码模块，画面经独立转码线程以 MJPEG 推给浏览器。
- 手机端按长边 1560 / 30 fps / 8 Mbps 采集，浏览器端 720 宽 / 30 fps / 3000 kbps / GOP 15，实测端到端延迟 15~41 ms。
- 编码器不再为每个新观众重建，GOP 压到 0.5 秒，刷新页面不再周期性卡顿。
- 实测结论：60 fps 虽能把手机端出帧从 23 fps 提到 43 fps，但浏览器端积压到 **1595 ms**，故默认 30 fps，需要时用 `QISHUI_STREAM_FPS=60` 开启。
- 新增帧率看门狗：掉帧时先判断是否熄屏，熄屏则按电源键点亮（该机型不认 `KEYCODE_WAKEUP`）并重设常亮，解决 Doze 导致只有 3~5 fps 的问题。
- 新增锁屏检测与自动解锁（`isKeyguardShowing`）；设了锁屏密码时每 60 秒提示一次由用户手动解锁，避免脚本在锁屏页空转被判假死。
- 无线调试加固：连接失败自动重建 `adb forward`；自动接管换过序列号的设备（USB ↔ `192.168.x.x:5555`）；起流前清理残留 scrcpy server（残留进程占着 `localabstract:scrcpy` 时新实例会秒退，表现为「连上了却 0 帧」）。
- 无线自动降档：长边 1080 / 4 Mbps（USB 仍 1560 / 8 Mbps），并在日志提示带宽不足时改回 USB。实测 Wi-Fi 隧道吞吐极低（裸 socket 4 秒约 122 KB、decoded 恒 0），无线仅建议作调试用途。

### 二、画面交互（点击 / 长按 / 滑动）

- 画面从「只能点」升级为三合一指针手势：轻点 → `input tap`；按住不动 ≥0.65 秒 → 原地 `input swipe`（长按）；拖动 → `input swipe`，时长取真实拖动耗时并 clamp 到 120~900 ms。
- 拖动时蓝色圆点跟手（按下瞬间即出现本地反馈，不等网络往返）。
- 坐标一律按 `/api/status` 的 `device.w/h`（真实像素）换算，不复用推流分辨率，修掉缩放后偏移约 40% 的老问题。
- 新增 `POST /api/swipe`（`x1,y1,x2,y2,duration`，clamp 到屏内、80~2000 ms），点击记录写成「控制台滑动 → a,b → c,d」可一键复现；`POST /api/tap` 增加可选 `hold`（≥300 ms 走原地 swipe）。
- 点击延迟实测与优化：`adb shell input tap` 本体 78~93 ms（Android `input` 命令要起一次 `app_process`），`POST /api/tap` 端到端 121~137 ms（中位 128 ms）。已关闭 HTTP Nagle 攒包、启动时预热 `wm size` 与 `adb shell true`（省掉首次点击约 90 ms）。

### 三、自动流程修复

- 修复「再看 N 个提前享第 M 天畅听」奖励弹窗点不动：原来 OCR 命中标题里的「再看」就点在标题文字上，按钮没被点到，脚本空转被判定「App 假死」强杀重启。现在按「立即解锁 > 提前领卡片 > 免费听 > 无损音质」优先级点真正可点的节点，标题含「提前享 / 恭喜获得」一律排除，全认不出时用弹窗 ROI 坐标兜底。
- 补齐脚本内全部 **14 个可点位置**：跳过广告、关闭广告、领取奖励、继续观看、坚持退出、退出不看了、立即解锁、畅听卡片、无损音质、弹窗 ×、免费听、取消进直播间等，全部可在控制台改名、取点、保存、恢复默认，写入 `click_points.json`。

### 四、控制台（Web UI）

- 新增「页面按钮识别」：每屏 OCR 出按钮文字与坐标，点一行即点手机，「存」可记为坐标点。
- 「页面按钮识别」新增总开关（区块标题右侧拨杆，默认开）：关闭后后台线程**连截图都不做**、不跑 OCR，省下 CPU 与带宽；状态存于 `/api/page_ocr` 与 `/api/status.settings.page_ocr`，刷新不丢。
- 修复跑任务时识别列表冻住：原来 `busy = S.running` 整段跳过，现在照常渲染，chip 显示「任务中 · N 个 · Xms」。
- 新增「点击记录」：每次点击留档，可一键复现同一坐标。
- 新增「点击坐标」面板：内置点位 + 自定义点位，按手机像素编辑、保存、恢复默认。
- 修复「点击坐标」面板挤成一团：14 行改为两行卡片（名称+说明一行，X/Y/取点一行），列表 `max-height:min(52vh,420px)` 内部滚动，行高 81 px。
- 修复窄窗口（240~520 px）整页右侧被切、必须缩放才能看全：根因是文件末尾一句 `@media (max-width:1540px)` 把 `.workspace` 又改回两列，盖掉了后面的单列规则；现已加 `min-width:761px` 下限。实测 240/260/320/420/520 五档 `docScrollW` 均小于视口、0 个溢出元素。
- 修复桌面端右栏底部被裁且滚不动：`aside.config-panel` 由 `align-self:start / overflow:visible` 改为 `align-self:stretch / max-height:100% / overflow-y:auto`，实测 1792×1005 右栏可滚 807 px，滚到底「保存坐标」完全可见；另加 `(max-height:680px) and (min-width:1121px)` 放开 body 滚动兜底。
- 极窄栏（≤560 px）适配：点位 X/Y 各占一半、取点按钮独占一行 30 px、数字块三列改两列、顶栏与状态栏加 `min-width:0` 防撑破。
- OCR 引擎开多线程，单屏识别从 2.9 秒降到 1.0~1.2 秒，静止页面自动跳过。
- 标题右侧新增 `v1.6.0` 版本徽标，用于一眼判断浏览器是否缓存了旧页面。

### 五、工程与打包

- `_build_package.py` 版本号提到 `1.6.0`，打包后校验 `dist` 内源码 MD5 与工作区一致再发布。
- 新增 `一键启动.bat`（优先用目录内 `.venv`）与 `使用说明-先读我.txt`；`启动.bat` / `控制台.bat` 改为优先使用项目自带 `.venv`，没有再退回系统 Python。
- 新增 `部署与修复记录.md`：逐条记录每个故障的现象、根因、修法与复测数据（延迟 ms、像素变化百分比、溢出元素个数等）。

逐条版本细目见 [CHANGELOG.md](CHANGELOG.md)，完整排查过程见 [部署与修复记录.md](部署与修复记录.md)。

## 功能

- Android / iPhone 双平台切换
- 自动读取型号、系统版本、分辨率与连接状态
- 浏览器实时预览手机画面，支持直接点按 / 长按 / 拖动滑动
- 开始、停止与运行状态控制
- 页面按钮 OCR 识别（可关闭），识别结果可直接点击
- 14 个可编辑点位，支持取点、保存、恢复默认
- 点击记录留档与一键复现
- 自动识别并同步免费听时长，达上限自动停止
- 优化领奖弹窗识别，领奖按钮优先于顶部关闭提示
- 自动退出优惠券互动页，避免卡在直播间活动弹窗
- 广告极速模式：优先识别跳过按钮，减少播放期间无效扫描
- 设备参数自动保存，更换手机无需改代码
- 异常页面自动恢复；假死自愈；断线重连
- Android 广告播放期间自动静音，结束后恢复音量
- 无线调试（同一 Wi-Fi）：`adb tcpip` + `adb connect` 一键切换
- 首次启动自检系统、运行库、ADB 与 iPhone 驱动，并提供连接向导
- iOS 17.0–26.x 内置 WDA 安装向导，无需手动部署开发环境
- 便携版一键启动，无需单独安装 Python

## 兼容范围

| 平台 | 系统版本 | 连接方式 | 说明 |
|---|---|---|---|
| Android | 7.0 及以上 | USB 调试 / ADB | 常规支持 |
| iPhone | iOS 27.0 及以上 | USB 免签直连 | 不需要证书、不需要越狱 |
| iPhone | iOS 17.0–26.x | 内置 WebDriverAgent（WDA）向导 | 登录免费 Apple ID 后一键安装；签名约 7 天，需要续签 |
| iPhone | iOS 16 及以下 | 暂不支持 | 最低支持 iOS 17.0 |
| Windows | Windows 10 / 11 64 位 | 源码 / 便携版 | 见下方启动方式 |

本分支的实机验证环境：小米 `2509FPN0BC`（折叠双屏，1200×2608，density 480，Android 6.0.1 的 SDK 口径），USB 与 Wi-Fi 均验证过。

## 启动方式

### 一、源码运行

1. 安装 Python 3.11 / 3.12（`rapidocr-onnxruntime` 暂无 3.13 轮子；安装时勾选 Add to PATH）。
2. 在项目目录建立环境并安装依赖：

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

3. 双击 `一键启动.bat`（自动使用目录内 `.venv`，并优先使用 `platform-tools\adb.exe`）。
4. 浏览器打开控制台打印的地址（默认 `http://127.0.0.1:8788`）。
5. 手机连 USB、允许调试，控制台选平台 → 读取 → 开始。

### 二、便携版

**方式 A：直接下载**

在 [Releases v1.6.0](https://github.com/a14250/qishui-music-automation/releases/tag/v1.6.0) 下载 `qishui-music-automation-v1.6.0-portable.zip`：

| 项目 | 值 |
| --- | --- |
| 体积 | 231.8 MB（17783 个文件） |
| SHA256 | `ebd5eb538e032b9c12c3aacc2dc4248b0741fb591059b9565e9ac3606815fc0c` |
| 内含 | Python 3.12.10 运行时、OpenCV / NumPy / ONNX Runtime / RapidOCR / PyAV / cryptography / pymobiledevice3、`platform-tools\adb.exe`、`tools\scrcpy-server-v4.0.jar`、Google USB 驱动 |

完整解压到硬盘任意目录后双击 `一键启动.bat`，**不要**在压缩包内直接运行。无需安装 Python、ADB 或 Android SDK。

**方式 B：自行打包**

`_build_package.py` 不是 PyInstaller 打包，而是把一个已就绪的内置运行时整体复制、补齐驱动与启动脚本后压成 zip。因此 `dist\汽水音乐自动化\` 下必须先存在：

- `python\python.exe`：一份可独立运行的 CPython 3.11 / 3.12，并装好 `requirements.txt` 的全部依赖；
- `platform-tools\adb.exe`。

打包脚本运行前会自动用这份内置 Python 校验 OCR / iOS 依赖能否导入：

```bat
:: 1) 把一份 Python 安装目录整个复制成内置运行时
xcopy C:\Python312 dist\汽水音乐自动化\python /E /I /Y
:: 2) 给它装齐依赖
dist\汽水音乐自动化\python\python.exe -m pip install -r requirements.txt
:: 3) 打包（--no-zip 只同步目录不压包）
.venv\Scripts\python.exe _build_package.py
```

产物在 `dist\qishui-music-automation-v1.6.0-portable.zip`。脚本会顺带写入 `version.json`（版本、构建时间、各依赖版本）、`一键启动.bat`、`双击启动.bat`、`环境自检.bat`、`连接向导.bat`、`使用说明.txt` 与空白的 `device_profile.json`，并清掉 `vip_state.json`、`audio_state.json`、`__pycache__` 等运行残留，保证打出来的包不含本机状态。

## 项目结构

```
qishui_gui.py        本地 Web 控制台：HTTP 服务、页面、接口、线程调度
qishui_auto.py       自动化主体：OCR、点位、弹窗处理、点击/滑动、时长同步
qishui_stream.py     实时画面：scrcpy 拉流、PyAV 解码、转码线程、帧缓冲
launcher.py          启动器：环境自检、adb 准备、端口选择
wda_runner.py        iOS 17–26 WDA 启停
ios_core.py          iOS CoreDevice 免签通道
ios_wda.py           WDA 安装/签名/状态检查
_build_package.py    便携版打包
platform-tools/      随包 adb（不进仓库）
tools/               scrcpy-server（不进仓库）
assets/              主题预览、iOS 自签教程、WDA.ipa
```

## HTTP 接口

控制台与脚本通过本地 HTTP 通信，端口默认 8788（占用时自动顺延）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 运行状态、设备信息、设置（含 `page_ocr`） |
| GET | `/api/stream` | MJPEG 实时画面流 |
| GET | `/api/frame` | 单帧快照 |
| GET | `/api/ocr` | 当前页 OCR 结果（关闭时 `on:false / off:true`） |
| GET | `/api/log` | 运行日志 |
| GET | `/api/clicks` | 点击记录 |
| GET | `/api/points` | 点位表 |
| GET | `/api/profile` | 设备参数档 |
| POST | `/api/start`、`/api/stop` | 启停任务 |
| POST | `/api/tap` | 点击（可选 `hold` 走长按） |
| POST | `/api/swipe` | 滑动（`x1,y1,x2,y2,duration`） |
| POST | `/api/page_ocr` | 页面按钮识别开关（`{"on": bool}`） |
| POST | `/api/points`、`/api/settings`、`/api/profile` | 保存点位 / 设置 / 设备档 |
| POST | `/api/wifi` | 无线调试切换 |
| POST | `/api/vip` | 免费听时长校准 |
| GET/POST | `/api/wda/*` | iOS WDA 状态与操作 |

## 常见问题

### 无法读取 Android 手机

- 更换数据线或 USB 接口
- 撤销 USB 调试授权后重新连接
- 检查厂商 USB 驱动（小米 / 红米需开启「USB 调试（安全设置）」）
- 多显示器设备若截图带警告文字，需上游 `4497cb5` 之后版本（已包含）

### 画面很卡、帧率只有 3~5 fps

先看手机是否熄屏 / 锁屏。程序会自动点亮并重设常亮，但设了锁屏密码的机型需要手动解锁一次。

### 无线调试连上但没有画面

Wi-Fi 下 scrcpy 隧道吞吐通常不足以承载视频流（本项目实测约 12~30 KB/s、decoded 恒 0），请改回 USB。无线模式会自动降档到 1080 / 4 Mbps，仍建议只作调试用途。

### 点击感觉慢

`adb shell input tap` 本体即需 78~93 ms，控制台端到端 121~137 ms。想进一步降低只能改走 scrcpy control socket 注入（<10 ms），属于推流协议改造，当前版本未包含。

### 手机画面对不上、点了偏

确认 `/api/status` 返回的 `device.w/h` 与实际分辨率一致；本分支已改为按真实像素换算，不再用推流分辨率。

### 页面提示控制台连接已断开

启动窗口被关闭后网页无法继续控制程序，重新双击 `一键启动.bat` 并使用新打开的页面。

### 端口 8788 被占用

程序会自动顺延端口，看控制台窗口打印的地址。

## 隐私

- 所有操作均在本机完成，不上传截图、日志、账号或设备信息
- 设备配置、点位表与运行状态只保存在本地目录（已在 `.gitignore` 中排除）

## 免责声明

- 本项目为非官方个人项目，与汽水音乐及其运营方无关联，也不代表其官方立场
- 仅用于个人学习、研究和个人设备辅助，不修改客户端、不绕过权限或安全机制
- 请遵守相关平台服务条款与当地法律法规，使用产生的账号或平台限制由使用者自行承担
- 项目不提供账号、会员、付费内容或其他受限制资源的获取能力

## 使用许可

沿用上游 **非商业使用许可 1.0**：

- 禁止销售、付费分发、商业部署或以本项目直接牟利
- 转载、搬运、镜像或二次分发必须保留项目名称、作者标识（guyue1337）与原仓库链接
- 修改后分发必须注明修改内容，不得删除或替换原作者信息
- 不得暗示修改版本由原作者官方发布或背书
- 第三方组件说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)

完整条款见 [LICENSE](LICENSE)。

## 作者与致谢

- 上游作者：[@guyue1337](https://github.com/guyue1337)
- 上游镜像维护：[@GIT-homeine](https://github.com/GIT-homeine)
- 本分支维护：[@a14250](https://github.com/a14250)
- 早期实现致谢：[cvabm/qishui](https://github.com/cvabm/qishui)

本项目仅用于个人自动化研究与学习，请遵守汽水音乐及相关平台的使用规则。