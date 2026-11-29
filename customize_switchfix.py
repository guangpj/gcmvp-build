#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gcmvp 切换服务器闪退修复（2026-11-29）。

根因：
  原切换逻辑用 kWindowEventGetCachedSessionData(close=true) 关旧会话，但：
  1) 该事件是「tab 跨窗口转移」专用 —— 它设 closeSessionOnDispose[id]=false，
     故意不关闭 session（因为原本新窗口会接管）。
  2) tab 的 key 是完整 ID（id@host?key=...），而切换时传的是纯 ID，
     firstWhere(tab.key == id) 匹配不上，连 tab 都没关。
  结果：每切一次就泄漏一个 session/tab，切几次资源耗尽 → 闪退。

修复：
  1) consts.dart 新增 kWindowEventGcmvpCloseConn 事件常量。
  2) remote_tab_page.dart 新增 handler 分支：远端窗口内部按前缀匹配找到
     对应 tab，先 await bind.sessionClose(sessionId) 真正关闭会话，
     再 closeSessionOnDispose[id]=false + tabController.closeBy(id) 关 tab
     （设 false 是为了避免 dispose 时重复 close 已关的 session）。
  3) connection_page.dart 的 _gcmvpSwitchServer 改调新事件，并加：
     - _gcmvpSwitching 防重入（连点切换不叠加）
     - 前缀匹配传完整 ID（conn.id 纯 ID 由远端按前缀找 tab）

不碰 Rust / FFI 生成代码。
导出 apply(edit_fn, insert_before_fn, log_fn) 供 customize.py 调用。
"""

# 1) 新事件常量：插到 GetCachedSessionData 常量之后
_CONST_OLD = '''const String kWindowEventGetCachedSessionData = "get_cached_session_data";'''
_CONST_NEW = '''const String kWindowEventGetCachedSessionData = "get_cached_session_data";
const String kWindowEventGcmvpCloseConn = "gcmvp_close_conn";'''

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
      // tab key 是完整 ID（id@host?key=...），传进来的是纯 ID，按前缀匹配。
      final args = jsonDecode(call.arguments);
      final id = args['id'];
      final targets = tabController.state.value.tabs
          .where((t) => t.key == id || t.key.startsWith('$id@'))
          .toList();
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
      // 真正关闭旧会话（远端窗口内部 sessionClose + 关 tab），传纯 ID 按前缀匹配
      await rustDeskWinManager.call(
        WindowType.RemoteDesktop,
        kWindowEventGcmvpCloseConn,
        jsonEncode({'id': conn.id}),
      );
    } catch (_) {}
    if (!mounted) {
      _gcmvpSwitching = false;
      return;
    }
    setState(() {
      conn.serverIdx = newIdx;
      conn.targetIdx = (newIdx == 0 ? 1 : 0);
    });
    final newId = _gcmvpDecorateId(conn.id, newIdx);
    connect(context, newId);
    _gcmvpSwitching = false;
  }'''


def apply(edit_fn, _insert_before_fn, log_fn):
    # consts.dart：新事件常量
    edit_fn("flutter/lib/consts.dart", [(_CONST_OLD, _CONST_NEW,
            "switchfix: 新增 gcmvp_close_conn 事件常量")])

    # remote_tab_page.dart：真正关 session 的分支
    edit_fn("flutter/lib/desktop/pages/remote_tab_page.dart", [(_HANDLER_OLD, _HANDLER_NEW,
            "switchfix: 切换时真正 sessionClose + 关 tab")])

    # connection_page.dart：防重入字段 + 切换方法替换
    edit_fn("flutter/lib/desktop/pages/connection_page.dart", [
        (_FIELD_OLD, _FIELD_NEW, "switchfix: 切换防重入标志"),
        (_SWITCH_OLD, _SWITCH_NEW, "switchfix: 切换改用新事件 + 防重入"),
    ])
