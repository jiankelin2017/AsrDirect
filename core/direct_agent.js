'use strict';
// AsrDirect 直接注入代理：由守护进程启动，自动 attach 到 Resolve.exe 并加载 direct_hook.js。
// 协议：state/direct.cmd.json（宿主写命令） → Frida RPC；state/direct.state.json（状态/事件）。
// 用法: node direct_agent.js [frida模块路径] [--keep]
const fs = require('fs');
const path = require('path');
const ROOT = path.resolve(__dirname, '..');
const STATE_DIR = path.join(ROOT, 'state');
const LOG_DIR = path.join(ROOT, 'logs');
const PID_FILE = path.join(STATE_DIR, 'direct.pid');
const STOP_FILE = path.join(STATE_DIR, 'direct.stop');
const CMD_FILE = path.join(STATE_DIR, 'direct.cmd.json');
const STATE_FILE = path.join(STATE_DIR, 'direct.state.json');
// 2026-12-30 17:40：「保留标点符号」复选框指针的独立持久化文件。
// direct_inject.stop()/ensure() 每次重启都会删掉 direct.state.json（为了宿主面板不显示旧状态），
// 导致 qsetLast 永远读不回去、RESTOREQSET 从未执行过。这里改用不会被清理的 sidecar 文件。
const QSET_FILE = path.join(STATE_DIR, 'qset_last.json');
const STICKY_FILE = path.join(STATE_DIR, 'sticky_prep.json');
const DAEMON_PID_FILE = path.join(STATE_DIR, 'daemon.pid');
const INJ_DIR = path.join(STATE_DIR, 'inject_words');
const STRIP_FLAG = path.join(STATE_DIR, 'strip.set');
const TRANSCRIBE_FLAG = path.join(STATE_DIR, 'transcribe.set');
const CONFIG_FILE = path.join(ROOT, 'config.json');
const LOG_FILE = path.join(LOG_DIR, 'direct_agent.log');
const HOOK_FILE = path.join(__dirname, 'direct_hook.js');
const AIASSIST_HOOK_FILE = path.join(__dirname, 'aiassist_hook.js');
const SUBSYNC_EVENTS_FILE = path.join(STATE_DIR, 'subsync.events.jsonl');   // 字幕联动事件（daemon 读）
const AGENT_VERSION = '1.0.6';

function isValidBlobPtr(s) {
  return typeof s === 'string' && /^0x[0-9a-fA-F]+$/.test(s);
}
function isUnderInjDir(p) {
  try {
    if (!p) return false;
    const base0 = path.resolve(INJ_DIR);
    const abs = path.resolve(String(p));
    // 先做字面检查（目标可能还没落盘）
    const rel = path.relative(base0, abs);
    if (!rel || rel.startsWith('..') || path.isAbsolute(rel)) return false;
    // ★ 再用 realpath 消解 junction/符号链接：避免 state/inject_words 被目录联接指向目录外
    let base = base0;
    try { base = fs.realpathSync(base0); } catch (e) { return false; }
    let real = '';
    try {
      real = fs.realpathSync(abs);
    } catch (e) {
      try { real = path.join(fs.realpathSync(path.dirname(abs)), path.basename(abs)); } catch (e2) { return false; }
    }
    const rr = path.relative(base, real);
    return !!rr && !rr.startsWith('..') && !path.isAbsolute(rr);
  } catch (e) {
    return false;
  }
}

function findFrida() {
  const cands = [];
  if (process.argv[2]) cands.push(process.argv[2]);
  if (process.env.ASRDIRECT_FRIDA_MODULE) cands.push(process.env.ASRDIRECT_FRIDA_MODULE);
  cands.push(path.join(ROOT, 'node', 'node_modules', 'frida'));
  const local = process.env.LOCALAPPDATA || '';
  if (local) {
    cands.push(path.join(local, 'hermes', 'node', 'node_modules', 'rea-agents', 'node_modules', 'frida'));
    cands.push(path.join(local, 'hermes', 'node', 'node_modules', 'frida'));
    cands.push(path.join(local, 'Programs', 'nodejs', 'node_modules', 'frida'));
  }
  const pf = process.env.ProgramFiles || 'C:/Program Files';
  cands.push(path.join(pf, 'nodejs', 'node_modules', 'frida'));
  try { cands.push(require.resolve('frida')); } catch (e) {}
  for (const p of cands) {
    try {
      if (!p) continue;
      if (fs.existsSync(path.join(p, 'package.json'))) return p;
      if (p.endsWith('.js') && fs.existsSync(p)) return p;
    } catch (e) {}
  }
  return cands[0] || '';
}
const fridaPath = findFrida();
const keep = process.argv.indexOf('--keep') >= 0;
const TICK_MS = 150;
const DAEMON_GRACE_MS = 30000;

let lastRotateCheck = 0;
let logStatSkips = 0;
function log(msg) {
  try {
    fs.mkdirSync(LOG_DIR, { recursive: true });
    // 热路径上每条事件都 statSync 一次太浪费：5 秒查一次轮转（或每 200 条兜一次）
    const nowL = Date.now();
    if (nowL - lastRotateCheck > 5000 || ++logStatSkips > 200) {
      lastRotateCheck = nowL; logStatSkips = 0;
      try {
        const st = fs.statSync(LOG_FILE);
        if (st.size > 2 * 1024 * 1024) {
          try { fs.rmSync(LOG_FILE + '.1', { force: true }); } catch (e) {}
          fs.renameSync(LOG_FILE, LOG_FILE + '.1');
        }
      } catch (e) {}
    }
    fs.appendFileSync(LOG_FILE, '[' + new Date().toISOString() + '] ' + msg + '\n', 'utf8');
  } catch (e) {}
}
// 高频重复事件（进度/标签/探针）节流写日志：同一内容 1.5 秒内只落一行（状态照常更新）
const NOISY_EVENTS = { qbar: 1, qlabel: 1, dlgprobe: 1, ctprobe: 1 };
let lastNoisySig = '', lastNoisyTs = 0;
function shouldLogEvent(payload) {
  const t = payload && payload.t;
  if (!NOISY_EVENTS[t]) return true;
  let sig = '';
  try { sig = t + '|' + JSON.stringify(payload); } catch (e) { return true; }
  const now = Date.now();
  if (sig === lastNoisySig && now - lastNoisyTs < 1500) { lastNoisyTs = now; return false; }
  lastNoisySig = sig; lastNoisyTs = now;
  return true;
}
function pidAlive(pid) {
  if (!pid || pid <= 0) return false;
  try { process.kill(pid, 0); return true; } catch (e) { return e && e.code === 'EPERM'; }
}
function daemonPid() {
  try { return parseInt(fs.readFileSync(DAEMON_PID_FILE, 'utf8').trim(), 10) || 0; } catch (e) { return 0; }
}

let frida;
try {
  const m = require(fridaPath);
  frida = m.default || m;
} catch (e) {
  log('ERR cannot load frida module (' + fridaPath + '): ' + (e && e.message));
  process.exit(1);
}

fs.mkdirSync(STATE_DIR, { recursive: true });
try { fs.unlinkSync(STOP_FILE); } catch (e) {}
try { fs.unlinkSync(CMD_FILE); } catch (e) {}
fs.writeFileSync(PID_FILE, String(process.pid), 'utf8');

// 重启前若设置对话框还开着：记住上次「保留标点符号」复选框指针，
// 重新 attach 后交回钩子，用户再点一下即可认回（只在指针命中点击时采用，不访问旧对象）。
// ★ 2026-12-30 16:12：必须带上旧会话的 Resolve PID —— Resolve 重启后旧堆地址已失效，
//   拿旧指针去调 isVisible 会读/调已释放内存（访问冲突崩溃）。只有同一 PID 才允许恢复。
let savedQSet = null;
try {
  // 2026-12-30 17:40：优先读独立 sidecar（不被 direct_inject 的清理删除），
  // 读不到再退回旧的 direct.state.json 字段（兼容旧版本遗留）。
  let sideQ = null;
  try { sideQ = JSON.parse(fs.readFileSync(QSET_FILE, 'utf8')) || null; } catch (eSide) { sideQ = null; }
  if (!sideQ || !/^0x[0-9a-fA-F]+$/.test(String(sideQ.chk || ''))) sideQ = null;
  const oldSt = (function () { try { return JSON.parse(fs.readFileSync(STATE_FILE, 'utf8')) || {}; } catch (eSt) { return {}; } })();
  // ★ 2026-12-30 16:2x：cleanup()/detach 会把 state.pid 清 0（表示当前未连接），
  //   所以不能只看 oldSt.pid。qsetLast 自带 Resolve PID，且不随断开清零；
  //   agent 重启后按它恢复「保留标点符号」复选框指针（此前 16:16 重启即因此丢指针）。
  const lastQ = sideQ || oldSt.qsetLast || null;
  const cand = (lastQ && /^0x[0-9a-fA-F]+$/.test(String(lastQ.chk || ''))) ? lastQ
             : (oldSt.qset || oldSt.qsetCandidate || null);
  const oldPid = Number((lastQ && lastQ.pid) || oldSt.pid) || 0;
  if (oldPid > 0 && cand && /^0x[0-9a-fA-F]+$/.test(String(cand.chk || ''))) {
    savedQSet = { chk: String(cand.chk), dlg: String(cand.dlg || ''), pid: oldPid,
                  from: sideQ ? 'sidecar' : 'state' };
  }
} catch (e) {}

const state = { startedAt: new Date().toISOString(), attached: false, pid: 0, base: '', hookReady: false,
                seq: 0, lastGet: null, getLog: [], lastInjected: null, lastPending: null, lastErr: null,
                prepared: {}, lastNative: null, lastClear: null, nativeLog: [],
                lastTlSet: null, tlLog: [], lastTlSync: null, tlSyncLog: [], mem: null, bg: null,
                lastQBar: null, qbarLog: [], lastQDialog: null, lastQDone: null, qtFlush: null, lastQStat: null,
                lastQRunEnd: null, lastQIdle: null, qidleLog: [],
                qcheck: null, qset: null,
                qsetLast: savedQSet ? { chk: savedQSet.chk, dlg: savedQSet.dlg, pid: savedQSet.pid, ts: Date.now() } : null,
                qcheckReady: false, lastPunct: null, punctLog: [],
                lastPunctWrite: null, lastPunctSync: null, lastPunctSyncEvt: null,
                qhold: null, qrelease: null, qholdActive: false, qholdReady: null,
                lastQLabel: null, qlabelLog: [], lastCmdId: null,
                lastCloseProbe: null, closeLog: [], closeReady: null };
// 记住「保留标点符号」复选框指针（连同所属 Resolve PID）：低频事件，立即落盘，
// 使 agent 重启（守护重启、崩溃）后仍能在同一 Resolve 进程里认回该控件。
function rememberQSet(chk, dlg) {
  try {
    const c = String(chk || '');
    if (!/^0x[0-9a-fA-F]+$/.test(c)) return;
    const d = /^0x[0-9a-fA-F]+$/.test(String(dlg || '')) ? String(dlg) : '';
    const rec = { chk: c, dlg: d, pid: Number(attachedPid) || 0, ts: Date.now() };
    state.qsetLast = rec;
    saveStateNow();
    writeFileAtomic(QSET_FILE, JSON.stringify(rec));
    log('QSET remember chk=' + c + ' dlg=' + d + ' pid=' + rec.pid);
  } catch (e) {}
}
// 指针失效（Resolve 重启换了 PID，或对话框重建导致旧指针不可用）时一并清掉 sidecar。
function forgetQSet(why) {
  state.qsetLast = null;
  try { fs.unlinkSync(QSET_FILE); } catch (e) {}
  log('QSET forget ' + why);
}
// ── 持久词表 sidecar（2026-12-31，再次点击转录 A 方案）────────────────────────
// 钩子每次登记/注入 Qwen 词表就上报一份；agent 重启后立刻交还钩子，避免重载窗口内
// 再次点击「转录」命中不了目标而落入接管重跑或空白编辑窗。仅同一 Resolve 进程可用。
let stickyStore = null;
function loadStickyStore() {
  if (stickyStore) return stickyStore;
  stickyStore = { pid: 0, entries: {} };
  try {
    const raw = JSON.parse(fs.readFileSync(STICKY_FILE, 'utf8')) || {};
    if (raw && raw.entries && typeof raw.entries === 'object') {
      stickyStore.entries = raw.entries;
      stickyStore.pid = Number(raw.pid) || 0;
    }
  } catch (e) {}
  return stickyStore;
}
function saveStickyStore() {
  try {
    if (!stickyStore) return;
    stickyStore.pid = Number(attachedPid) || stickyStore.pid || 0;
    stickyStore.ts = Date.now();
    const ks = Object.keys(stickyStore.entries);
    if (ks.length > 8) {
      ks.sort(function (a, b) { return ((stickyStore.entries[a] || {}).ts || 0) - ((stickyStore.entries[b] || {}).ts || 0); });
      while (ks.length > 8) delete stickyStore.entries[ks.shift()];
    }
    writeFileAtomic(STICKY_FILE, JSON.stringify(stickyStore));
  } catch (e) { log('ERR sticky save ' + (e && e.message || e)); }
}
function stickyDel(blob) {
  try {
    const k = String(blob || '').toLowerCase();
    const stk = loadStickyStore();
    if (stk.entries[k]) {
      delete stk.entries[k];
      saveStickyStore();
      state.stickyKeys = Object.keys(stk.entries);
      log('STICKY_DEL blob=' + k);
    }
  } catch (e) {}
}
const atomfile = require('./atomfile.js');
// Windows 上目标文件正被守护/脚本读取时，renameSync 覆盖会 EPERM/EBUSY/EACCES。
// 具体重试/清理/兜底逻辑在 atomfile.js（可独立做运行时测试）。
function writeFileAtomic(p, data) {
  return atomfile.writeFileAtomic(p, data, function (e) {
    log('ERR write ' + p + ' ' + (e && e.message));
  });
}
// 状态落盘合并：高频事件（getseg/进度/probe）每条都同步原子重写整份 JSON 会写放大，
// 120ms 内多次 saveState 合并成一次；退出/清理时用 saveStateNow 立即落盘。
let saveTimer = null;
function saveState() {
  if (saveTimer) return;
  saveTimer = setTimeout(function () {
    saveTimer = null;
    try { writeFileAtomic(STATE_FILE, JSON.stringify(state)); } catch (e) {}
  }, 120);
}
function saveStateNow() {
  if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
  writeFileAtomic(STATE_FILE, JSON.stringify(state));
}
saveState();

let device = null;
let session = null;
let script = null;
let attachedPid = 0;
let lastCmdId = null;
let lastGetLogKey = '';
let lastProcCheck = 0;
let stopping = false;
let startedAt = Date.now();
let lastDaemonSeen = Date.now();
let badBuild = false;

// ── 合并功能（ResolveAIAssist v0.1.5）：AI 助手配置修复 + Backspace 删除片段字幕联动 ──
// config.json 开关：aiassist（默认 true）= 加载 aiassist_hook.js；subsync（默认 true）= 转发删除/trim 事件
// v1.0.3 起移除网盘平替（baidupan）：不再拉起 baidupan_web.py / 不再监听 8899
// v1.0.0 起字幕联动并入 daemon 守护进程：agent 不再 spawn subsync.py worker，只把事件追加到
// state/subsync.events.jsonl，由 daemon 里的字幕联动线程增量读取处理。
function readFeatureFlags() {
  const flags = { aiassist: true, subsync: true };
  try {
    const raw = fs.readFileSync(CONFIG_FILE, 'utf8').replace(/^\uFEFF/, '');
    const d = JSON.parse(raw);
    if (d && typeof d === 'object') {
      if (Object.prototype.hasOwnProperty.call(d, 'aiassist')) flags.aiassist = !!d.aiassist;
      if (Object.prototype.hasOwnProperty.call(d, 'subsync')) flags.subsync = !!d.subsync;
    }
  } catch (e) {}
  return flags;
}
let features = readFeatureFlags();   // 每次 attach 前重读（改 config 后重附加即可生效）
let aiScript = null;              // aiassist_hook.js 的 Frida script（与主 script 同一 session）

function forwardDeleteEvent(ev) {
  if (!features.subsync) return;
  try {
    fs.mkdirSync(STATE_DIR, { recursive: true });
    fs.appendFileSync(SUBSYNC_EVENTS_FILE, JSON.stringify(ev) + '\n', 'utf8');
  } catch (e) {
    log('WARN write subsync event: ' + (e && e.message));
  }
}

log('agent start v' + AGENT_VERSION + ' pid=' + process.pid + ' keep=' + keep + ' frida=' + fridaPath +
    ' aiassist=' + features.aiassist + ' subsync=' + features.subsync);

// ── 官方转录 UI「保留标点符号」复选框 ↔ config.json strip_punct ──────────────
// 钩子事件 punct(keep) → 写 state/strip.set（daemon 的 _UI_FLAGS 机制：内容 "1" 去标点 / "0" 保留）
// → daemon 下一轮 _apply_ui_toggle 写 config.json；agent 定期读 config 经 rpc punctsync 同步初值/外部改动。
let punctCfgCheckedAt = 0;
let punctSyncedKeep = null;
let punctPending = null;   // {keep, ts} 本地刚提交、等 daemon 写进 config 的值

function readCfgKeep() {
  try {
    const raw = fs.readFileSync(CONFIG_FILE, 'utf8').replace(/^\uFEFF/, '');
    const d = JSON.parse(raw);
    const has = d && Object.prototype.hasOwnProperty.call(d, 'strip_punct');
    const strip = has ? !!d.strip_punct : true;    // 默认去标点（2026-12-30 16:40 起）
    return !strip;
  } catch (e) { return true; }
}

function writeStripFlag(keep) {
  const val = keep ? '0' : '1';
  if (!writeFileAtomic(STRIP_FLAG, val)) throw new Error('write strip flag failed');
  return val;
}

function syncPunct(force) {
  if (!script) return;
  const now = Date.now();
  if (!force && now - punctCfgCheckedAt < 1000) return;
  punctCfgCheckedAt = now;
  let keep = false;
  try {
    const raw = fs.readFileSync(CONFIG_FILE, 'utf8').replace(/^\uFEFF/, '');
    const d = JSON.parse(raw);
    const has = d && Object.prototype.hasOwnProperty.call(d, 'strip_punct');
    keep = !(has ? !!d.strip_punct : true);    // 默认去标点（2026-12-30 16:40 起）
  } catch (e) { return; }
  if (punctPending) {
    if (keep === punctPending.keep) {
      punctPending = null;
    } else {
      // daemon 尚未应用本地切换：strip.set 仍在或刚提交，绝不能用旧 config 把 UI 回滚
      if (fs.existsSync(STRIP_FLAG)) return;
      if (now - punctPending.ts < 4000) return;
      return;
    }
  }
  if (!force && keep === punctSyncedKeep) return;
  punctSyncedKeep = keep;
  try {
    const r = script.exports.punctsync(keep);
    if (r && typeof r.then === 'function') {
      r.then(function (res) {
        state.lastPunctSync = { keep: keep, res: res || null, ts: Date.now(), force: !!force };
        saveState();
      }).catch(function (e) {
        state.lastPunctSync = { keep: keep, err: String(e && e.message || e), ts: Date.now() };
        saveState();
        log('RPC ERR punctsync ' + (e && e.message || e));
      });
    } else {
      state.lastPunctSync = { keep: keep, ts: Date.now(), force: !!force };
      saveState();
    }
  } catch (e) {
    log('RPC ERR punctsync ' + (e && e.message || e));
  }
}

function withTimeout(p, ms, tag) {
  return new Promise(function (resolve) {
    let done = false;
    const t = setTimeout(function () {
      if (!done) { done = true; log('timeout ' + (tag || 'rpc')); resolve(null); }
    }, ms);
    if (t && t.unref) t.unref();
    Promise.resolve(p).then(function (v) {
      if (!done) { done = true; clearTimeout(t); resolve(v); }
    }, function (e) {
      if (!done) { done = true; clearTimeout(t); resolve(null); }
    });
  });
}

async function cleanup() {
  const sc = script; script = null;
  const asc = aiScript; aiScript = null;
  const se = session; session = null;
  attachedPid = 0;
  state.attached = false; state.pid = 0; state.hookReady = false;
  state.prepared = {};
  state.qholdActive = false;
  state.aiassist = null;
  saveStateNow();
  if (asc) { try { await withTimeout(asc.unload(), 3000, 'ai unload'); } catch (e) {} }
  if (sc) { try { await withTimeout(sc.exports.restorecore(), 3000, 'restorecore'); } catch (e) {} }
  if (sc) { try { await withTimeout(sc.unload(), 3000, 'unload'); } catch (e) {} }
  if (se) { try { await withTimeout(se.detach(), 3000, 'detach'); } catch (e) {} }
}

async function graceful(reason) {
  if (stopping) return;
  stopping = true;
  log('graceful stop: ' + reason);
  await cleanup();
  try { if (fs.readFileSync(PID_FILE, 'utf8').trim() === String(process.pid)) fs.unlinkSync(PID_FILE); } catch (e) {}
  log('agent exit pid=' + process.pid);
  process.exit(0);
}

async function ensureDevice() {
  if (!device) device = await frida.getLocalDevice();
  return device;
}

async function findResolve() {
  const dev = await ensureDevice();
  const procs = await dev.enumerateProcesses();
  for (const p of procs) if ((p.name || '').toLowerCase() === 'resolve.exe') return p;
  return null;
}

async function attachTo(proc) {
  await cleanup();
  features = readFeatureFlags();
  const dev = await ensureDevice();
  const pid = proc.pid;
  const s = await dev.attach(pid);
  session = s;
  attachedPid = pid;
  s.detached.connect(function (reason) {
    log('detached pid=' + pid + ' reason=' + reason);
    if (attachedPid === pid) {
      session = null; script = null; aiScript = null; attachedPid = 0;
      state.attached = false; state.pid = 0; state.hookReady = false; state.prepared = {};
      state.aiassist = null;
      saveState();
    }
  });
  const source = fs.readFileSync(HOOK_FILE, 'utf8');
  const sc = await s.createScript(source, { name: 'asrdirect' });
  sc.message.connect(function (message) {
    const payload = (message && message.payload) ? message.payload : message;
    try {
      // getseg 是周期性读取事件：内容不变时不重复写日志行（磁盘写放大）
      const lgKey = (payload && payload.t === 'getseg')
        ? ('get|' + payload.blob + '|' + payload.size + '|' + payload.flag + '|' + payload.ret) : '';
      if ((!lgKey || lgKey !== lastGetLogKey) && shouldLogEvent(payload)) {
        if (lgKey) lastGetLogKey = lgKey;
        log(JSON.stringify(payload));
      }
    } catch (e) {}
    if (!payload) return;
    if (payload.t === 'getseg') {
      state.lastGet = payload;
      state.seq = payload.seq || state.seq;
      state.getLog.push(payload);
      if (state.getLog.length > 50) state.getLog.shift();
    } else if (payload.t === 'injected') {
      state.lastInjected = payload;
      if (payload.seq) state.seq = payload.seq;
      state.lastErr = null;
    } else if (payload.t === 'pending_set') {
      state.lastPending = payload;
      if (state.lastErr && state.lastErr.id && state.lastErr.id === payload.id) state.lastErr = null;
      if (payload.blob) {
        state.prepared[payload.blob] = { id: payload.id, n: payload.n, mode: payload.mode || '',
                                        cached: !!payload.cached, ts: Date.now() };
      }
    } else if (payload.t === 'native_commit') {
      state.lastNative = payload;
      state.nativeLog.push(payload);
      if (state.nativeLog.length > 30) state.nativeLog.shift();
    } else if (payload.t === 'native_clear') {
      state.lastClear = payload;
    } else if (payload.t === 'tlset') {
      state.lastTlSet = payload;
      state.tlLog.push(payload);
      if (state.tlLog.length > 30) state.tlLog.shift();
    } else if (payload.t === 'tlset_after') {
      state.lastTlAfter = payload;
      state.tlAfterLog = state.tlAfterLog || [];
      state.tlAfterLog.push(payload);
      if (state.tlAfterLog.length > 30) state.tlAfterLog.shift();
    } else if (payload.t === 'tlsync') {
      state.lastTlSync = payload;
      state.tlSyncLog.push(payload);
      if (state.tlSyncLog.length > 20) state.tlSyncLog.shift();
    } else if (payload.t === 'punct') {
      state.lastPunct = payload;
      state.punctLog.push(payload);
      if (state.punctLog.length > 30) state.punctLog.shift();
      const keep = !!payload.keep;
      punctPending = { keep: keep, ts: Date.now() };
      let val = '';
      try {
        val = writeStripFlag(keep);
        state.lastPunctWrite = { ok: true, keep: keep, val: val, ts: Date.now() };
      } catch (e) {
        try {
          val = keep ? '0' : '1';
          fs.writeFileSync(STRIP_FLAG, val, 'utf8');
          state.lastPunctWrite = { ok: true, keep: keep, val: val, fallback: true, ts: Date.now() };
        } catch (e2) {
          state.lastPunctWrite = { ok: false, keep: keep, err: String(e2 && e2.message || e2), ts: Date.now() };
          log('ERR punct write ' + (e2 && e2.message || e2));
        }
      }
      log('PUNCT keep=' + keep + ' -> strip.set=' + val + ' dlg=' + String(payload.dlg || '') + ' chk=' + String(payload.chk || ''));
    } else if (payload.t === 'qscan') {
      state.lastQScan = payload;
      state.qscanLog = state.qscanLog || [];
      state.qscanLog.push(payload);
      if (state.qscanLog.length > 10) state.qscanLog.shift();
      log('QSCAN chk=' + String(payload.chk || '') + ' dlg=' + String(payload.dlg || '') +
          ' was=' + String(payload.was) + ' keep=' + String(payload.keep) +
          ' synced=' + String(!!payload.synced));
    } else if (payload.t === 'qcheck') {
      state.lastQCheck = payload;
      if (payload.kind === 'settings') { state.qset = payload; state.qsetCandidate = null; rememberQSet(payload.chk, payload.dlg); }
    } else if (payload.t === 'qcheck_hook') {
      state.qcheckHook = payload;
    } else if (payload.t === 'qcheck_gone') {
      state.qset = null;
      state.lastQCheckGone = payload;
      if (payload.chk) { state.qsetCandidate = {chk: payload.chk, dlg: payload.dlg || ''}; rememberQSet(payload.chk, payload.dlg); }
    } else if (payload.t === 'qcheck_adopt') {
      state.lastQAdopt = payload;
      rememberQSet(payload.chk, payload.dlg);
    } else if (payload.t === 'qblock') {
      state.lastQBlock = payload;
      state.qblockLog = state.qblockLog || [];
      state.qblockLog.push(payload);
      if (state.qblockLog.length > 20) state.qblockLog.shift();
      log('QBLOCK dlg=' + String(payload.dlg || '') + ' key=' + String(payload.key || ''));
    } else if (payload.t === 'qblock_cancel') {
      state.lastQBlockCancel = payload;
      log('QBLOCK_CANCEL dlg=' + String(payload.dlg || '') + ' key=' + String(payload.key || ''));
    } else if (payload.t === 'qblock_end') {
      state.lastQBlockEnd = payload;
      log('QBLOCK_END dlg=' + String(payload.dlg || '') + ' st=' + String(payload.st) + ' reason=' + String(payload.reason || ''));
    } else if (payload.t === 'qwen_keep') {
      state.lastQwenKeep = payload;
      log('QWEN_KEEP blob=' + String(payload.blob || '') + ' size=' + String(payload.size));
    } else if (payload.t === 'ctprobe') {
      state.lastCtProbe = payload;
      state.ctLog = state.ctLog || [];
      state.ctLog.push(payload);
      if (state.ctLog.length > 60) state.ctLog.shift();
    } else if (payload.t === 'qhold') {
      state.qhold = payload;
      state.qholdActive = true;
      state.qrelease = null;
      try {
        fs.mkdirSync(STATE_DIR, { recursive: true });
        writeFileAtomic(TRANSCRIBE_FLAG, String(payload.ts || Date.now()));
      } catch (e) {}
      log('QHOLD dlg=' + String(payload.dlg || ''));
    } else if (payload.t === 'qrelease') {
      state.qrelease = payload;
      state.qholdActive = false;
      log('QRELEASE runOrig=' + !!payload.runOrig + ' reason=' + String(payload.reason || ''));
    } else if (payload.t === 'qabort') {
      state.lastQAbort = payload;
      log('QABORT reason=' + String(payload.reason || ''));
    } else if (payload.t === 'qhold_ready') {
      state.qholdReady = payload;
    } else if (payload.t === 'qlen') {
      state.lastQLen = payload;
    } else if (payload.t === 'qlabel') {
      state.lastQLabel = payload;
      state.qlabelLog.push(payload);
      if (state.qlabelLog.length > 30) state.qlabelLog.shift();
    } else if (payload.t === 'qcheck_ready') {
      state.qcheckReady = !!(payload && payload.ok);
    } else if (payload.t === 'punctsync') {
      state.lastPunctSyncEvt = payload;
    } else if (payload.t === 'qbar') {
      state.lastQBar = payload;
      state.qbarLog.push(payload);
      if (state.qbarLog.length > 30) state.qbarLog.shift();
    } else if (payload.t === 'qdialog') {
      state.lastQDialog = payload;
    } else if (payload.t === 'qdone') {
      state.lastQDone = payload;
    } else if (payload.t === 'qrunend') {
      state.lastQRunEnd = payload;
    } else if (payload.t === 'qidle') {
      state.lastQIdle = payload;
      state.qholdActive = false;
      state.qidleLog.push(payload);
      if (state.qidleLog.length > 20) state.qidleLog.shift();
    } else if (payload.t === 'qready') {
      state.qtFlush = payload.fn || true;
    } else if (payload.t === 'mem') {
      state.mem = payload.m;
    } else if (payload.t === 'bg') {
      const kept = (state.bg && state.bg.counts) ? state.bg.counts : {};
      kept[payload.name] = payload.n;
      state.bg = { counts: kept, last: payload };
    } else if (payload.t === 'wrapfix') {
      state.lastWrapFix = payload.m;
      state.wrapLog = state.wrapLog || [];
      state.wrapLog.push(payload.m);
      if (state.wrapLog.length > 10) state.wrapLog.shift();
    } else if (payload.t === 'closeprobe') {
      state.lastCloseProbe = payload;
      state.closeLog.push(payload);
      if (state.closeLog.length > 80) state.closeLog.shift();
      log('CLOSEPROBE fn=' + String(payload.fn || '') + ' a0=' + String(payload.a0 || '') +
          ' a1=' + String(payload.a1) + ' vptr=' + String(payload.vptr || '') +
          ' ret=' + String(payload.ret || '') +
          ' bt=' + (payload.bt || []).slice(0, 6).join('<'));
    } else if (payload.t === 'closeprobe_ready') {
      state.closeReady = payload;
      log('CLOSEPROBE_READY ' + JSON.stringify(payload));
    } else if (payload.t === 'sticky_set') {
      // 持久词表标记：钩子登记/注入 Qwen 词表时上报，写 sidecar，agent 重载后原样交还钩子
      try {
        const k = String(payload.blob || '').toLowerCase();
        const ws = payload.words;
        if (/^0x[0-9a-f]+$/.test(k) && ws && ws.length && ws.length <= 200000) {
          const stk = loadStickyStore();
          stk.entries[k] = { id: String(payload.id || ''), n: ws.length, sig: String(payload.sig || ''),
                             ts: Date.now(), words: ws };
          saveStickyStore();
          state.stickyKeys = Object.keys(stk.entries);
          log('STICKY_SET blob=' + k + ' n=' + ws.length + ' id=' + String(payload.id || ''));
        }
      } catch (eSt) { log('ERR sticky_set ' + (eSt && eSt.message || eSt)); }
    } else if (payload.t === 'sticky_del') {
      try { stickyDel(payload.blob); } catch (eSd) {}
    } else if (payload.t === 'sticky_restored') {
      state.lastStickyRestored = payload;
      log('STICKY_RESTORED ' + JSON.stringify(payload));
    } else if (payload.t === 'hook_ready') {
      state.hookReady = true;
      state.base = payload.base;
      state.prepared = {};
      // 钩子脚本重载（Resolve 重启/重连）后内部 getseg 序号从 0 重新计数：必须清掉旧会话
      // 残留的 seq/getLog/lastGet，否则守护 wait_get(after_seq=旧会话大序号) 会把新会话的
      // 小序号事件全部过滤掉，误判「取不到句柄」而放行官方模型（2026-12-30 16:00 实机）。
      state.seq = 0;
      state.lastGet = null;
      state.getLog = [];
      log('HOOK_READY seq reset');
    } else if (payload.t === 'err') {
      state.lastErr = payload;
      if (String(payload.m || '').indexOf('unsupported Resolve build') === 0) {
        log('HOOK REJECTED: ' + payload.m);
        badBuild = true;
      }
    }
    saveState();
  });
  await sc.load();
  script = sc;
  // ---- AI 助手配置修复 + 删除动作 hook（独立 script，同一 session；失败不影响主钩子）----
  if (features.aiassist && fs.existsSync(AIASSIST_HOOK_FILE)) {
    let asc = null;
    try {
      const aiSource = fs.readFileSync(AIASSIST_HOOK_FILE, 'utf8');
      asc = await s.createScript(aiSource, { name: 'asrdirect-aiassist' });
      asc.message.connect(function (message) {
        try {
          if (message && message.type === 'error') {
            log('[aiassist-error] ' + (message.description || JSON.stringify(message)));
            return;
          }
          const p = (message && message.payload) ? message.payload : message;
          if (p && p.t === 'log') {
            log('[aiassist] ' + p.m);
          } else if (p && p.t === 'event') {
            log('[aiassist] event: ' + p.name + ' (' + p.kind + ')');
            forwardDeleteEvent({ t: 'event', name: p.name, kind: p.kind, ts: p.ts });
          } else {
            log('[aiassist-msg] ' + JSON.stringify(p));
          }
        } catch (e) {}
      });
      await asc.load();
      aiScript = asc;
      state.aiassist = { loaded: true, at: Date.now() };
      log('aiassist script loaded');
    } catch (e) {
      // createScript 已成功但 load() 失败时，脚本已注册在会话里：补一次卸载，避免半加载残留
      if (asc && asc !== aiScript) { try { await withTimeout(asc.unload(), 3000, 'ai unload'); } catch (e2) {} }
      state.aiassist = { loaded: false, err: String(e && e.message || e) };
      log('WARN aiassist script load failed: ' + (e && e.message || e));
    }
  } else if (!features.aiassist) {
    state.aiassist = { loaded: false, disabled: true };
  }
  if (savedQSet && savedQSet.chk) {
    if (!savedQSet.pid || savedQSet.pid !== pid) {
      // 跨 Resolve 进程的旧控件指针一律丢弃：旧堆地址已失效
      log('RESTOREQSET skip stale pid old=' + savedQSet.pid + ' cur=' + pid);
      forgetQSet('stale pid');
      savedQSet = null;
    } else {
      try {
        const rr = await sc.exports.restoreqset(savedQSet.chk, savedQSet.dlg || '');
        state.restoreQSet = rr || null;
        log('RESTOREQSET ' + JSON.stringify(rr || null) + ' from=' + (savedQSet.from || 'state'));
        if (!rr || !rr.ok) forgetQSet('restore rejected ' + String(rr && rr.err || '')); // 指针已失效（对话框已重建），别再试
        savedQSet = null;
      } catch (e) { log('ERR restoreqset ' + (e && e.message || e)); savedQSet = null; }
    }
  }
  {
    // 持久词表恢复（2026-12-31）：钩子重载后立刻把上次会话登记的 Qwen 词表交还钩子，
    // 不依赖 daemon 下一轮 register（实测重载后 1.9 秒内点「转录」会落空重跑）。
    // 只在同一 Resolve 进程（pid 相同）恢复：blob 指针跨进程无意义。
    try {
      const stk = loadStickyStore();
      if (stk && stk.entries && Object.keys(stk.entries).length) {
        if (Number(stk.pid) === Number(pid)) {
          const rr = await sc.exports.restoresticky(stk.entries);
          state.restoreSticky = rr || null;
          log('RESTORESTICKY ' + JSON.stringify(rr || null) + ' keys=' + Object.keys(stk.entries).length);
        } else {
          log('RESTORESTICKY skip stale pid old=' + stk.pid + ' cur=' + pid);
          stickyStore = { pid: Number(pid) || 0, entries: {} };
          saveStickyStore();
        }
      }
    } catch (eRs) { log('ERR restoresticky ' + (eRs && eRs.message || eRs)); }
  }
  state.attached = true; state.pid = pid;
  log('attached pid=' + pid);
  saveState();
  try { syncPunct(true); } catch (e) { log('ERR syncPunct ' + (e && e.message || e)); }
}

async function handleCommand() {
  if (!script) return;
  let raw = '';
  try { raw = fs.readFileSync(CMD_FILE, 'utf8'); } catch (e) { return; }
  if (!raw) return;
  let cmd = null;
  try { cmd = JSON.parse(raw); } catch (e) { return; }
  if (!cmd || !cmd.id || cmd.id === lastCmdId) return;
  lastCmdId = cmd.id;
  state.lastCmdId = cmd.id;
  saveState();
  if (cmd.action === 'inject') {
    if (!isValidBlobPtr(cmd.blob) || !isUnderInjDir(cmd.path)) {
      state.lastErr = { t: 'err', m: 'invalid inject command (blob/path)', id: cmd.id };
      saveState();
      log('RPC rejected inject id=' + cmd.id + ' invalid blob/path');
      return;
    }
    try {
      const r = await script.exports.injectfile(cmd.blob, cmd.path, cmd.id);
      log('RPC injectfile id=' + cmd.id + ' -> ' + JSON.stringify(r));
    } catch (e) {
      state.lastErr = { t: 'err', m: 'rpc injectfile ' + (e && e.stack ? e.stack : e), id: cmd.id };
      saveState();
      log('RPC ERR ' + state.lastErr.m);
    }
  } else if (cmd.action === 'applyblob') {
    if (!isValidBlobPtr(cmd.blob)) {
      state.lastErr = { t: 'err', m: 'invalid applyblob command (blob)', id: cmd.id };
      saveState();
      return;
    }
    try {
      const r = await script.exports.applyblob(cmd.blob);
      log('RPC applyblob id=' + cmd.id + ' -> ' + JSON.stringify(r));
      if (r && r.err) { state.lastErr = { t: 'err', m: 'applyblob: ' + r.err, id: String(cmd.id || '').replace(/^apply-/, '') }; saveState(); }
    } catch (e) {
      state.lastErr = { t: 'err', m: 'rpc applyblob ' + (e && e.stack ? e.stack : e), id: String(cmd.id || '').replace(/^apply-/, '') };
      saveState();
      log('RPC ERR ' + state.lastErr.m);
    }
  } else if (cmd.action === 'register') {
    if (!isValidBlobPtr(cmd.blob) || !isUnderInjDir(cmd.path)) {
      state.lastErr = { t: 'err', m: 'invalid register command (blob/path)', id: cmd.id };
      saveState();
      log('RPC rejected register id=' + cmd.id + ' invalid blob/path');
      return;
    }
    try {
      const r = await script.exports.register(cmd.blob, cmd.path, cmd.id);
      log('RPC register id=' + cmd.id + ' -> ' + JSON.stringify(r));
    } catch (e) {
      state.lastErr = { t: 'err', m: 'rpc register ' + (e && e.stack ? e.stack : e), id: cmd.id };
      saveState();
      log('RPC ERR ' + state.lastErr.m);
    }
  } else if (cmd.action === 'clearprep') {
    try { log('RPC clearprep -> ' + JSON.stringify(await script.exports.clearprep(cmd.blob || ''))); }
    catch (e) { log('RPC clearprep ERR ' + e); }
  } else if (cmd.action === 'getprep') {
    try { log('RPC getprep -> ' + JSON.stringify(await script.exports.getprep())); }
    catch (e) { log('RPC getprep ERR ' + e); }
  } else if (cmd.action === 'dump') {
    if (!isValidBlobPtr(cmd.blob)) {
      state.lastErr = { t: 'err', m: 'invalid dump blob', id: cmd.id };
      saveState();
      return;
    }
    try { state.lastDump = await script.exports.dump(cmd.blob); saveState(); }
    catch (e) { state.lastErr = { t: 'err', m: 'rpc dump ' + e }; saveState(); }
  } else if (cmd.action === 'progress') {
    if (!Number.isFinite(Number(cmd.pct))) { log('RPC rejected progress id=' + cmd.id + ' bad pct'); return; }
    const cts = Number(cmd.ts) || 0;
    if (cts > 0 && (Date.now() / 1000 - cts) > 20) {
      log('RPC skip stale progress id=' + cmd.id);
      return;
    }
    try {
      await script.exports.qwenprog(Number(cmd.pct), String(cmd.label || ''));
    } catch (e) {
      state.lastErr = { t: 'err', m: 'rpc qwenprog ' + (e && e.stack ? e.stack : e), id: cmd.id };
      saveState();
      log('RPC ERR qwenprog ' + state.lastErr.m);
    }
  } else if (cmd.action === 'aborttakeover') {
    const why = String(cmd.reason || 'svc-down');
    try {
      const r = await script.exports.aborttakeover(why);
      state.lastAbort = { res: r || null, reason: why, ts: Date.now() };
      saveState();
      log('RPC aborttakeover reason=' + why + ' -> ' + JSON.stringify(r));
    } catch (e) {
      state.lastAbort = { res: null, reason: why, err: String(e && e.message || e), ts: Date.now() };
      saveState();
      log('RPC aborttakeover ERR ' + why + ' ' + e);
    }
  } else if (cmd.action === 'qbarstat') {
    try {
      const qs = await script.exports.qbarstat();
      state.lastQStat = Object.assign({ _tag: cmd.id }, (qs && typeof qs === 'object') ? qs : {});
      saveState();
      log('QSTAT ' + JSON.stringify(state.lastQStat));
    } catch (e) { log('RPC qbarstat ERR ' + e); }
  } else if (cmd.action === 'punctclick') {
    try {
      const r = await script.exports.punctclick(cmd.target || 'auto');
      state.lastPunctClick = { id: cmd.id, target: cmd.target || 'auto', res: r || null, ts: Date.now() };
      saveState();
      log('RPC punctclick -> ' + JSON.stringify(r));
    } catch (e) { log('RPC punctclick ERR ' + e); }
  } else if (cmd.action === 'restoreqset') {
    if (!isValidBlobPtr(String(cmd.chk || ''))) {
      state.lastRestoreQSetCmd = { id: cmd.id, res: { ok: false, err: 'bad ptr' }, ts: Date.now() };
      saveState();
      return;
    }
    const wantPid = Number(cmd.pid) || 0;
    if (wantPid && attachedPid && wantPid !== attachedPid) {
      state.lastRestoreQSetCmd = { id: cmd.id, res: { ok: false, err: 'stale pid' }, ts: Date.now() };
      saveState();
      log('RPC rejected restoreqset id=' + cmd.id + ' stale pid ' + wantPid + ' != ' + attachedPid);
      return;
    }
    try {
      const r = await script.exports.restoreqset(String(cmd.chk || ''), String(cmd.dlg || ''));
      state.lastRestoreQSetCmd = { id: cmd.id, res: r || null, ts: Date.now() };
      if (r && r.ok) { state.qsetCandidate = { chk: String(cmd.chk || ''), dlg: String(cmd.dlg || '') }; rememberQSet(cmd.chk, cmd.dlg); }
      saveState();
      log('RPC restoreqset -> ' + JSON.stringify(r));
    } catch (e) {
      state.lastErr = { t: 'err', m: 'rpc restoreqset ' + (e && e.stack ? e.stack : e), id: cmd.id };
      saveState();
      log('RPC ERR ' + state.lastErr.m);
    }
  } else if (cmd.action === 'ping') {
    try { log('RPC ping -> ' + JSON.stringify(await script.exports.ping())); } catch (e) { log('RPC ping ERR ' + e); }
  } else if (cmd.action === 'memstat') {
    try { state.memStat = await script.exports.memstat(); saveState(); log('RPC memstat -> ' + JSON.stringify(state.memStat)); }
    catch (e) { state.lastErr = { t: 'err', m: 'rpc memstat ' + e }; saveState(); }
  } else if (cmd.action === 'gcmem') {
    try { state.memGc = await script.exports.gcmem(); saveState(); log('RPC gcmem -> ' + JSON.stringify(state.memGc)); }
    catch (e) { state.lastErr = { t: 'err', m: 'rpc gcmem ' + e }; saveState(); }
  }
}

async function tick() {
  if (fs.existsSync(STOP_FILE)) {
    try { fs.unlinkSync(STOP_FILE); } catch (e) {}
    await graceful('stop-file');
    return;
  }
  if (badBuild) {
    await graceful('unsupported-build');
    return;
  }
  if (!keep) {
    const dp = daemonPid();
    const alive = !!(dp && pidAlive(dp));
    const now = Date.now();
    if (alive) lastDaemonSeen = now;
    else if (now - startedAt > DAEMON_GRACE_MS && now - lastDaemonSeen > DAEMON_GRACE_MS) {
      await graceful('daemon-gone');
      return;
    }
  }
  if (script) {
    await handleCommand();
    try { syncPunct(false); } catch (e) { log('ERR syncPunct ' + (e && e.message || e)); }
  }
  // 已连接时不必每 150ms 调一次 enumerateProcesses：2 秒查一次即可（断开事件由 session.detached 负责）
  if (attachedPid && session && Date.now() - lastProcCheck < 2000) return;
  lastProcCheck = Date.now();
  let proc = null;
  try { proc = await findResolve(); } catch (e) { log('ERR enumerate: ' + (e && e.message)); return; }
  if (!proc) {
    if (session || attachedPid) { log('resolve not running -> detach'); await cleanup(); }
    return;
  }
  if (attachedPid === proc.pid && session) return;
  try {
    await attachTo(proc);
  } catch (e) {
    log('ERR attach pid=' + proc.pid + ': ' + (e && e.message));
    await cleanup();
  }
}

async function loop() {
  while (!stopping) {
    try { await tick(); } catch (e) { log('ERR tick: ' + (e && e.message)); }
    await new Promise(function (r) { setTimeout(r, TICK_MS); });
  }
}

function shutdown(sig) { graceful(sig || 'signal'); }
process.on('SIGINT', function () { shutdown('SIGINT'); });
process.on('SIGTERM', function () { shutdown('SIGTERM'); });
process.on('SIGBREAK', function () { shutdown('SIGBREAK'); });
process.on('exit', function () {
  try { saveStateNow(); } catch (e) {}
  try { if (fs.readFileSync(PID_FILE, 'utf8').trim() === String(process.pid)) fs.unlinkSync(PID_FILE); } catch (e) {}
});
loop();
