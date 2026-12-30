'use strict';
// ============================================================================
// AsrDirect aiassist_hook.js (v1.0.0) — 合并自 ResolveAIAssist agent.js v0.1.5
// Frida 钩子（DaVinci Resolve Studio 21.2.2），由 core/direct_agent.js 在同一个
// session 里作为独立 script 加载（与 direct_hook.js 互不影响）。
//
// 作用一：让 Resolve 的「设置 AI 助手...」(Setup AI Assistants) 原生支持
//   - WorkBuddy AI   (~/.workbuddy-ai/mcp.json)
//   - WorkBuddy      (~/.workbuddy/mcp.json)
//   - MiniMax Code   (~/.minimax/mcp.json)
//
// 原理（REA 静态分析结论，RVA 相对 Resolve.exe 模块基址）：
//   0x5675f00  FUN_145675f00  「Setup AI Assistants」菜单处理函数
//   0xf7d9b0   FUN_140f7d9b0  结果提示框 (parent, title, QStringList*, message)
//   0x5679190  FUN_145679190  JSON 写入器：mcpServers.davinci_resolve = {command, args:[]}
// 本脚本不改 Resolve.exe 文件，只在进程内：
//   1) hook 菜单处理函数：返回时按官方写入器语义把 davinci_resolve 条目合并进三个 mcp.json；
//   2) hook 结果提示框：把三个助手名字追加进传入的 QStringList，并把标题/正文
//      统一替换为中文文案（不走 QObject::tr，官方中文包未翻译正文）。
//   3) hook 原生删除动作并只发事件给 direct_agent（追加到 state/subsync.events.jsonl，由 daemon 字幕联动线程处理）：
//      - 0x232b390  Ripple Delete（Delete 键，波纹删除）：原生已同步删除/裁剪/前移字幕，只记录不重复处理；
//      - 0x2394710  Delete clips（Backspace，普通删除留空隙）：原生不动字幕，同步删除/裁剪区间内字幕。
//      - 0x1c58d50  Trim Start to Playhead（菜单「修剪起点到播放头」）动作槽：原生不改字幕，同步删除/裁剪被裁掉区间内字幕；
//      - 0x1c58e20  Trim End to Playhead（菜单「修剪终点到播放头」）动作槽：同上。
//      - v1.0.0：QAction::activate 探针改为识别「Trim Start / Trim End」动作文本（快捷键 Shift+[ / Shift+]
//        走 QAction::activate，不经过上面两个菜单槽），命中时同样发 trim 事件。
//    （两个 trim 槽由 0x1c55920 动作注册函数 connectImpl 到 QAction::triggered，见 REA 记录 §16）
// ============================================================================

var VERSION = '1.0.6';
var MODULE_NAME = 'Resolve.exe';
var RVA = {
  setupHandler: 0x5675f00,
  messageBox: 0xf7d9b0,
  listAppend: 0xed12d0,
  rippleDelete: 0x232b390,  // FUN_14232b390 「Ripple Delete clips」原生波纹删除实现（Delete 键）
  plainDelete: 0x2394710,   // FUN_142394710 「Delete clips」普通删除实现（Backspace，留空隙）
  trimStart: 0x1c58d50,     // FUN_141c58d50 「Trim Start to Playhead」QAction triggered 槽（Shift+[）
  trimEnd: 0x1c58e20        // FUN_141c58e20 「Trim End to Playhead」QAction triggered 槽（Shift+]）
};
// 21.2.2 入口字节指纹（用于版本门禁，不匹配则拒绝挂载）
var FP = {
  setupHandler: '48895c2408488974241048897c24184c8964242055415641',
  messageBox: '48895c2408488974241048897c24185541564157488bec48',
  listAppend: '48895c241048894c2408574883ec20488bfa488bd9488b01',
  rippleDelete: '488bc4488950104889480855535657415441554156415748',
  plainDelete: '405355565741564883ec60450fb6f0488bfa488bf133edc7',
  trimStart: '4883ec284c8bc285c9743183f9017542e87bc12dff488bc8',
  trimEnd: '4883ec284c8bc285c9743483f9017545e8abc02dff488bc8'
};

// 弹框文案：全中文（标题与正文），不再走 QObject::tr（官方中文包未翻译正文）
var MSG_CONFIGURED_TITLE = '已配置 AI 助手';
var MSG_CONFIGURED_TEXT = 'DaVinci Resolve MCP 服务器已添加到以下 AI 助手，请重启这些助手使更改生效。';

function log(msg) {
  try { send({ t: 'log', m: String(msg), ts: Date.now() }); } catch (e) {}
}

function hexBytes(ptr, n) {
  var out = '';
  var b = ptr.readByteArray(n);
  var u = new Uint8Array(b);
  for (var i = 0; i < u.length; i++) {
    var h = u[i].toString(16);
    out += (h.length < 2 ? '0' : '') + h;
  }
  return out;
}

// ---------- Win32 helpers ----------
var k32 = Process.getModuleByName('kernel32.dll');
var fnGetEnv = new NativeFunction(k32.findExportByName('GetEnvironmentVariableW'), 'uint32', ['pointer', 'pointer', 'uint32']);
var fnGetAttrs = new NativeFunction(k32.findExportByName('GetFileAttributesW'), 'uint32', ['pointer']);
var fnMoveFileEx = new NativeFunction(k32.findExportByName('MoveFileExW'), 'int', ['pointer', 'pointer', 'uint32']);
var fnDeleteFile = new NativeFunction(k32.findExportByName('DeleteFileW'), 'int', ['pointer']);

function getEnv(name) {
  var buf = Memory.alloc(2048);
  var n = fnGetEnv(Memory.allocUtf16String(name), buf, 1024);
  return n > 0 ? buf.readUtf16String() : '';
}
function attrsOf(p) {
  try { return fnGetAttrs(Memory.allocUtf16String(p)); } catch (e) { return 0xffffffff; }
}
function isDir(p) {
  var a = attrsOf(p);
  return a !== 0xffffffff && (a & 0x10) !== 0;
}
function fileExists(p) {
  var a = attrsOf(p);
  return a !== 0xffffffff && (a & 0x10) === 0;
}
function moveReplace(src, dst) {
  // MOVEFILE_REPLACE_EXISTING(1) | MOVEFILE_WRITE_THROUGH(8)
  return fnMoveFileEx(Memory.allocUtf16String(src), Memory.allocUtf16String(dst), 1 | 8) !== 0;
}

// ---------- 目标客户端定义 ----------
function buildTargets(home) {
  return [
    {
      key: 'workbuddy-ai', name: 'WorkBuddy AI', style: 'plain',
      dir: home + '\\.workbuddy-ai', cfg: home + '\\.workbuddy-ai\\mcp.json'
    },
    {
      key: 'workbuddy', name: 'WorkBuddy', style: 'plain',
      dir: home + '\\.workbuddy', cfg: home + '\\.workbuddy\\mcp.json'
    },
    {
      key: 'minimax', name: 'MiniMax Code', style: 'minimax',
      dir: home + '\\.minimax', cfg: home + '\\.minimax\\mcp.json'
    }
  ];
}

function buildEntry(style, mcpExe) {
  if (style === 'minimax') {
    return {
      type: 'stdio',
      enabled: true,
      configured: true,
      builtin: false,
      timeout: 300000,
      description: 'DaVinci Resolve Studio MCP server (Blackmagic)',
      command: mcpExe,
      args: []
    };
  }
  // 与官方 FUN_145679190 写入器完全一致：{"command": <ResolveMCP.exe>, "args": []}
  return { command: mcpExe, args: [] };
}

function readTextSafe(path) {
  try { return File.readAllText(path); } catch (e) { return null; }
}

function writeTextAtomic(path, text) {
  var tmp = path + '.tmp-asrdirect';
  File.writeAllText(tmp, text);
  if (!moveReplace(tmp, path)) {
    try { fnDeleteFile(Memory.allocUtf16String(tmp)); } catch (e) {}
    throw new Error('MoveFileEx failed for ' + path);
  }
}

function backupOnce(path) {
  var bak = path + '.bak-asrdirect';
  if (!fileExists(bak) && fileExists(path)) {
    try {
      var bytes = File.readAllBytes(path);
      File.writeAllBytes(bak, bytes);
    } catch (e) {
      log('WARN backup failed for ' + path + ': ' + e);
    }
  }
}

function backupCorrupt(path, text) {
  try {
    var bak = path + '.corrupt-' + Date.now();
    File.writeAllText(bak, text);
    log('WARN corrupt JSON backed up to ' + bak);
  } catch (e) {}
}

// 合并写入一个客户端；返回 true 表示成功写入
function configureOne(t, mcpExe) {
  if (!isDir(t.dir)) {
    log('SKIP ' + t.name + ': dir not found (' + t.dir + ')');
    return false;
  }
  var text = fileExists(t.cfg) ? readTextSafe(t.cfg) : null;
  var doc = {};
  if (text !== null && text !== undefined) {
    var clean = text.replace(/^\uFEFF/, '');
    if (clean.trim() !== '') {
      try {
        var parsed = JSON.parse(clean);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          doc = parsed;
        } else {
          // 现有文件不是 JSON 对象：备份后中止写入，绝不拿空对象覆盖用户的其他 MCP 条目
          backupCorrupt(t.cfg, text);
          log('WARN ' + t.name + ': existing config is not a JSON object, abort write (file kept)');
          return false;
        }
      } catch (e) {
        log('WARN ' + t.name + ': existing config is not valid JSON (' + e + '), backing up and aborting write');
        backupCorrupt(t.cfg, text);
        return false;
      }
    }
  }
  if (!doc.mcpServers || typeof doc.mcpServers !== 'object' || Array.isArray(doc.mcpServers)) {
    doc.mcpServers = {};
  }
  var prev = doc.mcpServers['davinci_resolve'];
  doc.mcpServers['davinci_resolve'] = buildEntry(t.style, mcpExe);
  var out = JSON.stringify(doc, null, 2) + '\n';
  backupOnce(t.cfg);
  writeTextAtomic(t.cfg, out);
  log('OK ' + t.name + ': wrote ' + t.cfg + ' (davinci_resolve -> ' + mcpExe + ', ' +
      (prev ? 'updated' : 'added') + ')');
  return true;
}

function configureAll() {
  var home = getEnv('USERPROFILE');
  if (!home) { log('ERR USERPROFILE not found'); return { names: [], mcpExe: '', home: '' }; }
  var mainPath = Process.mainModule.path;
  var idx = mainPath.lastIndexOf('\\');
  var appDir = idx > 0 ? mainPath.substring(0, idx) : mainPath;
  var mcpExe = appDir + '\\ResolveMCP.exe';
  if (!fileExists(mcpExe)) {
    log('ERR MCP server missing: ' + mcpExe);
    return { names: [], mcpExe: mcpExe, home: home };
  }
  var targets = buildTargets(home);
  var names = [];
  for (var i = 0; i < targets.length; i++) {
    try {
      if (configureOne(targets[i], mcpExe)) names.push(targets[i].name);
    } catch (e) {
      log('ERR ' + targets[i].name + ': ' + e + ' ' + (e && e.stack ? e.stack : ''));
    }
  }
  log('configure done: ' + (names.length ? names.join(', ') : '(none)'));
  return { names: names, mcpExe: mcpExe, home: home };
}

// ---------- Qt helpers (Qt5Core.dll) ----------
var qt = Process.getModuleByName('Qt5Core.dll');
function qtExport(name) {
  var a = qt.findExportByName(name);
  if (!a) throw new Error('Qt5Core export missing: ' + name);
  return a;
}
var fnFromUtf8 = new NativeFunction(qtExport('?fromUtf8@QString@@SA?AV1@PEBDH@Z'), 'void', ['pointer', 'pointer', 'int']);
var fnAssign = new NativeFunction(qtExport('??4QString@@QEAAAEAV0@AEBV0@@Z'), 'pointer', ['pointer', 'pointer']);
var fnDtor = new NativeFunction(qtExport('??1QString@@QEAA@XZ'), 'void', ['pointer']);
// Resolve 内部 QStringList::append(const QString&) 包装（FUN_140ed12d0）：
// 比直接调 Qt5Core 的 QListData::append 更贴合 Resolve 自己的 QStringList 使用方式。
var fnListAppend = new NativeFunction(Process.getModuleByName(MODULE_NAME).base.add(RVA.listAppend), 'void', ['pointer', 'pointer']);

// 构造一个临时 QString（返回 8 字节缓冲指针，内含 QString::d）
function makeQString(str) {
  var buf = Memory.alloc(8);
  fnFromUtf8(buf, Memory.allocUtf8String(str), -1);
  return buf;
}
// 把临时 QString 赋值给 *dstPtr（QString 对象地址），随后释放临时对象
function assignQString(dstPtr, tmp) {
  fnAssign(dstPtr, tmp);
  fnDtor(tmp);
}
// 在 QStringList* 上追加一个 QString（把临时 QString 的引用转交给列表，不析构）
function appendQStringToList(listPtr, tmp) {
  fnListAppend(listPtr, tmp); // listPtr = &QStringList, tmp = &QString
}

function listCount(listPtr) {
  try {
    var d = listPtr.readPointer();
    if (d.isNull()) return 0;
    var begin = d.add(8).readS32();
    var end = d.add(12).readS32();
    return end - begin;
  } catch (e) { return 0; }
}

// ---------- 版本指纹门禁 ----------
function verifyFingerprint(base) {
  // 读入口字节可能因模块布局异常抛错：一律判为不匹配，让脚本走 ABORT 分支而不是加载失败
  try {
    var ok = true;
    var gotH = hexBytes(base.add(RVA.setupHandler), 24);
    if (gotH !== FP.setupHandler) { ok = false; log('ERR fingerprint mismatch @0x5675f00: ' + gotH); }
    var gotM = hexBytes(base.add(RVA.messageBox), 24);
    if (gotM !== FP.messageBox) { ok = false; log('ERR fingerprint mismatch @0xf7d9b0: ' + gotM); }
    var gotA = hexBytes(base.add(RVA.listAppend), 24);
    if (gotA !== FP.listAppend) { ok = false; log('ERR fingerprint mismatch @0xed12d0: ' + gotA); }
    return ok;
  } catch (e) {
    log('ERR fingerprint check failed: ' + e);
    return false;
  }
}

// ---------- 安装 hooks ----------
// 注意：FUN_145675f00 内部是「检测 → 写配置 → 弹结果框(模态 exec) → 返回」，
// 结果框是在处理函数返回之前弹出的，所以配置写入与列表注入必须发生在
// 结果框函数 FUN_140f7d9b0 的 onEnter（而不是菜单处理函数的 onLeave）。
var mod = Process.getModuleByName(MODULE_NAME);
var base = mod.base;
var handlerState = null; // { tid, ts }

if (!verifyFingerprint(base)) {
  log('ABORT: Resolve.exe 版本/指纹不匹配，未安装任何 hook（仅支持 21.2.2）');
} else {
  log('fingerprint OK, Resolve.exe base=' + base + ', pid=' + Process.id + ', aiassist v' + VERSION);

  Interceptor.attach(base.add(RVA.setupHandler), {
    onEnter: function () {
      handlerState = { tid: Process.getCurrentThreadId(), ts: Date.now() };
    },
    onLeave: function () {
      handlerState = null;
    }
  });

  Interceptor.attach(base.add(RVA.messageBox), {
    onEnter: function (args) {
      if (!handlerState) return;
      if (Process.getCurrentThreadId() !== handlerState.tid) return;
      if (Date.now() - handlerState.ts > 15000) { handlerState = null; return; }
      handlerState = null; // 一次菜单点击只处理一次
      try {
        var res = configureAll();
        var names = (res && res.names) ? res.names : [];
        if (!names.length) return;
        var titlePtr = args[1];
        var listPtr = args[2];
        var msgPtr = args[3];
        var count = listCount(listPtr);
        log('dialog hook: builtin count=' + count + ', injecting [' + names.join(', ') + ']');
        // 弹框文案全中文：直接用中文串（QString::fromUtf8），不依赖 tr 翻译；
        // 无论原列表是否为空都替换（弹框里一定会列出我们注入的三个助手）。
        assignQString(titlePtr, makeQString(MSG_CONFIGURED_TITLE));
        assignQString(msgPtr, makeQString(MSG_CONFIGURED_TEXT));
        for (var i = 0; i < names.length; i++) {
          appendQStringToList(listPtr, makeQString(names[i]));
        }
        log('dialog hook: injected, new count=' + listCount(listPtr));
      } catch (e) {
        log('ERR dialog inject: ' + e + ' ' + (e && e.stack ? e.stack : ''));
      }
    }
  });

  // ---- 字幕联动：hook 原生删除动作（只发事件，不改参数、不解引用指针）----
  // onEnter 在每次调用的独立 this 上记线程/时间（不用闭包共享变量，避免多线程并发互相覆盖），
  // onLeave 且返回值非 0（删除成功）时发 delete 事件；
  // 真正的字幕处理由 direct_agent.js 追加到 state/subsync.events.jsonl，daemon 字幕联动线程（Resolve 脚本 API）完成。
  function installDeleteHook(rva, fp, kind, label) {
    var got = hexBytes(base.add(rva), 24);
    if (got !== fp) {
      log('WARN ' + kind + 'Delete fingerprint mismatch @0x' + rva.toString(16) + ': ' + got +
          ' -> ' + kind + ' 字幕联动 hook 未安装（AI 助手功能不受影响）');
      return;
    }
    Interceptor.attach(base.add(rva), {
      onEnter: function () {
        this.adCtx = { tid: Process.getCurrentThreadId(), ts: Date.now() };
      },
      onLeave: function (ret) {
        try {
          var ctx = this.adCtx;
          this.adCtx = null;
          if (!ctx || ctx.tid !== Process.getCurrentThreadId()) return;
          if (ret.isNull()) return;
          log('delete hook: native ' + kind + ' delete done, notify host');
          send({ t: 'event', name: 'delete', kind: kind, ts: Date.now() });
        } catch (e) {
          log('ERR ' + kind + ' delete hook: ' + e);
        }
      }
    });
    log(label + ' hook installed @0x' + rva.toString(16));
  }

  installDeleteHook(RVA.rippleDelete, FP.rippleDelete, 'ripple', 'rippleDelete');
  installDeleteHook(RVA.plainDelete, FP.plainDelete, 'plain', 'plainDelete');

  // ---- 字幕联动：hook Trim Start/End to Playhead 动作槽（Shift+[ / Shift+]）----
  // 槽函数入口时原生 trim 尚未执行（onEnter），只发事件；worker 收到后轮询时间线直到
  // 选中片段区间变化，算出被裁掉的区间再同步字幕（不在此处读写任何参数/指针）。
  function installTrimHook(rva, fp, kind, label) {
    var got = hexBytes(base.add(rva), 24);
    if (got !== fp) {
      log('WARN trim ' + kind + ' fingerprint mismatch @0x' + rva.toString(16) + ': ' + got +
          ' -> ' + label + ' 字幕联动 hook 未安装');
      return;
    }
    Interceptor.attach(base.add(rva), {
      onEnter: function () {
        try {
          log('trim hook: ' + label + ' triggered, notify host');
          send({ t: 'event', name: 'trim', kind: kind, ts: Date.now() });
        } catch (e) {
          log('ERR ' + label + ' trim hook: ' + e);
        }
      }
    });
    log(label + ' hook installed @0x' + rva.toString(16));
  }

  installTrimHook(RVA.trimStart, FP.trimStart, 'start', 'trimStart');
  installTrimHook(RVA.trimEnd, FP.trimEnd, 'end', 'trimEnd');

  // ---- QAction::activate 探针（v1.0.0）：识别 Shift+[ / Shift+]（Trim Start / Trim End）----
  // 背景：0x1c58d50 / 0x1c58e20 只被侧栏 Trim 菜单按钮（0x1c55920）连接，快捷键走 QAction::activate。
  // 这里 hook Qt5Widgets.dll 的 QAction::activate(ActionEvent)，event==0(Trigger) 时读 QAction::text()：
  //   - 文本匹配 Trim Start / Trim End（含中文「修剪起点/终点」）→ 发 trim 事件（与菜单槽同一通道）；
  //   - 其它动作直接忽略（播放/切换等动作也会走 activate，不记日志避免刷屏）。
  // ABI（21.2.2 实测 prologue: mov [rsp+0x10], rdx ; ... ; mov rbx, rdx）：
  //   sret：rcx=返回的 QString 缓冲，rdx=this（QAction*）。
  var TRIMPROBE_ON = true;
  function installTrimProbe() {
    try {
      var w = Process.findModuleByName('Qt5Widgets.dll');
      if (!w) { log('trimprobe: Qt5Widgets.dll not loaded, skip'); return; }
      var act = w.findExportByName('?activate@QAction@@QEAAXW4ActionEvent@1@@Z');
      var txt = w.findExportByName('?text@QAction@@QEBA?AVQString@@XZ');
      if (!act) { log('trimprobe: QAction::activate export not found, skip'); return; }
      var fnText = txt ? new NativeFunction(txt, 'void', ['pointer', 'pointer']) : null;
      var probeBuf = Memory.alloc(16);   // 复用缓冲：QAction::activate 是高频路径，不再每次 alloc
      function qactionText(a) {
        if (!fnText) return '';
        try {
          probeBuf.writePointer(ptr(0));
          fnText(probeBuf, a);          // sret: rcx=buf, rdx=this
          var d = probeBuf.readPointer();
          if (d.isNull()) return '';
          var size = d.add(4).readS32();
          var off = d.add(16).readS64();
          if (size <= 0 || size > 4096) return '';
          return d.add(off.toNumber()).readUtf16String(size);
        } catch (e) {
          if (!qactionText._warned) { qactionText._warned = true; log('trimprobe text ERR: ' + e); }
          return '';
        }
      }
      var trimRe = /trim\s*(start|end)|修剪(起点|终点|开始|结束)|裁剪(起点|终点|开始|结束)/i;
      var dbg = 0;
      Interceptor.attach(act, {
        onEnter: function (args) {
          try {
            var ev = args[1].toInt32();
            if (ev !== 0) return;  // 0=Trigger, 1=Hover, 2=Toggle
            var t = qactionText(args[0]);
            if (!t) return;
            if (dbg < 5) { dbg++; log('trimprobe: action "' + t + '"'); }
            var m = trimRe.exec(t);
            if (!m) return;
            var kind = /end|终|结束/i.test(m[0]) ? 'end' : 'start';
            log('trimprobe: QAction "' + t + '" -> send trim-' + kind);
            send({ t: 'event', name: 'trim', kind: kind, ts: Date.now() });
          } catch (e) { log('trimprobe ERR: ' + e); }
        }
      });
      log('trimprobe: QAction::activate hooked @' + act);
    } catch (e) {
      log('trimprobe install ERR: ' + e);
    }
  }
  if (TRIMPROBE_ON) installTrimProbe();

  log('hooks installed');
}

rpc.exports = {
  status: function () {
    return {
      pid: Process.id,
      base: base.toString(),
      fpOk: verifyFingerprint(base),
      frida: Frida.version
    };
  },
  run: function () {
    // 仅用于自检：直接执行配置写入（不依赖菜单点击）
    return configureAll();
  }
};
