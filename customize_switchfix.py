#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gcmvp 切换服务器修复（2026-11-29）：先闪退、后黑屏，两轮修复合并。

第一轮（闪退）根因：
  原切换逻辑用 kWindowEventGetCachedSessionData(close=true) 关旧会话，但：
  1) 该事件是「tab 跨窗口转移」专用 —— 它设 closeSessionOnDispose[id]=false，
     故意不关闭 session（因为原本新窗口会接管）。
  2) tab 的 key 是完整 ID（id@host?key=...），而切换时传的是纯 ID，
     firstWhere(tab.key == id) 匹配不上，连 tab 都没关。
  结果：每切一次就泄漏一个 session/tab，切几次资源耗尽 → 闪退。

第二轮（黑屏）根因：
  第一轮改成「真正 sessionClose + closeBy」后不再闪退，但切换后画面变黑。
  原因是时序：closeBy 移除的是远端窗口里最后一个 tab → onRemoveId 触发
  loopCloseWindow() 异步销毁整个远端窗口（最多 20 次 x100ms 循环 close）；
  紧接着 connect() 把新会话塞进这个「正在关闭」的窗口 → 窗口还在但画面黑。

最终修复（本文件）：
  1) consts.dart 新增 kWindowEventGcmvpCloseConn 事件常量。
  2) remote_tab_page.dart 的 handler：按完整 ID 精确匹配 tab（前缀兜底），
     先 await bind.sessionClose(sessionId) 真正关会话，再 closeBy 关 tab；
     支持 keepId 参数，显式排除刚建立的新 tab，避免误伤。
  3) connection_page.dart 的 _gcmvpSwitchServer 改为「先连后关」：
     - 先 await connect(newId) 建立新会话（此时旧 tab 仍在，窗口不会被关）
     - 短暂延时后再关旧会话/旧 tab
     - 传完整旧 ID + keepId，精确匹配
     - _gcmvpSwitching 防重入（连点切换不叠加）

第三轮（列表残留）：连上的会话断开后，连接列表面板里这条还在。
  根因：_gcmvpConns 只在 onConnect 添加，没有任何移除逻辑。
  修复：
  - consts.dart 新增 kWindowEventGcmvpRemoveConn 事件常量。
  - remote_tab_page.dart 的 onRemoveId（所有 tab 关闭路径的汇聚点）发事件
    给主窗口，带上完整 tab key。
  - desktop_home_page.dart 主窗口 handler 收到后调 gcmvpNotifyDisconnect()。
  - connection_page.dart 里 gcmvpNotifyDisconnect 解析出 baseId，从 _gcmvpConns
    移除；切换服务器时用 gcmvpIgnoreRemoveId（完整旧 ID）精确标记，避免误删。

不碰 Rust / FFI 生成代码。
导出 apply(edit_fn, insert_before_fn, log_fn) 供 customize.py 调用。
"""

# 1) 新事件常量：插到 GetCachedSessionData 常量之后
_CONST_OLD = '''const String kWindowEventGetCachedSessionData = "get_cached_session_data";'''
_CONST_NEW = '''const String kWindowEventGetCachedSessionData = "get_cached_session_data";
const String kWindowEventGcmvpCloseConn = "gcmvp_close_conn";
const String kWindowEventGcmvpRemoveConn = "gcmvp_remove_conn";'''

# 3-round: onRemoveId 发断开通知给主窗口（所有 tab 关闭路径都会经过这里）
_REMOVE_OLD = '''  void onRemoveId(String id) async {
    if (tabController.state.value.tabs.isEmpty) {'''
_REMOVE_NEW = '''  void onRemoveId(String id) async {
    // gcmvp: 通知主窗口从连接列表移除该会话（id 是完整 tab key，如 id@host?key=...）
    rustDeskWinManager.call(WindowType.Main, kWindowEventGcmvpRemoveConn, id);
    if (tabController.state.value.tabs.isEmpty) {'''

# 3-round: 主窗口 handler 接收断开通知，转给连接页的全局流
_HOME_HANDLER_OLD = '''      } else if (call.method == kWindowEventRemoteWindowCoords) {
        final windowId = int.tryParse(call.arguments);'''
_HOME_HANDLER_NEW = '''      } else if (call.method == kWindowEventGcmvpRemoveConn) {
        gcmvpNotifyDisconnect(call.arguments);
      } else if (call.method == kWindowEventRemoteWindowCoords) {
        final windowId = int.tryParse(call.arguments);'''

# 2) remote_tab_page handler：在 GetCachedSessionData 分支之后插入新分支
#    锚点用该分支的结尾 + 下一个分支开头，保证唯一
_HANDLER_OLD = '''      if (close && returnValue != null && remotePage != null) {
        remotePage.releaseMacOSInputForTabTransfer();
        closeSessionOnDispose[id] = false;
        tabController.closeBy(id);
      }
    } else if (call.method == kWindowEventRemoteWindowCoords) {'''

_HANDLER_NEW = '''      if (close && returnValue != null && remotePage != null) {
        remotePage.releaseMacOSInputForTabTransfer();
        closeSessionOnDispose[id] = false;
        tabController.closeBy(id);
      }
    } else if (call.method == kWindowEventGcmvpCloseConn) {
      // gcmvp: 切换服务器时真正关闭旧会话（GetCachedSessionData 只转移不关 session）。
      // 优先按完整 ID 精确匹配；keepId 用于排除刚建立的新 tab（先连后关）。
      final args = jsonDecode(call.arguments);
      final id = args['id'];
      final keepId = args['keepId'];
      final allTabs = tabController.state.value.tabs;
      var targets = allTabs.where((t) => t.key == id).toList();
      if (targets.isEmpty) {
        // 兼容旧版传纯 ID：按前缀匹配
        targets = allTabs.where((t) => t.key.startsWith('$id@')).toList();
      }
      // 显式排除新 tab，避免误关导致黑屏
      targets = targets.where((t) => t.key != keepId).toList();
      for (final tab in targets) {
        final page = tab.page;
        if (page is RemotePage) {
          try {
            final sid = page.ffi.sessionId;
            await bind.sessionClose(sessionId: sid);
          } catch (e) {
            debugPrint('gcmvp close session failed: $e');
          }
          // 不设 closeSessionOnDispose=false：让 dispose 走原生兜底再 close 一次
          // （sessionClose 幂等），双保险杜绝孤儿会话。
          tabController.closeBy(tab.key);
        }
      }
      returnValue = targets.length.toString();
    } else if (call.method == kWindowEventRemoteWindowCoords) {'''

# 3a) connection_page 字段：加防重入标志
_FIELD_OLD = '''  int _gcmvpSelectedServer = 0;                 // 发起连接时选的服务器（0=自动）
  final List<_GcmvpConn> _gcmvpConns = [];      // 本控制端发起的连接记录'''
_FIELD_NEW = '''  int _gcmvpSelectedServer = 0;                 // 发起连接时选的服务器（0=自动）
  final List<_GcmvpConn> _gcmvpConns = [];      // 本控制端发起的连接记录
  bool _gcmvpSwitching = false;                 // 切换防重入，避免连点叠加会话'''

# 3b) 整个切换方法替换：用新事件 + 防重入 + 未挂载保护
_SWITCH_OLD = '''  Future<void> _gcmvpSwitchServer(_GcmvpConn conn, int newIdx) async {
    if (newIdx == conn.serverIdx) return;
    try {
      // 关掉该 ID 的旧 tab（复用现成窗口事件，close=true）
      await rustDeskWinManager.call(
        WindowType.RemoteDesktop,
        kWindowEventGetCachedSessionData,
        jsonEncode({'id': conn.id, 'close': true}),
      );
    } catch (_) {}
    setState(() {
      conn.serverIdx = newIdx;
      conn.targetIdx = (newIdx == 0 ? 1 : 0);
    });
    final newId = _gcmvpDecorateId(conn.id, newIdx);
    connect(context, newId);
  }'''

_SWITCH_NEW = '''  Future<void> _gcmvpSwitchServer(_GcmvpConn conn, int newIdx) async {
    if (newIdx == conn.serverIdx || _gcmvpSwitching) return;
    _gcmvpSwitching = true;
    try {
      // gcmvp 黑屏修复：先连后关。
      // 若先关最后一个 tab，onRemoveId 会 loopCloseWindow 销毁整个远端窗口，
      // 紧接着的新会话被塞进正在关闭的窗口 → 窗口在但画面黑。
      // 先建立新会话（旧 tab 仍在，窗口 tab 数不为 0），再关旧会话即无此竞态。
      final oldId = _gcmvpDecorateId(conn.id, conn.serverIdx);
      final newId = _gcmvpDecorateId(conn.id, newIdx);
      // gcmvp: 关旧 tab 会触发 onRemoveId 发断开通知；标记忽略这一次，
      // 避免切换后列表项被误删（用完整旧 ID 精确匹配，新 tab 不受影响）。
      gcmvpIgnoreRemoveId = oldId;
      await connect(context, newId);
      // 给新 tab 一点时间完成加入/渲染，再关旧会话
      await Future.delayed(const Duration(milliseconds: 300));
      if (!mounted) {
        _gcmvpSwitching = false;
        return;
      }
      // 按完整旧 ID 精确关闭旧会话/旧 tab，keepId 排除刚建的新 tab
      await rustDeskWinManager.call(
        WindowType.RemoteDesktop,
        kWindowEventGcmvpCloseConn,
        jsonEncode({'id': oldId, 'keepId': newId}),
      );
      setState(() {
        conn.serverIdx = newIdx;
        conn.targetIdx = (newIdx == 0 ? 1 : 0);
      });
    } catch (_) {}
    _gcmvpSwitching = false;
  }'''


def apply(edit_fn, _insert_before_fn, log_fn):
    # consts.dart：新事件常量
    edit_fn("flutter/lib/consts.dart", [(_CONST_OLD, _CONST_NEW,
            "switchfix: 新增 gcmvp_close_conn / gcmvp_remove_conn 事件常量")])

    # remote_tab_page.dart：真正关 session 的分支 + onRemoveId 发断开通知
    edit_fn("flutter/lib/desktop/pages/remote_tab_page.dart", [
        (_HANDLER_OLD, _HANDLER_NEW,
         "switchfix: 切换时真正 sessionClose + 关 tab"),
        (_REMOVE_OLD, _REMOVE_NEW,
         "switchfix: onRemoveId 发断开通知给主窗口"),
    ])

    # desktop_home_page.dart：主窗口 handler 接收断开通知
    edit_fn("flutter/lib/desktop/pages/desktop_home_page.dart", [
        (_HOME_HANDLER_OLD, _HOME_HANDLER_NEW,
         "switchfix: 主窗口接收断开通知"),
    ])

    # connection_page.dart：防重入字段 + 切换方法替换
    edit_fn("flutter/lib/desktop/pages/connection_page.dart", [
        (_FIELD_OLD, _FIELD_NEW, "switchfix: 切换防重入标志"),
        (_SWITCH_OLD, _SWITCH_NEW, "switchfix: 切换改用新事件 + 防重入"),
    ])
