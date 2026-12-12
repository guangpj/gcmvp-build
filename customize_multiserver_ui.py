#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gcmvp B 档多服务器 UI 补丁（2026-11-29）。
由 customize.py 在末尾 import 调用，对 connection_page.dart 做纯 Dart 改动：
  1) 发起连接按钮旁的服务器下拉框（自动 / 服务器1 / 服务器2）
  2) 主界面空白区的连接列表面板（ID + 服务器标签 + 切换下拉框 + 切换按钮）
  3) 切换 = 复用 kWindowEventGetCachedSessionData(close=true) 关旧会话 + id@host 重连
不碰 Rust / FFI / generated bridge。

本模块导出 apply(edit_fn, insert_before_fn, log_fn) 供 customize.py 调用。

重要：RustDesk 的 id@host 语法在 client.rs 里解析，指定服务器时不读内置 RS_PUB_KEY，
只认 URL 里的 ?key= 参数（client.rs:2927-2940）。所以拼 id@host 时必须带 ?key=<公钥>，
否则报 "key 不匹配"。公钥从 server-config.json 读取，与 Rust 注入保持同源。
"""
import json
import re
from pathlib import Path

# 读取 server-config.json 的公钥；找不到时留空（此时指定服务器仍会失败，但 error 更明显）
def _load_pubkey():
    cfg = Path(__file__).resolve().parent / "server-config.json"
    try:
        return str(json.loads(cfg.read_text(encoding="utf-8")).get("key", "")).strip()
    except Exception:
        return ""

_GCMVP_KEY = _load_pubkey()

# 服务器别名表 + 小工具函数，插到 import 段之后（class ConnectionPage 之前）
# __GCMVP_PUBKEY__ 占位符在 apply() 里替换成 server-config.json 的实际公钥
_HELPERS = r'''
// ==================== gcmvp 多服务器面板（B 档）BEGIN ====================
// 纯 Dart，不依赖 Rust/FFI。关旧会话复用 kWindowEventGetCachedSessionData(close=true)，
// 指定服务器用 RustDesk 原生 id@host 语法（client.rs 解析）。

class _GcmvpServer {
  final String alias;
  final String host;
  const _GcmvpServer(this.alias, this.host);
}

// 别名表：顺序与 server-config.json 的 hosts 一致（索引 0 = 自动，不指定服务器）。
const List<_GcmvpServer> _gcmvpServers = [
  _GcmvpServer('自动', ''),
  _GcmvpServer('服务器1', '150.158.236.228'),
  _GcmvpServer('服务器2', '152.136.223.211'),
];

class _GcmvpConn {
  final String id;          // 远程 ID（不含 @server）
  int serverIdx;            // 当前服务器在 _gcmvpServers 中的索引
  int targetIdx;            // 切换下拉框选中的目标服务器索引
  _GcmvpConn({required this.id, required this.serverIdx})
      : targetIdx = (serverIdx == 0 ? 1 : 0);
}

// 指定服务器时必须带 ?key=<公钥>：client.rs 对 id@host 只认 ?key=，不读内置 RS_PUB_KEY。
// 选「自动」时不带 @（原生按延迟优先选路，用内置公钥）。
const String _gcmvpPubKey = '__GCMVP_PUBKEY__';

String _gcmvpDecorateId(String rawId, int serverIdx) {
  final id = rawId.replaceAll(' ', '');
  if (id.isEmpty) return id;
  final base = id.split('@').first;
  if (serverIdx <= 0 || serverIdx >= _gcmvpServers.length) return base;
  final host = _gcmvpServers[serverIdx].host;
  if (host.isEmpty) return base;
  // 若在输入框手动指定了 ?key= 则复用，否则用内置公钥
  final inlineKey = rawId.contains('?key=') ? rawId.substring(rawId.indexOf('?key=')) : '';
  final suffix = inlineKey.isNotEmpty ? inlineKey : '?key=$_gcmvpPubKey';
  return '$base@$host$suffix';
}

// gcmvp 连接断开通知（跨页面：远端窗口 onRemoveId -> 主窗口 handler -> 连接页）。
// 用广播 Stream，ConnectionPageState 在 initState 订阅、dispose 取消。
final StreamController<String> _gcmvpDisconnectCtl = StreamController<String>.broadcast();
// 切换服务器时会主动关旧 tab 并触发 onRemoveId，用完整旧 ID 精确标记忽略这一次，
// 避免切换后列表项被误删（新 tab 的 ID 不同，不会误伤）。
String? gcmvpIgnoreRemoveId;
void gcmvpNotifyDisconnect(String fullId) {
  if (gcmvpIgnoreRemoveId != null && gcmvpIgnoreRemoveId == fullId) {
    gcmvpIgnoreRemoveId = null;
    return;
  }
  _gcmvpDisconnectCtl.add(fullId.split('@').first);
}

// ==================== gcmvp 多服务器面板 END ====================

'''

# State 字段：插到 _menuOpen 声明之后
_STATE_FIELDS = r'''  final _menuOpen = false.obs;

  // gcmvp: 多服务器面板状态
  int _gcmvpSelectedServer = 0;                 // 发起连接时选的服务器（0=自动）
  final List<_GcmvpConn> _gcmvpConns = [];      // 本控制端发起的连接记录
  StreamSubscription<String>? _gcmvpDisconnectSub; // 远端断开 -> 移除列表项

'''

# 生命周期：initState 订阅断开通知，dispose 取消
_LIFECYCLE_INIT_OLD = r'''    Get.put<IDTextEditingController>(_idController);
    windowManager.addListener(this);
  }'''
_LIFECYCLE_INIT_NEW = r'''    Get.put<IDTextEditingController>(_idController);
    windowManager.addListener(this);
    // gcmvp: 订阅远端断开事件，连上的会话关闭后自动从连接列表移除
    _gcmvpDisconnectSub = _gcmvpDisconnectCtl.stream.listen((baseId) {
      if (!mounted) return;
      setState(() {
        _gcmvpConns.removeWhere((c) => c.id == baseId);
      });
    });
  }'''

_LIFECYCLE_DISPOSE_OLD = r'''    _idController.dispose();
    windowManager.removeListener(this);
    _allPeersLoader.clear();'''
_LIFECYCLE_DISPOSE_NEW = r'''    _idController.dispose();
    windowManager.removeListener(this);
    _gcmvpDisconnectSub?.cancel();
    _allPeersLoader.clear();'''

# build() 顶部 Row：把当前连接列表放到远程 ID 输入框右侧（2026-12-12 调整）。
# 官网地址本 PeerTabPage 已恢复，不能再用旧方案占用下方空白区。
_TOPROW_OLD = r'''            Row(
              children: [
                Flexible(child: _buildRemoteIDTextField(context)),
              ],
            ).marginOnly(top: 22),'''

_TOPROW_NEW = r'''            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Flexible(child: _buildRemoteIDTextField(context)),
                const SizedBox(width: 12),
                // gcmvp: 当前连接列表移到远程输入框右侧（不遮挡官网地址本）
                SizedBox(
                  width: 340,
                  height: 190,
                  child: Container(
                    padding: const EdgeInsets.all(6),
                    decoration: BoxDecoration(
                      borderRadius: BorderRadius.circular(13),
                      border: Border.all(
                          color: Theme.of(context).colorScheme.background),
                    ),
                    child: _gcmvpBuildConnList(),
                  ),
                ),
              ],
            ).marginOnly(top: 22),'''

# onConnect：装饰 id + 记录连接
_ONCONNECT_OLD = r'''    var id = _idController.id;
    connect(context, id,
        isFileTransfer: isFileTransfer,
        isViewCamera: isViewCamera,
        isTerminal: isTerminal,
        isTcpTunneling: isTcpTunneling);
  }'''

_ONCONNECT_NEW = r'''    var id = _idController.id;
    // gcmvp: 按下拉框选定服务器拼 id@host，并记录到连接列表
    final rawId = id.replaceAll(' ', '').split('@').first;
    final decoratedId = _gcmvpDecorateId(rawId, _gcmvpSelectedServer);
    setState(() {
      final existing = _gcmvpConns.indexWhere((c) => c.id == rawId);
      if (existing >= 0) {
        _gcmvpConns[existing].serverIdx = _gcmvpSelectedServer;
        _gcmvpConns[existing].targetIdx =
            (_gcmvpSelectedServer == 0 ? 1 : 0);
      } else {
        _gcmvpConns.add(_GcmvpConn(id: rawId, serverIdx: _gcmvpSelectedServer));
      }
    });
    connect(context, decoratedId,
        isFileTransfer: isFileTransfer,
        isViewCamera: isViewCamera,
        isTerminal: isTerminal,
        isTcpTunneling: isTcpTunneling);
  }'''

# 面板 widget + 服务器下拉框：插到 onConnect 方法之前（build 之后）
_PANEL_METHODS = r'''  // gcmvp: 发起连接按钮旁的服务器选择下拉框
  Widget _gcmvpBuildServerDropdown() {
    return SizedBox(
      width: 92,
      height: 28,
      child: DropdownButton<int>(
        value: _gcmvpSelectedServer,
        isExpanded: true,
        underline: const SizedBox(),
        items: [
          for (var i = 0; i < _gcmvpServers.length; i++)
            DropdownMenuItem<int>(
              value: i,
              child: Text(_gcmvpServers[i].alias,
                  style: const TextStyle(fontSize: 12)),
            ),
        ],
        onChanged: (v) {
          if (v != null) setState(() => _gcmvpSelectedServer = v);
        },
      ),
    );
  }

  // gcmvp: 连接列表面板（顶部标题 + 刷新按钮，下面是每行连接）
  Widget _gcmvpBuildConnList() {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
          child: Row(
            children: [
              const Text('当前连接列表',
                  style: TextStyle(fontSize: 13, color: Colors.grey)),
              const Spacer(),
              SizedBox(
                height: 26,
                child: TextButton.icon(
                  onPressed: _gcmvpRefreshConns,
                  icon: const Icon(Icons.refresh, size: 14),
                  label: const Text('刷新', style: TextStyle(fontSize: 12)),
                ),
              ),
            ],
          ),
        ),
        Expanded(
          child: _gcmvpConns.isEmpty
              ? const Center(
                  child: Text('暂无连接',
                      style: TextStyle(fontSize: 13, color: Colors.grey)))
              : ListView.builder(
                  itemCount: _gcmvpConns.length,
                  itemBuilder: (context, index) {
                    final conn = _gcmvpConns[index];
                    return Padding(
                      padding: const EdgeInsets.symmetric(
                          vertical: 4, horizontal: 12),
                      child: Row(
                        children: [
                          Expanded(
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(conn.id,
                                    style: const TextStyle(fontSize: 13),
                                    overflow: TextOverflow.ellipsis),
                                Text('当前: ${_gcmvpServers[conn.serverIdx].alias}',
                                    style: const TextStyle(
                                        fontSize: 11, color: Colors.grey)),
                              ],
                            ),
                          ),
                          DropdownButton<int>(
                            value: conn.targetIdx,
                            items: [
                              for (var i = 1; i < _gcmvpServers.length; i++)
                                DropdownMenuItem<int>(
                                  value: i,
                                  child: Text(_gcmvpServers[i].alias,
                                      style: const TextStyle(fontSize: 11)),
                                ),
                            ],
                            onChanged: (v) {
                              if (v != null) setState(() => conn.targetIdx = v);
                            },
                          ),
                          TextButton(
                            onPressed: () =>
                                _gcmvpSwitchServer(conn, conn.targetIdx),
                            child: const Text('切换',
                                style: TextStyle(fontSize: 12)),
                          ),
                        ],
                      ),
                    );
                  },
                ),
        ),
      ],
    );
  }

  // gcmvp: 刷新列表 = 问远端窗口要当前真实 tab 列表（逗号分隔的完整 key），
  // 面板里已不在远端 tab 中的项删掉。纯 Dart，用现成 kWindowEventGetRemoteList。
  Future<void> _gcmvpRefreshConns() async {
    final res = await rustDeskWinManager.call(
      WindowType.RemoteDesktop,
      kWindowEventGetRemoteList,
      null,
    );
    if (!mounted) return;
    final raw = res.result;
    setState(() {
      if (raw == null || raw.toString().isEmpty) {
        // 没有远端窗口 / 远端没有任何 tab：全部清空
        _gcmvpConns.clear();
        return;
      }
      final activeIds = <String>{
        for (final key in raw.toString().split(','))
          if (key.isNotEmpty) key.split('@').first,
      };
      _gcmvpConns.removeWhere((c) => !activeIds.contains(c.id));
    });
  }

  // gcmvp: 切换某条连接的服务器 = 关旧会话 + 用 id@新服务器重连
  Future<void> _gcmvpSwitchServer(_GcmvpConn conn, int newIdx) async {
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
  }

'''

# 连接按钮行：在 Connect 按钮前插入服务器下拉框
_BUTTON_OLD = r'''              child: Row(mainAxisAlignment: MainAxisAlignment.end, children: [
                SizedBox(
                  height: 28.0,
                  child: ElevatedButton(
                    onPressed: () {
                      onConnect();
                    },
                    child: Text(translate("Connect")),
                  ),
                ),'''

_BUTTON_NEW = r'''              child: Row(mainAxisAlignment: MainAxisAlignment.end, children: [
                _gcmvpBuildServerDropdown(),
                const SizedBox(width: 6),
                SizedBox(
                  height: 28.0,
                  child: ElevatedButton(
                    onPressed: () {
                      onConnect();
                    },
                    child: Text(translate("Connect")),
                  ),
                ),'''


def apply(edit_fn, insert_before_fn, log_fn):
    path = "flutter/lib/desktop/pages/connection_page.dart"

    # 把公钥占位符替换成 server-config.json 里的实际值（与 Rust 内置同源）
    helpers = _HELPERS.replace("__GCMVP_PUBKEY__", _GCMVP_KEY)
    if not _GCMVP_KEY:
        log_fn("WARN: server-config.json 无 key，指定服务器连接会因缺 ?key= 失败")

    # 0) 补 import：WindowType / rustDeskWinManager 来自 multi_window_manager.dart，
    #    Dart 的 import 不传递，必须本文件直接导入。
    edit_fn(path, [(
        "import '../../models/platform_model.dart';",
        "import '../../models/platform_model.dart';\n"
        "import '../../utils/multi_window_manager.dart';",
        "gcmvp 多服务器面板：导入 multi_window_manager（WindowType 等）",
    )])

    # 1) helper 类：插到 class ConnectionPage 之前
    insert_before_fn(
        path,
        "class ConnectionPage extends StatefulWidget {",
        helpers,
        "gcmvp 多服务器面板：helper 类与服务器别名表（含 ?key= 公钥）",
        sentinel="// ==================== gcmvp 多服务器面板（B 档）BEGIN",
    )

    # 2) State 字段
    edit_fn(path, [(
        "  final _menuOpen = false.obs;\n",
        _STATE_FIELDS,
        "gcmvp 多服务器面板：State 字段",
    )])

    # 2b) 生命周期：订阅/取消断开通知
    edit_fn(path, [
        (_LIFECYCLE_INIT_OLD, _LIFECYCLE_INIT_NEW,
         "gcmvp 多服务器面板：initState 订阅断开通知"),
        (_LIFECYCLE_DISPOSE_OLD, _LIFECYCLE_DISPOSE_NEW,
         "gcmvp 多服务器面板：dispose 取消断开订阅"),
    ])

    # 3) build 顶部 Row：连接列表放到远程输入框右侧
    edit_fn(path, [(
        _TOPROW_OLD,
        _TOPROW_NEW,
        "gcmvp 多服务器面板：连接列表移到远程输入框右侧",
    )])

    # 4) onConnect 装饰 id + 记录
    edit_fn(path, [(
        _ONCONNECT_OLD,
        _ONCONNECT_NEW,
        "gcmvp 多服务器面板：发起连接记录服务器",
    )])

    # 5) 面板方法：插到 onConnect 注释之前
    insert_before_fn(
        path,
        "  /// Callback for the connect button.",
        _PANEL_METHODS,
        "gcmvp 多服务器面板：列表与切换方法",
        sentinel="  Widget _gcmvpBuildConnList() {",
    )

    # 6) 连接按钮行加服务器下拉框
    edit_fn(path, [(
        _BUTTON_OLD,
        _BUTTON_NEW,
        "gcmvp 多服务器面板：连接按钮旁加服务器下拉框",
    )])
