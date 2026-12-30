# -*- coding: utf-8 -*-
"""AsrDirect 直接注入客户端 / 代理生命周期管理。

与官方写 API 无关：
  · 守护进程通过 Frida 代理（direct_agent.js）attach 到 Resolve.exe；
  · 钩子 direct_hook.js 挂 GetTranscriptionSegments（0x5d10dc0），
    在读取前调用内部 SetSegments（0x5d13bd0）换入 VirtualAlloc 构造的词表；
  · 同一份“已准备词表”常驻钩子：原生「转录」提交（ret 0x1f736fd）时也会被替换为
    Qwen 词表，从而接管 Resolve 原生转录按钮；
  · 本模块负责：确保代理运行、把词表写成二进制文件、投递命令、读取回执/探测 blob。
"""
import ctypes
import hashlib
import json
import os
import struct
import subprocess
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATE_DIR = os.path.join(ROOT, "state")
LOG_DIR = os.path.join(ROOT, "logs")
INJ_DIR = os.path.join(STATE_DIR, "inject_words")
PID_FILE = os.path.join(STATE_DIR, "direct.pid")
STOP_FILE = os.path.join(STATE_DIR, "direct.stop")
CMD_FILE = os.path.join(STATE_DIR, "direct.cmd.json")
STATE_FILE = os.path.join(STATE_DIR, "direct.state.json")
HOOK_LOG = os.path.join(LOG_DIR, "direct_agent.log")
AGENT = os.path.join(HERE, "direct_agent.js")
HOOK = os.path.join(HERE, "direct_hook.js")

NODE_CANDIDATES = [
    os.path.join(ROOT, "node", "node.exe"),
    r"C:\Program Files\nodejs\node.exe",
    r"C:\Program Files (x86)\nodejs\node.exe",
]
FRIDA_CANDIDATES = [
    os.path.join(ROOT, "node", "node_modules", "frida"),
]

_LAST_PROJECT = [""]
_LAST_ERR = [""]
_LAST_STATE = [{}]
_LAUNCH_FAIL_AT = [0.0]
_LAUNCH_BACKOFF = 60.0


def _no_window():
    si, flags = None, 0
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        flags = 0x08000000
    return si, flags


def _pid_alive(pid):
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def running_pid():
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            pid = int((f.read() or "0").strip() or 0)
    except (OSError, ValueError):
        return 0
    return pid if _pid_alive(pid) else 0


def _find_node():
    env = (os.environ.get("ASRDIRECT_NODE") or "").strip()
    cands = ([env] if env else []) + NODE_CANDIDATES
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return None


def _find_frida():
    env = (os.environ.get("ASRDIRECT_FRIDA_MODULE") or "").strip()
    cands = ([env] if env else []) + FRIDA_CANDIDATES
    for p in cands:
        if p and os.path.isfile(os.path.join(p, "package.json")):
            return p.replace("\\", "/")
    return None


def state():
    """读代理状态文件（容忍写到一半/不存在）。"""
    for _ in range(3):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                _LAST_STATE[0] = d
                return d
        except (OSError, ValueError):
            time.sleep(0.01)
    return dict(_LAST_STATE[0])


def state_seq():
    return int(state().get("seq") or 0)


def qhold():
    """当前是否有官方转录被接管（钩子 qhold 事件，直到 qrelease/qidle 清除）。"""
    st = state()
    qh = st.get("qhold") or {}
    return {"active": bool(st.get("qholdActive")), "dlg": qh.get("dlg", ""),
            "ts": qh.get("ts", 0), "release": st.get("qrelease")}


def qhold_active(max_age=1800.0):
    """接管中且未超过 max_age 秒。"""
    q = qhold()
    if not q["active"]:
        return False
    try:
        if q["ts"] and time.time() * 1000 - float(q["ts"]) > max_age * 1000:
            return False
    except (TypeError, ValueError):
        pass
    return True


def last_clear_blob():
    """最近一次官方清空转录时钩子看到的媒体 blob 指针（字符串），没有返回空串。"""
    st = state()
    lc = st.get("lastClear")
    if isinstance(lc, dict):
        return str(lc.get("blob") or "")
    return ""


def status():
    pid = running_pid()
    st = state()
    return {"running": bool(pid), "pid": pid,
            "attached": bool(pid and st.get("attached")),
            "hook_ready": bool(pid and st.get("hookReady")), "log": HOOK_LOG,
            "prepared": len(st.get("prepared") or {}) if pid else 0}


def stop(log=print):
    pid = running_pid()
    if pid:
        try:
            with open(STOP_FILE, "w", encoding="utf-8") as f:
                f.write("stop\n")
        except OSError:
            pass
        for _ in range(70):
            time.sleep(0.1)
            if not _pid_alive(pid):
                break
        if _pid_alive(pid):
            try:
                si, flags = _no_window()
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=15,
                               startupinfo=si, creationflags=flags)
            except Exception as e:
                log("停止直接注入代理失败：%s: %s" % (type(e).__name__, e))
        log("直接注入代理已停止（PID %d）" % pid)
    for _f in (PID_FILE, STOP_FILE, CMD_FILE, STATE_FILE):
        try:
            os.remove(_f)
        except OSError:
            pass
    _LAST_STATE[0] = {}
    _LAST_ERR[0] = ""
    _LAUNCH_FAIL_AT[0] = 0.0


def restart(cfg, log=print, project=None):
    stop(log=log)
    return ensure(cfg, log=log, project=project)


def ensure(cfg, log=print, project=None):
    if not cfg.get("direct_inject", True):
        if running_pid():
            log("配置关闭 direct_inject：停止直接注入代理")
            stop(log=log)
        return False
    if project:
        if _LAST_PROJECT[0] and project != _LAST_PROJECT[0] and running_pid():
            log("工程切换（%s → %s）：重启直接注入代理以清空旧状态" % (_LAST_PROJECT[0], project))
            stop(log=log)
        _LAST_PROJECT[0] = project
    if running_pid():
        return True
    if time.time() - float(_LAUNCH_FAIL_AT[0] or 0) < _LAUNCH_BACKOFF:
        return False
    node = _find_node()
    frida = _find_frida()
    if not node or not frida or not os.path.isfile(AGENT) or not os.path.isfile(HOOK):
        why = "缺少 Node/Frida（node=%s frida=%s）" % (node, frida)
        if _LAST_ERR[0] != why:
            _LAST_ERR[0] = why
            log("直接注入不可用：%s" % why)
        return False
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        os.makedirs(LOG_DIR, exist_ok=True)
        for _f in (PID_FILE, STOP_FILE, CMD_FILE):
            try:
                os.remove(_f)
            except OSError:
                pass
        _LAST_STATE[0] = {}
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass
        si, flags = _no_window()
        proc = subprocess.Popen([node, AGENT, frida], cwd=ROOT,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                startupinfo=si, creationflags=flags, close_fds=True)
        pid = 0
        for _ in range(50):
            time.sleep(0.1)
            pid = running_pid()
            if pid:
                break
            try:
                if proc.poll() is not None:
                    break
            except Exception:
                pass
        if not pid:
            why = "代理进程未写出 PID（node=%s frida=%s）" % (node, frida)
            _LAUNCH_FAIL_AT[0] = time.time()
            if _LAST_ERR[0] != why:
                _LAST_ERR[0] = why
                log("启动直接注入代理失败：%s（60 秒内不再重试）" % why)
            try:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
            except Exception:
                pass
            return False
        _LAUNCH_FAIL_AT[0] = 0.0
        log("直接注入代理已启动（PID %d）：当前时间线素材将直接注入 Qwen 词表" % pid)
        _LAST_ERR[0] = ""
        return True
    except Exception as e:
        why = "%s: %s" % (type(e).__name__, e)
        _LAUNCH_FAIL_AT[0] = time.time()
        if _LAST_ERR[0] != why:
            _LAST_ERR[0] = why
            log("启动直接注入代理失败：%s（60 秒内不再重试）" % why)
        return False


# ── 词表二进制文件（2026-12-30 起 WVS2）────────────────────────────────
# WVS2 = magic "WVS2" + u32 count + [f64 start, f64 end, u32 nchars, u8 punct, utf16le]
# 相比 WVS1 每词多 1 字节「标点等级」（0=无 / 1=分句 / 2=句末），供钩子自然断句使用；
# 钩子 readWordsFile 同时兼容旧 WVS1（punct 视为 0）。
def write_words_bin(path, words):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(b"WVS2")
            f.write(struct.pack("<I", len(words)))
            for w in words:
                if isinstance(w, dict):
                    t, s, e = w.get("t", ""), w.get("s", 0.0), w.get("e", 0.0)
                    p = w.get("p", 0)
                else:
                    t, s, e = w[0], w[1], w[2]
                    p = 0
                t = str(t or "")
                try:
                    pi = int(p or 0)
                except (TypeError, ValueError):
                    pi = 0
                pi = 0 if pi < 0 else (2 if pi > 2 else pi)
                # nchars 按 UTF-16 码元计（与钩子 JS 的 string.length 一致）：
                # 非 BMP 字符（如 emoji）在 Python 里 len()=1，但 UTF-16 占 2 个码元，
                # 以前写成 1 会让钩子少读 2 字节并把后续词全部读错位。
                raw_t = t.encode("utf-16-le")
                f.write(struct.pack("<ddIB", float(s), float(e), len(raw_t) // 2, pi))
                f.write(raw_t)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _drop_words_file(path, max_age=3600.0):
    """注入/登记已被钩子读走：删掉本次词表文件，并顺手清理过旧文件。"""
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass
    try:
        now = time.time()
        for fn in os.listdir(INJ_DIR):
            p = os.path.join(INJ_DIR, fn)
            if path and os.path.abspath(p) == os.path.abspath(path):
                continue
            try:
                if os.path.isfile(p) and now - os.path.getmtime(p) > max_age:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


_CMD_LOCK = threading.RLock()   # 守护内多线程共用一份命令文件：写与检查都要串行


def _write_cmd(cmd):
    with _CMD_LOCK:
        tmp = "%s.%d.%d.tmp" % (CMD_FILE, os.getpid(), threading.get_ident())
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cmd, f, ensure_ascii=False)
            os.replace(tmp, CMD_FILE)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise


def _cmd_pending_rpc():
    """命令文件里是否有代理还没处理完的非 progress 命令。

    进度推送（progress）随时会来；若它把还没被代理读走的 inject/register 覆盖掉，
    注入就会超时甚至被迫回退官方模型。代理处理命令后会写 state.lastCmdId。
    """
    try:
        with open(CMD_FILE, "r", encoding="utf-8") as f:
            cmd = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(cmd, dict):
        return False
    cid = str(cmd.get("id") or "")
    if not cid or cmd.get("action") == "progress":
        return False
    try:
        last = str(state().get("lastCmdId") or "")
    except Exception:
        last = ""
    return last != cid


def _wait_cmd_slot(timeout=1.5):
    """写非 progress 命令前，等代理先吃掉上一条命令（最多 timeout 秒）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not _cmd_pending_rpc():
            return True
        time.sleep(0.03)
    return False


_LAST_PROG = [0.0, None]   # (ts, pct) 上次推送的 Qwen 进度


def push_progress(pct, label="", min_interval=0.3, keepalive=False):
    """把 Qwen 识别进度推给钩子（覆盖官方转录进度条），不等待回执。

    pct 取值 0..100；-1 表示解除接管（恢复官方进度条）。
    keepalive=True 时同一 pct 也按 ~1.5 秒节流重复推送：它是「识别还在跑」的保活信号，
    钩子的无进展看门狗靠它区分「长音频仍在识别」与「服务已经失联」。
    """
    try:
        p = int(round(float(pct)))
    except (TypeError, ValueError):
        return False
    if p < 0:
        p = -1
    if p > 100:
        p = 100
    now = time.time()
    last_t, last_p = _LAST_PROG[0], _LAST_PROG[1]
    if keepalive:
        if p == last_p and now - last_t < 1.5:
            return False
    else:
        if p == last_p and now - last_t < 2.0:
            return False
        if p not in (100, -1) and p != last_p and now - last_t < float(min_interval):
            return False
    if not running_pid():
        return False
    with _CMD_LOCK:
        # 有未处理的 RPC 命令（inject/register 等）时让路：进度丢一帧没关系，命令不能丢
        if _cmd_pending_rpc():
            return False
        tag = "prog-%d-%d-%d" % (int(now * 1000), p, os.getpid())
        try:
            _write_cmd({"id": tag, "action": "progress", "pct": p,
                        "label": str(label or "")[:80], "ts": now})
        except Exception:
            return False
    _LAST_PROG[0] = now
    _LAST_PROG[1] = p
    return True


def abort_takeover(reason="svc-down", timeout=1.0):
    """命令代理中的钩子中止当前接管（不交回官方转录）：脚本服务失联时释放卡住的转录对话框。

    钩子收到后在 GUI 线程的 processEvents 安全点取消官方对话框并 releaseTakeover(false)，
    因此本函数不等待结果，只尽力写入命令文件。
    """
    if not running_pid():
        return False
    tag = "abt-%d-%d" % (int(time.time() * 1000), os.getpid())
    try:
        _wait_cmd_slot(timeout)
        _write_cmd({"id": tag, "action": "aborttakeover",
                    "reason": str(reason or "svc-down")[:32], "ts": time.time()})
        return True
    except Exception:
        return False


def request_qbarstat(timeout=1.5):
    """请代理调用钩子 qbarstat()（调试/验收用），返回最新统计或 None。"""
    if not running_pid():
        return None
    tag = "qstat-%d-%d" % (int(time.time() * 1000), os.getpid())
    t0 = time.time()
    try:
        _wait_cmd_slot(0.5)
        _write_cmd({"id": tag, "action": "qbarstat", "ts": t0})
    except Exception:
        return None
    while time.time() - t0 < timeout:
        st = state()
        qs = st.get("lastQStat")
        if isinstance(qs, dict) and qs.get("_tag") == tag:
            return qs
        if not running_pid():
            return None
        time.sleep(0.05)
    return None


def clear_prepared(blob, timeout=1.0):
    """撤销钩子里的待注入/已登记词表（取消接管后的 best-effort 清理）。"""
    if not running_pid():
        return False
    tag = "clr-%d-%d" % (int(time.time() * 1000), os.getpid())
    t0 = time.time()
    try:
        _wait_cmd_slot(0.3)
        _write_cmd({"id": tag, "action": "clearprep", "blob": str(blob or "*"),
                    "ts": t0})
    except Exception:
        return False
    while time.time() - t0 < timeout:
        st = state()
        if str(st.get("lastCmdId") or "") == tag:
            return True
        if not running_pid():
            return False
        time.sleep(0.02)
    return False


def prepare_blob(blob, words, timeout=8.0):
    """把词表登记为 blob 的待注入列表；返回 job_id。实际注入发生在下一次读该 blob 时。"""
    if not words:
        raise ValueError("empty words")
    os.makedirs(INJ_DIR, exist_ok=True)
    tag = hashlib.sha1(("%s|%.6f|%d" % (blob, time.time(), len(words))).encode()).hexdigest()[:10]
    job_id = "inj-%d-%s" % (int(time.time() * 1000), tag)
    path = os.path.join(INJ_DIR, job_id + ".bin")
    write_words_bin(path, words)
    try:
        _wait_cmd_slot(2.0)
        _write_cmd({"id": job_id, "action": "inject", "blob": str(blob), "path": path,
                    "ts": time.time()})
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = state()
            lp = st.get("lastPending") or {}
            le = st.get("lastErr") or {}
            if lp.get("id") == job_id:
                _drop_words_file(path)
                return job_id
            if le.get("id") == job_id:
                raise RuntimeError(str(le.get("m") or "代理拒绝注入"))
            if running_pid() == 0:
                raise RuntimeError("直接注入代理未运行")
            time.sleep(0.05)
        raise RuntimeError("等待代理登记待注入词表超时")
    except Exception:
        _drop_words_file(path)
        raise


def register_blob(blob, words, reg_id=None, timeout=6.0):
    """只登记持久词表（供接管原生转录按钮），不立即改写当前转录。"""
    if not words:
        raise ValueError("empty words")
    st = state()
    prep = st.get("prepared") or {}
    key = str(blob).lower()
    cur = prep.get(key) or {}
    if reg_id and cur.get("id") == reg_id and cur.get("mode") == "register":
        return reg_id
    os.makedirs(INJ_DIR, exist_ok=True)
    tag = reg_id or ("reg-%d" % int(time.time() * 1000))
    h = hashlib.sha1(tag.encode("utf-8")).hexdigest()[:12]
    path = os.path.join(INJ_DIR, "reg_%s.bin" % h)
    need_write = True
    if os.path.isfile(path) and os.path.getsize(path) > 8:
        try:
            with open(path, "rb") as rf:
                need_write = rf.read(4) != b"WVS2"      # 旧 WVS1 残留文件必须按新格式重写
        except OSError:
            need_write = True
    if need_write:
        write_words_bin(path, words)
    try:
        _wait_cmd_slot(2.0)
        _write_cmd({"id": tag, "action": "register", "blob": key, "path": path,
                    "ts": time.time()})
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = state()
            lp = st.get("lastPending") or {}
            le = st.get("lastErr") or {}
            if lp.get("id") == tag:
                _drop_words_file(path)
                return tag
            if le.get("id") == tag:
                raise RuntimeError(str(le.get("m") or "代理拒绝登记词表"))
            if running_pid() == 0:
                raise RuntimeError("直接注入代理未运行")
            time.sleep(0.05)
        raise RuntimeError("等待代理登记词表超时")
    except Exception:
        _drop_words_file(path)
        raise


def wait_injected(job_id, timeout=15.0):
    """等待钩子完成替换（由宿主随后调用 GetTranscription 触发）。返回 (ok, payload)。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = state()
        li = st.get("lastInjected") or {}
        le = st.get("lastErr") or {}
        if li.get("id") == job_id:
            return True, li
        if le.get("id") == job_id:
            return False, le
        if running_pid() == 0:
            return False, {"m": "直接注入代理未运行"}
        time.sleep(0.05)
    return False, {"m": "等待注入完成超时"}


def wait_get(after_seq, first_text=None, timeout=2.0, want_size=None):
    """等钩子上报一次新的 GetTranscriptionSegments（flag=0），返回 blob 指针字符串或 None。

    ★ 序号回退保护（2026-12-30 16:00 官方转录误放行）：钩子脚本重载（Resolve 重启/重连）后
      内部 seq 从 1 重新计数，而调用方手里的 after_seq 属于上一个会话（数值更大）。
      此时只接受「最后一次序号回退之后」的新会话条目，且门槛按 0 处理；旧会话的
      高序号条目绝不能被当成新事件返回（否则可能拿到旧素材句柄）。
    """
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = state()
        try:
            cur_seq = int(st.get("seq") or 0)
        except (TypeError, ValueError):
            cur_seq = 0
        log = st.get("getLog") or []
        if not log:
            lg = st.get("lastGet") or {}
            log = [lg] if lg else []
        eff_after = after_seq
        if cur_seq and cur_seq < after_seq:
            eff_after = 0
            start = 0
            prev = 0
            for i, e in enumerate(log):
                try:
                    s = int(e.get("seq") or 0)
                except (TypeError, ValueError):
                    s = 0
                if s <= prev:
                    start = i
                prev = s
            log = log[start:]
        for lg in reversed(log):
            try:
                seq = int(lg.get("seq") or 0)
            except (TypeError, ValueError):
                seq = 0
            if seq <= eff_after or lg.get("flag") != 0 or not lg.get("blob"):
                continue
            if want_size is not None and lg.get("size") != want_size:
                continue
            if first_text is None:
                return lg.get("blob")
            reals = lg.get("real")
            if reals:
                if reals[0] == first_text:
                    return lg.get("blob")
            else:
                firsts = lg.get("first") or []
                if first_text in firsts:
                    return lg.get("blob")
        time.sleep(0.02)
    return None


def trigger_and_inject(media, job_id, timeout=20.0):
    """调用一次 GetTranscription 触发钩子注入，并等待注入回执。"""
    cur = media.GetTranscription() or {}
    ok, payload = wait_injected(job_id, timeout=timeout)
    return ok, payload, cur


def apply_and_inject(media, blob, job_id, timeout=20.0):
    """接管路径专用：让钩子在 Resolve GUI 线程直接对 blob 执行注入，再回读转录。

    空转录首次点击「转录」时 GetTranscription 不会调用 GetTranscriptionSegments，
    依赖读取点触发的注入永远等不到回执，因此改为主动 applyblob。
    注入后回读必须非空（段数/词数 > 0），否则说明句柄不是目标素材的转录对象。
    """
    _wait_cmd_slot(2.0)
    _write_cmd({"id": "apply-" + job_id, "action": "applyblob", "blob": str(blob),
                "ts": time.time()})
    ok, payload = wait_injected(job_id, timeout=timeout)
    if not ok:
        return ok, payload, {}
    if isinstance(payload, dict) and not payload.get("rv"):
        return False, {"m": "钩子直接注入返回失败（rv=0）", "payload": payload}, {}
    cur = media.GetTranscription() or {}
    segs = cur.get("segments") or []
    words = sum(len(sg.get("words") or []) for sg in segs)
    if not segs or words <= 0:
        return False, {"m": "注入后回读为空（0 段 / 0 词），未写入目标素材",
                       "payload": payload}, cur
    return True, payload, cur
