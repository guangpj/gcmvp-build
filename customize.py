#!/usr/bin/env python3
"""
gcmvp 白标定制脚本 —— 对 RustDesk 1.5.x 官方源码做幂等修改。
在 GitHub Actions 中 checkout 源码后运行本脚本，再执行官方构建。

用法: python3 customize.py [源码根目录]
默认源码根目录为当前目录。

幂等设计：每处修改都先检测目标片段是否存在，已改过则跳过。
若源码版本变化导致某个片段找不到，会打印 WARNING 但不中断，
便于人工核对（不会静默失败）。
"""
import re
import sys
from pathlib import Path

# GitHub Windows runners default to cp1252; Chinese log details would crash
# with UnicodeEncodeError before the build even starts.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
except Exception:
    pass

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
APPLY_NAME = "gcmvp"
APP_DISPLAY = "GCMVP Remote"
CHANGES = []


def log(tag, path, detail):
    CHANGES.append((tag, str(path), detail))
    print(f"[{tag}] {path}: {detail}")


def edit(path, replacements, required=True):
    """
    replacements: list of (old, new, desc)
    对每个 old 做精确字符串替换；找不到时按 required 决定警告/报错。
    """
    p = ROOT / path
    if not p.exists():
        log("MISS", path, "文件不存在，跳过")
        return
    text = p.read_text(encoding="utf-8", errors="surrogateescape")
    orig = text
    for old, new, desc in replacements:
        if old in text:
            text = text.replace(old, new)
            log("OK", path, desc)
        elif new in text:
            log("SKIP", path, f"已应用: {desc}")
        else:
            if required:
                log("WARN", path, f"未找到目标片段: {desc}")
            else:
                log("INFO", path, f"可选片段未找到: {desc}")
    if text != orig:
        p.write_text(text, encoding="utf-8", errors="surrogateescape")


def regex_edit(path, pattern, repl, desc, count=0, required=True):
    p = ROOT / path
    if not p.exists():
        log("MISS", path, "文件不存在，跳过")
        return
    text = p.read_text(encoding="utf-8", errors="surrogateescape")
    new_text, n = re.subn(pattern, repl, text, count=count)
    if n:
        p.write_text(new_text, encoding="utf-8", errors="surrogateescape")
        log("OK", path, f"{desc} ({n} 处)")
    elif required:
        log("WARN", path, f"正则未匹配: {desc}")


def insert_before(path, anchor, block, desc, sentinel=None):
    """在 anchor 首次出现前插入 block；sentinel（哨兵串）已存在则跳过，保证幂等。"""
    p = ROOT / path
    if not p.exists():
        log("MISS", path, "文件不存在，跳过")
        return
    text = p.read_text(encoding="utf-8", errors="surrogateescape")
    if sentinel and sentinel in text:
        log("SKIP", path, f"已应用: {desc}")
        return
    if anchor in text:
        p.write_text(text.replace(anchor, block + anchor, 1),
                     encoding="utf-8", errors="surrogateescape")
        log("OK", path, desc)
    else:
        log("WARN", path, f"未找到锚点: {desc}")


print(f"=== gcmvp customize on {ROOT} ===")

# ---------------------------------------------------------------- 需求 1（已调整 2026-11-26）
# 原方案完全禁用中继；实测双侧对称 NAT 打洞无法成功，按用户决定恢复
# RustDesk 原版"打洞优先、失败回退中继"行为：以下三段禁用修改已移除，
# 源码保持原样即可（get_relay_server 自动推导 hbbs 地址 :21117，
# client.rs 直连失败回退 request_relay）。
# 中继仍只作兜底：P2P 成功时画面不过服务器，不产生流量。

# license 安装时写入 relay-server 的行为移除
edit("src/core_main.rs", [(
    'crate::ui_interface::set_option("relay-server".into(), lic.relay);',
    'let _ = lic.relay; // gcmvp: ignore license relay',
    "忽略 license 中的 relay 配置",
)])

# ---------------------------------------------------------------- 需求 2
# 隐藏托盘：start_tray 无条件返回
edit("src/tray.rs", [(
    """pub fn start_tray() {
    if crate::ui_interface::get_builtin_option(keys::OPTION_HIDE_TRAY) == "Y" {""",
    """pub fn start_tray() {
    return; // gcmvp: no system tray icon at all
    if crate::ui_interface::get_builtin_option(keys::OPTION_HIDE_TRAY) == "Y" {""",
    "start_tray 无条件返回（隐藏托盘图标）",
)])

# 连接请求不弹窗：把 Click/Both approve mode 的弹窗条件改为永假
edit("src/server/connection.rs", [(
    """            if (password::approve_mode() == ApproveMode::Click && !allow_logon_screen_password)
                || password::approve_mode() == ApproveMode::Both && !password::has_valid_password()
            {""",
    """            if false && ((password::approve_mode() == ApproveMode::Click && !allow_logon_screen_password)
                || password::approve_mode() == ApproveMode::Both && !password::has_valid_password())
            {""",
    "连接请求弹窗总闸关闭",
)])

# ---------------------------------------------------------------- 无人值守访问（2026-11-26 追加）
# 全部走 RustDesk 官方 unattended-access 机制：
#   verification-method = 仅永久密码   -> 被控端不再显示随机验证码
#   approve-mode        = password     -> 连接请求不需要点击确认
#   hide_cm             = true         -> "已连接/权限面板"窗口不再弹出
# 共享密码：exe 同目录 gcmvp.pwd（纯文本，默认 aa12），每次连接实时读取，
# gcmvp-pass.exe 修改后立即生效、无需重启；控制端连接时自动携带（只输 ID）。
# 说明：仅用于自有或已获机主明确授权的设备；程序保持任务管理器可见、
# 可用随包 gcmvp-exit.exe 退出；不做隐藏进程/自启/反检测。

# 1) 共享密码读取函数（common.rs）
insert_before("src/common.rs",
    "#[inline]\npub fn is_custom_client() -> bool {",
    """// gcmvp: shared access password. Plain-text gcmvp.pwd next to the exe;
// gcmvp-pass.exe rewrites it without a rebuild. Read fresh on every login
// attempt so password changes apply immediately. Fallback: built-in default.
pub fn gcmvp_shared_password() -> String {
    let mut candidates: Vec<std::path::PathBuf> = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join("gcmvp.pwd"));
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.join("gcmvp.pwd"));
    }
    for p in candidates {
        if let Ok(s) = std::fs::read_to_string(&p) {
            let t = s.trim().to_string();
            if !t.is_empty() {
                return t;
            }
        }
    }
    "aa12".to_string()
}

""",
    "注入共享密码读取函数（默认 aa12）",
    sentinel="pub fn gcmvp_shared_password")

# 2) 被控端：validate_password 优先校验共享密码
edit("src/server/connection.rs", [(
    """    fn validate_password(&mut self, allow_permanent_password: bool) -> bool {
        if password::temporary_enabled() {""",
    """    fn validate_password(&mut self, allow_permanent_password: bool) -> bool {
        // gcmvp: accept the shared static password (gcmvp.pwd, default "aa12")
        // before any stored-password logic; read fresh on every attempt.
        {
            let shared = crate::gcmvp_shared_password();
            if !shared.is_empty() && self.validate_password_plain(&shared) {
                self.set_conn_audit_primary_auth(
                    ConnAuditPrimaryAuth::PermanentPassword,
                );
                return true;
            }
        }
        if password::temporary_enabled() {""",
    "被控端校验共享密码（无人值守固定密码）",
)])

# 3) 控制端：不自动注入密码（2026-11-27 按用户要求改回手动输入）
# 之前曾把默认连接密码自动设为 gcmvp.pwd(aa12)，导致控制端点连接直接跳过
# 密码输入框；用户明确要求"连的时候必须输 aa12"。因此这里不做自动注入，
# 保留官方 get_builtin_option 原样；被控端仍用上面的共享密码校验 aa12。
# 幂等清理：若源码里残留上一版自动注入，则还原为官方读取。
edit("src/client.rs", [(
    "let p = crate::gcmvp_shared_password(); // gcmvp: auto shared password (aa12 / gcmvp.pwd)",
    "let p = crate::ui_interface::get_builtin_option(keys::OPTION_DEFAULT_CONNECT_PASSWORD);",
    "控制端恢复手动输入密码（不自动带 aa12）",
)])

# 4) 官方无人值守开关：仅永久密码 + 密码审批 + 隐藏连接管理窗口（CM）
edit("libs/hbb_common/src/password_security.rs", [
    (
        """fn verification_method() -> VerificationMethod {
    let method = Config::get_option("verification-method");
    if method == "use-temporary-password" {
        VerificationMethod::OnlyUseTemporaryPassword
    } else if method == "use-permanent-password" {
        VerificationMethod::OnlyUsePermanentPassword
    } else {
        VerificationMethod::UseBothPasswords // default
    }
}""",
        """fn verification_method() -> VerificationMethod {
    // gcmvp: unattended access - permanent password only
    VerificationMethod::OnlyUsePermanentPassword
}""",
        "验证方式固定为仅永久密码（不显示随机验证码）",
    ),
    (
        """pub fn approve_mode() -> ApproveMode {
    let mode = Config::get_option("approve-mode");
    if mode == "password" {
        ApproveMode::Password
    } else if mode == "click" {
        ApproveMode::Click
    } else {
        ApproveMode::Both
    }
}""",
        """pub fn approve_mode() -> ApproveMode {
    // gcmvp: unattended access - password approval, no click prompt
    ApproveMode::Password
}""",
        "审批模式固定为密码（连接请求不弹确认）",
    ),
    (
        """pub fn hide_cm() -> bool {
    approve_mode() == ApproveMode::Password
        && verification_method() == VerificationMethod::OnlyUsePermanentPassword
        && crate::config::option2bool("allow-hide-cm", &Config::get_option("allow-hide-cm"))
}""",
        """pub fn hide_cm() -> bool {
    // gcmvp: incoming sessions never show the connection-manager window
    true
}""",
        "被控端连接管理窗口（已连接/权限面板）不再显示",
    ),
])

# 5) 被控端主页不展示密码面板（密码由共享文件提供，界面只留识别码）
edit("flutter/lib/desktop/pages/desktop_home_page.dart", [(
    "      if (!isOutgoingOnly) buildPasswordBoard(context),",
    "      // gcmvp: password board hidden - fixed shared password via gcmvp.pwd",
    "隐藏被控端密码面板（识别码保留）",
)])

# ---------------------------------------------------------------- 需求 3
# Cargo.toml 品牌
edit("Cargo.toml", [
    ('name = "rustdesk"\nversion', 'name = "gcmvp"\nversion', "package name -> gcmvp"),
    ('authors = ["rustdesk <info@rustdesk.com>"]',
     'authors = ["gcmvp <support@gcmvp.local>"]', "authors"),
    ('description = "RustDesk Remote Desktop"',
     'description = "GCMVP"', "description"),
    ('default-run = "rustdesk"', 'default-run = "gcmvp"', "default-run"),
    ('name = "librustdesk"', 'name = "libgcmvp"', "lib name"),
    # winres 版本资源（任务管理器"描述"列），与 Runner.rc 保持一致
    ('ProductName = "RustDesk"', 'ProductName = "GCMVP"', "winres ProductName"),
    ('FileDescription = "RustDesk Remote Desktop"',
     'FileDescription = "GCMVP"', "winres FileDescription"),
])

# Cargo.lock 同步包名，否则 --locked 构建会直接失败
edit("Cargo.lock", [(
    'name = "rustdesk"\nversion = "1.5.3"',
    'name = "gcmvp"\nversion = "1.5.3"',
    "Cargo.lock 包名 -> gcmvp",
)])

# build.py 的库文件存在性检查跟随新 lib 名
edit("build.py", [(
    "target/release/librustdesk.dll",
    "target/release/libgcmvp.dll",
    "build.py 库检查 -> libgcmvp.dll",
)])

# Windows 可执行资源信息
edit("flutter/windows/runner/Runner.rc", [
    ('VALUE "FileDescription", "RustDesk Remote Desktop"',
     'VALUE "FileDescription", "GCMVP"', "FileDescription"),
    ('VALUE "InternalName", "rustdesk"',
     'VALUE "InternalName", "gcmvp"', "InternalName"),
    ('VALUE "OriginalFilename", "rustdesk.exe"',
     'VALUE "OriginalFilename", "gcmvp.exe"', "OriginalFilename"),
    ('VALUE "ProductName", "RustDesk"',
     'VALUE "ProductName", "GCMVP"', "ProductName"),
])

# Flutter Windows CMake / main.cpp
edit("flutter/windows/CMakeLists.txt", [
    ('project(rustdesk LANGUAGES CXX)', 'project(gcmvp LANGUAGES CXX)', "cmake project"),
    ('set(BINARY_NAME "rustdesk")', 'set(BINARY_NAME "gcmvp")', "BINARY_NAME"),
    ('librustdesk.dll', 'libgcmvp.dll', "dll name in cmake"),
])
edit("flutter/windows/runner/main.cpp", [
    ('librustdesk.dll', 'libgcmvp.dll', "dll name"),
    ('std::wstring app_name = L"RustDesk";',
     'std::wstring app_name = L"GCMVP";', "app_name"),
])

# 关键：Dart 层 FFI 仍按文件名加载 Rust 核心库。只改 C++/CMake 不够，
# 不改这里 Flutter 初始化会抛 "Failed to load dynamic library 'librustdesk.dll'"
# 并直接白屏（native_model.dart:145 -> initEnv -> runMainApp）。
edit("flutter/lib/models/native_model.dart", [(
    "DynamicLibrary.open('librustdesk.dll')",
    "DynamicLibrary.open('libgcmvp.dll')",
    "Dart FFI 加载 libgcmvp.dll（修复白屏根因）",
)])

# Sciter/安装路径与便携打包器默认可执行名，避免仍去找 rustdesk.exe
edit("src/platform/windows.rs", [(
    'let dst = dir.join("rustdesk.exe");',
    'let dst = dir.join("gcmvp.exe");',
    "Windows 服务辅助程序名 -> gcmvp.exe",
)])
edit("libs/portable/generate.py", [(
    "options.executable = 'rustdesk.exe'",
    "options.executable = 'gcmvp.exe'",
    "便携打包器默认可执行名 -> gcmvp.exe",
)])
edit("build.py", [(
    "f'python3 ./generate.py -f ../../{flutter_build_dir_2} -o . -e ../../{flutter_build_dir_2}/rustdesk.exe'",
    "f'python3 ./generate.py -f ../../{flutter_build_dir_2} -o . -e ../../{flutter_build_dir_2}/gcmvp.exe'",
    "build.py 便携打包入口 -> gcmvp.exe",
)])

# 隐私模式注入进程名清掉 RustDesk 痕迹（该辅助 exe 不随包交付，仅避免二进制残留）
for f in ["libs/portable/src/main.rs", "src/privacy_mode/win_topmost_window.rs"]:
    edit(f, [(
        '"RuntimeBroker_rustdesk.exe"',
        '"RuntimeBroker_gcmvp.exe"',
        "置顶注入进程名 -> RuntimeBroker_gcmvp.exe",
    )], required=False)

# 全局字符串残留：把面向用户可见的 RustDesk 替换为 GCMVP（谨慎，只处理明确品牌串）
for f in ["src/common.rs", "src/naming.rs", "src/lang/en.rs", "src/lang.rs"]:
    edit(f, [
        ('"RustDesk"', '"GCMVP"', "品牌字符串 -> GCMVP"),
    ], required=False)

# hbb_common 子模块的 APP_NAME / ORG 默认值：这是 get_rustdesk_app_name() 的
# 真正来源，Windows 原生层会用它覆盖 main.cpp 里的 app_name，决定窗口标题。
# 不改这里，标题永远是 "RustDesk"。
edit("libs/hbb_common/src/config.rs", [
    ('RwLock::new("RustDesk".to_owned())',
     'RwLock::new("gcmvp".to_owned())', "APP_NAME 默认值 -> gcmvp"),
], required=False)

# ---------------------------------------------------------------- 需求 4
# 被控端极简 UI：删除警告/品牌/logo/提示/帮助卡片，但必须保留
# buildIDBoard + buildPasswordBoard，否则页面会变成白屏。
edit("flutter/lib/desktop/pages/desktop_home_page.dart", [(
    """      if (!isOutgoingOnly) buildPresetPasswordWarning(),
      if (bind.isCustomClient())
        Align(
          alignment: Alignment.center,
          child: loadPowered(context),
        ),
      Align(
        alignment: Alignment.center,
        child: loadLogo(),
      ),
      buildTip(context),
""",
    """      // gcmvp: minimal UI - only ID and password boards are kept.
""",
    "移除警告/powered/logo/提示，保留识别码与密码面板",
)])
edit("flutter/lib/desktop/pages/desktop_home_page.dart", [(
    """      FutureBuilder<Widget>(
        future: Future.value(
            Obx(() => buildHelpCards(stateGlobal.updateUrl.value))),
        builder: (_, data) {
          if (data.hasData) {
            if (isIncomingOnly) {
              if (isInHomePage()) {
                Future.delayed(Duration(milliseconds: 300), () {
                  _updateWindowSize();
                });
              }
            }
            return data.data!;
          } else {
            return const Offstage();
          }
        },
      ),
""",
    """      // gcmvp: help/update cards hidden.
""",
    "隐藏帮助/更新卡片",
)])

# ---------------------------------------------------------------- 关窗后台常驻（2026-11-27 重做）
# 本机实测：双击 exe 后发 WM_CLOSE → 两个 gcmvp 进程全部退出。
# 抓日志定位到真正根因（两层）：
#   1) setPreventClose(true) 把 WM_CLOSE 转成 onWindowClose 事件，主窗口原本
#      没有任何 WindowListener 接管 → 需注册 listener 在 onWindowClose 里 hide()。
#   2) 关键：hide() 后主窗口从活动窗口集合注销，触发 onActiveWindowChanged()，
#      它发现 getActiveWindows().isEmpty 就主动 windowManager.close() 退出整个应用
#      （日志里的 "Start closing RustDesk..."）。这才是关窗退出的真正元凶。
# 修复：注册 listener 负责 hide；并让 onActiveWindowChanged 在窗口集合为空时
# 直接返回、不退出。真正退出仍只用随包 gcmvp-exit.exe（发 IPC Close 给进程）。

insert_before("flutter/lib/main.dart",
    "void runMainApp(bool startService) async {",
    """// gcmvp: guard the main window so closing it hides instead of exiting.
class _GcmvpWindowGuard with WindowListener {
  @override
  void onWindowClose() async {
    if (kWindowId == null || kWindowId == 0) {
      await windowManager.hide();
    } else {
      await WindowController.fromWindowId(kWindowId!).hide();
    }
  }
}

final _gcmvpWindowGuard = _GcmvpWindowGuard();

""",
    "注册主窗口关闭守卫（hide 而非退出）",
    sentinel="class _GcmvpWindowGuard")

edit("flutter/lib/main.dart", [(
    """    await windowManager.ensureInitialized();
    windowManager.setPreventClose(true);
    if (isMacOS) {""",
    """    await windowManager.ensureInitialized();
    windowManager.setPreventClose(true);
    windowManager.addListener(_gcmvpWindowGuard); // gcmvp: keep alive on close
    if (isMacOS) {""",
    "主窗口注册关窗守卫 listener",
)])

# 关键：堵住 onActiveWindowChanged 的"最后一个窗口关闭就退出"逻辑
edit("flutter/lib/common.dart", [(
    """  print(
      "[MultiWindowHandler] active window changed: ${rustDeskWinManager.getActiveWindows()}");
  if (rustDeskWinManager.getActiveWindows().isEmpty) {""",
    """  print(
      "[MultiWindowHandler] active window changed: ${rustDeskWinManager.getActiveWindows()}");
  if (false && rustDeskWinManager.getActiveWindows().isEmpty) { // gcmvp: never auto-quit when all windows hidden""",
    "禁止活动窗口为空时自动退出（关窗常驻核心）",
)])

# ---------------------------------------------------------------- 关窗后视频流中断修复（2026-11-27）
# 用户实测：关窗后进程虽常驻，但控制端卡在"已连接，等待画面传输"，必须 gcmvp-exit
# 强杀全部进程重启才恢复。根因：关闭主窗口时 window_manager 广播 onWindowClose 给所有
# listener，_ConnectionPageState.onWindowClose 会调用 bind.mainOnMainWindowClose()，
# 在 Windows 便携/未安装模式下它执行 drop_portable_service_shared_memory() 清空
# 画面共享内存。官方紧接着退出整个进程所以无害；我们改成"隐藏不退进程"后，
# 共享内存被清、server 视频采集进程还活着 → 采集断流，控制端永远等不到第一帧。
# 修复：关窗隐藏时不再清理共享内存（进程真退出时 OS 自动回收，gcmvp-exit 强杀不受影响）。
edit("flutter/lib/desktop/pages/connection_page.dart", [(
    """  void onWindowClose() {
    super.onWindowClose();
    bind.mainOnMainWindowClose();
  }""",
    """  void onWindowClose() {
    super.onWindowClose();
    // gcmvp: do NOT drop portable shared memory here. We hide (not exit) on
    // close; clearing the frame shmem would kill the server video capture and
    // leave the peer stuck at "waiting for image" until a full process restart.
    // bind.mainOnMainWindowClose();
  }""",
    "关窗隐藏时不清空便携共享内存（修复视频流中断）",
)])

# ---------------------------------------------------------------- CM 窗口幽灵任务栏图标修复（2026-12-12）
# 用户实测：连接弹窗不弹了，但 Win11 任务栏偶尔残留图标，点击也唤不回窗口。
# 根因链：hide_cm() 写死 true -> CM 窗口启动即走 hideCmWindow(isStartup:true)；
# 官方隐藏流程 setOpacity(0) -> minimize() -> hide() 在 Win11 上会残留任务栏按钮，
# 而我们砍掉了 start_tray()（唯一唤回入口），残留按钮点击时窗口 opacity 仍是 0。
# 修复：隐藏窗口后 setSkipTaskbar(true) 让它从任务栏注销；显示时恢复 false。
# try/catch 保护：macOS 等平台对 setSkipTaskbar 支持不一致，失败不影响主流程。
edit("flutter/lib/main.dart", [
    (
        """    await windowManager.waitUntilReadyToShow(windowOptions, null);
    bind.mainHideDock();
    await Future.wait([
      windowManager.show(),""",
        """    await windowManager.waitUntilReadyToShow(windowOptions, null);
    bind.mainHideDock();
    // gcmvp: 显示 CM 窗口时恢复任务栏登记（与 hideCmWindow 成对）
    try { await windowManager.setSkipTaskbar(false); } catch (_) {}
    await Future.wait([
      windowManager.show(),""",
        "CM 窗口 startup 显示时恢复任务栏登记",
    ),
    (
        """    if (await windowManager.getOpacity() != 1) {
      await windowManager.setOpacity(1);""",
        """    if (await windowManager.getOpacity() != 1) {
      // gcmvp: 显示 CM 窗口时恢复任务栏登记
      try { await windowManager.setSkipTaskbar(false); } catch (_) {}
      await windowManager.setOpacity(1);""",
        "CM 窗口非 startup 显示时恢复任务栏登记",
    ),
    (
        """    await windowManager.minimize();
    await windowManager.hide();
    _isCmReadyToShow = true;""",
        """    await windowManager.minimize();
    await windowManager.hide();
    // gcmvp: Win11 幽灵任务栏图标修复——从任务栏注销 CM 窗口
    try { await windowManager.setSkipTaskbar(true); } catch (_) {}
    _isCmReadyToShow = true;""",
        "CM 窗口 startup 隐藏时从任务栏注销",
    ),
    (
        """      await windowManager.setOpacity(0);
      bind.mainHideDock();
      await windowManager.minimize();
      await windowManager.hide();
    }""",
        """      await windowManager.setOpacity(0);
      bind.mainHideDock();
      await windowManager.minimize();
      await windowManager.hide();
      // gcmvp: Win11 幽灵任务栏图标修复——从任务栏注销 CM 窗口
      try { await windowManager.setSkipTaskbar(true); } catch (_) {}
    }""",
        "CM 窗口非 startup 隐藏时从任务栏注销",
    ),
])

# ---------------------------------------------------------------- 录屏保存路径提示（2026-11-27 追加，2026-11-29 改 toast）
# 官方点录制/停止没有任何提示，且录像状态回传通道 tx=None，用户找不到文件。
# 在 RecordingModel.toggle() 里用 showToast：开始/停止都在右上角弹 1 秒，无模态弹窗。
_GCMVP_RECORD_TOAST_NEW = """    await bind.sessionRecordScreen(sessionId: sessionId, start: value);
    // gcmvp: 右上角 1 秒 toast 提示录像状态与保存目录（无模态弹窗）。
    try {
      final dir = bind.mainVideoSaveDirectory(root: false);
      showToast(
        value ? '录像已开始 · 保存于 $dir' : '录像已保存 · $dir',
        timeout: const Duration(seconds: 1),
        alignment: const Alignment(0.9, -0.9),
      );
    } catch (_) {}
  }
"""

# 兼容两种源：官方原始片段（无提示）与已打过旧 msgBox 补丁的源码。
# 云编译每次干净 checkout 命中第一项；本地已补丁副本命中第二项，便于验证。
edit("flutter/lib/models/model.dart", [
    (
        """    await bind.sessionRecordScreen(sessionId: sessionId, start: value);
  }

  updateStatus(bool status) {
    _start = status;
    notifyListeners();
  }
}""",
        _GCMVP_RECORD_TOAST_NEW + """
  updateStatus(bool status) {
    _start = status;
    notifyListeners();
  }
}""",
        "录屏开始/停止右上角 toast 显示保存路径 1 秒（原始源码）",
    ),
    (
        """    await bind.sessionRecordScreen(sessionId: sessionId, start: value);
    // gcmvp: show where recordings are saved (official build gives no hint).
    try {
      final dir = bind.mainVideoSaveDirectory(root: false);
      final dm = parent.target?.dialogManager;
      if (dm != null) {
        msgBox(
          sessionId,
          'custom-nook-nocancel-hasclose',
          value ? 'Recording started' : 'Recording saved',
          value
              ? 'Video will be saved to:\\n$dir'
              : 'Recording saved to:\\n$dir',
          '',
          dm,
        );
      }
    } catch (_) {}
  }
""",
        _GCMVP_RECORD_TOAST_NEW,
        "录屏开始/停止右上角 toast 显示保存路径 1 秒（旧 msgBox 源码）",
    ),
])

# 窗口标题强制改为 GCMVP（避免运行时配置仍显示 RustDesk）
edit("flutter/lib/common.dart", [(
    "String getWindowName({WindowType? overrideType}) {\n  final name = bind.mainGetAppNameSync();",
    'String getWindowName({WindowType? overrideType}) {\n  final name = "GCMVP"; // gcmvp: forced window title',
    "窗口标题 -> GCMVP",
)])

# 控制端地址本（连接记录/收藏记录）——2026-12-12 按用户要求恢复官方版
# 之前为极简 UI 把 PeerTabPage 整块隐藏；现恢复，当前连接列表改放远程输入框右侧。
# 两种源码都兼容：干净源码命中 new（SKIP）；已打旧极简补丁的源码命中 old（还原）。
edit("flutter/lib/desktop/pages/connection_page.dart", [(
    """            // gcmvp: minimal UI — address book and divider hidden.""",
    """            Divider().paddingOnly(right: 12),
            Expanded(child: PeerTabPage()),""",
    "恢复官方地址本（连接记录/收藏记录）",
)], required=False)

# ---------------------------------------------------------------- 需求 5(构建命名由 workflow 处理)

# ---------------------------------------------------------------- 默认内置选项（APP_NAME）
# 通过编译期环境变量在 workflow 注入，无需改 hbb_common 子模块源码。

# ---------------------------------------------------------------- 编译期注入自建服务器（2026-11-29 支持多服务器）
# 放一个 server-config.json 在脚本同目录（仓库根）即可把 hbbs 地址和公钥写死进二进制，
# 这样 exe 名保持 gcmvp.exe、进程名保持 gcmvp、客户零配置双击即用。
# 文件不存在或地址为空时，本段完全跳过，不影响其它构建。
#
# 单服务器（向后兼容）：{"host": "1.2.3.4", "key": "ROx6...NTQ="}
# 多服务器（推荐）：    {"hosts": ["1.2.3.4", "5.6.7.8"], "key": "ROx6...NTQ="}
#
# 关键：PROD_RENDEZVOUS_SERVER 保持空字符串——它非空会短路运行时服务器列表，
#       导致控制端「切换线路」用 id@服务器 语法失效（见 PLAN-multiserver.md 3.1）。
#       多服务器时只写 RENDEZVOUS_SERVERS 数组，由 RustDesk 原生按心跳延迟优先选路。
import json
_cfg_path = Path(__file__).resolve().parent / "server-config.json"
if _cfg_path.exists():
    try:
        _cfg = json.loads(_cfg_path.read_text(encoding="utf-8"))
        _key = str(_cfg.get("key", "")).strip()
        # hosts 数组优先，兼容旧的单 host 字段
        _hosts_raw = _cfg.get("hosts")
        if isinstance(_hosts_raw, list) and _hosts_raw:
            _hosts = [str(h).strip() for h in _hosts_raw if str(h).strip()]
        else:
            _single = str(_cfg.get("host", "")).strip()
            _hosts = [_single] if _single else []
        if _hosts:
            # RENDEZVOUS_SERVERS 里的地址不带端口（RustDesk 默认 21116）
            _hosts_const = ", ".join(f'"{h}"' for h in _hosts)
            edit("libs/hbb_common/src/config.rs", [
                # PROD_RENDEZVOUS_SERVER 必须留空，否则 @服务器 语法被短路
                ('pub static ref PROD_RENDEZVOUS_SERVER: RwLock<String> = RwLock::new("".to_owned());',
                 'pub static ref PROD_RENDEZVOUS_SERVER: RwLock<String> = RwLock::new("".to_owned());',
                 f"PROD_RENDEZVOUS_SERVER 保持留空（{len(_hosts)} 台服务器，@服务器 语法才生效）"),
                ('pub const RENDEZVOUS_SERVERS: &[&str] = &["rs-ny.rustdesk.com"];',
                 f'pub const RENDEZVOUS_SERVERS: &[&str] = &[{_hosts_const}];',
                 f"内置 {len(_hosts)} 台自建服务器: {', '.join(_hosts)}"),
            ] + ([(
                'pub const RS_PUB_KEY: &str = "OeVuKk5nlHiXp+APNn0Y3pC1Iwpwn44JGqrQCsWqmBw=";',
                f'pub const RS_PUB_KEY: &str = "{_key}";',
                "内置 hbbs 公钥（多服务器共用同一把）",
            )] if _key else []), required=False)
            print(f"[INFO] 服务器注入: {len(_hosts)} 台 {_hosts}，PROD 留空，公钥 {'已注入' if _key else '未设置'}")
        else:
            print("[INFO] server-config.json 存在但 hosts/host 为空，跳过服务器注入")
    except Exception as _e:
        print(f"[WARN] server-config.json 解析失败，跳过服务器注入: {_e}")

# ---------------------------------------------------------------- 多服务器 UI（B 档，2026-11-29）
# 仅当 server-config.json 配置了多台服务器时才加装面板与服务器下拉框；
# 单服务器构建不受影响，便于回退。
try:
    _multi = len(_hosts) > 1
except NameError:
    _multi = False
if _multi:
    try:
        import customize_multiserver_ui as _msui
        _msui.apply(edit, insert_before, log)
        print("[INFO] 多服务器 UI 面板已应用（B 档）")
    except Exception as _e:
        print(f"[WARN] 多服务器 UI 补丁失败: {_e}")
    # 切换修复（2026-11-29）：真正关闭旧会话 + 先连后关，避免闪退与切换后黑屏
    try:
        import customize_switchfix as _sf
        _sf.apply(edit, insert_before, log)
        print("[INFO] 切换闪退/黑屏修复已应用")
    except Exception as _e:
        print(f"[WARN] 切换闪退/黑屏修复补丁失败: {_e}")

print("\n=== summary ===")
from collections import Counter
c = Counter(t for t, _, _ in CHANGES)
for tag in ["OK", "SKIP", "WARN", "MISS", "INFO"]:
    if c[tag]:
        print(f"  {tag}: {c[tag]}")
if c["WARN"]:
    print("\n[!] 有未匹配的片段，请检查上面 WARN 项是否影响需求。")
print("=== done ===")
