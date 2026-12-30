# -*- coding: utf-8 -*-
"""AsrDirect 守护进程：把时间线素材的转录直接注入为 Qwen3-ASR 词表（并接管原生转录按钮）。

它做的事（每 check_sec 秒一轮）：
    ① 看 Resolve 当前时间线上的视频片段，取它们背后的素材；
    ② 对每个素材比对"状态文件 + 当前转录指纹"：
         状态一致 → 说明还是我们上次写的，跳过；
         不一致 / 没有状态 → 需要（重新）识别；
    ③ 需要时：跑我们的 ASR → 写 SRT → SetTranscription → 保存工程 → 记状态。

为什么用指纹而不是只看"有没有转录"：
    你或 Resolve 都可能用自带模型重新转写一次；那时候转录不为空，但**不是我们的**。
    状态文件里存的是我们写入内容的指纹，对不上就重做。

安全边界：
    · 只用官方 API（SetTranscription / SaveProject），不碰工程数据库；
    · 识别在同一个进程里串行跑，跑的时候不处理别的素材；
    · 素材文件变了（mtime/size）自动视为需要重做；
    · 想停：关窗口，或在项目根目录建一个 STOP 文件（下一轮会自己退出）。
"""
import ctypes
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import backends  # noqa: E402
import resolve_io  # noqa: E402
import transcription as TR  # noqa: E402
import tctime as _TC  # noqa: E402
import chain_align as CHAIN  # noqa: E402
import statefile  # noqa: E402
import textfix  # noqa: E402
try:
    import subsync as SS  # noqa: E402 字幕联动（v1.0.0 起并入守护进程，不再单独起 worker 进程）
except Exception:
    SS = None
try:
    import direct_inject as direct  # noqa: E402
except Exception:
    direct = None

DAEMON_VERSION = "1.0.6"
STATE_DIR = os.path.join(ROOT, "state")
LOG_FILE = os.path.join(ROOT, "logs", "daemon.log")
STOP_FILE = os.path.join(ROOT, "STOP")
STATUS_LUA = os.path.join(STATE_DIR, "status.lua")
CHECK_FILE = os.path.join(ROOT, "CHECK_NOW")
HB_FILE = os.path.join(STATE_DIR, "hb.txt")
PID_FILE = os.path.join(STATE_DIR, "daemon.pid")
STRIP_FLAG = os.path.join(STATE_DIR, "strip.set")

# 单实例命名互斥量：内核对象随进程存活，进程崩溃由系统自动释放，不依赖文件写入时机
_MUTEX_NAME = "Local\\AsrDirectDaemon"
_MUTEX_HANDLE = [None]
_ERROR_ALREADY_EXISTS = 183


def _acquire_single_instance():
    """取得单实例命名互斥量。返回 "ok"=已持有 / "busy"=已有守护在跑 / "noapi"=不可用。

    旧做法只读 hb.txt 心跳：心跳要等主循环首轮结束才写、进程死后又最多保留 60 秒，
    这期间监视器的多次 tick 或手动启动都能通过检查，于是并发拉起多个守护
    （2026-12-31 08:20 实测 2 秒一个连起 3 个）。互斥量在 main() 最开头创建，
    进程一存活就持有，崩溃也由内核立即释放；因此它取代心跳作为唯一判据
    （崩后若仍用心跳，最长要被挡 60 秒才能重启）。仅当 API 不可用时退回心跳检查。
    """
    if os.name != "nt":
        return "noapi"
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        h = k32.CreateMutexW(None, 0, _MUTEX_NAME)
        err = ctypes.get_last_error()
        if not h:
            return "noapi"
        if err == _ERROR_ALREADY_EXISTS:
            try:
                k32.CloseHandle(ctypes.c_void_p(h))
            except Exception:
                pass
            return "busy"
        _MUTEX_HANDLE[0] = h      # 持有到进程退出（故意不关）
        return "ok"
    except Exception:
        return "noapi"
SUBSYNC_EVENTS = os.path.join(STATE_DIR, "subsync.events.jsonl")   # direct_agent 追加的删除/trim 事件
SUBSYNC_TRACK_FLAG = os.path.join(STATE_DIR, "subsync_track.set")  # 面板「字幕联动」按钮写这个标记文件
DEFAULT_CFG = {"enabled": True, "check_sec": 10, "chars": 12, "model": "",
               "asr_model": "0.6b",
               # 字幕联动：subsync 总开关；subsync_track 显式绑定（"ST1=A1"/"ST1=V1"），
               # 空或 "off" = 不绑定（不猜轨道，避免默认把字幕链到错误片段上）
               "subsync": True, "subsync_track": "",
               # 识别语言与热词：asr_prompt 会进 ASR 缓存签名；改它 = 重跑识别，不是只改字。
               "asr_lang": "Chinese",
               "asr_prompt": "",
               # 批量解码大小（2026-12-30 17:48 起默认 "auto"）：auto = 0.6B 用 8 段（实测比 4 快约 27%）、
               # 1.7B 用 4 段；数值字符串照旧（1 = 逐段，逐字一致）；无法识别退回 4。
               "asr_batch": "auto",
               "align_device": "gpu",
               # 空闲卸载：模型常驻约 3-5 GB 显存，空闲久了要还给 Resolve。
               "idle_unload_sec": 1800,
               # 面板刷新：写完转录后触发 Resolve 重绘（page / timeline / none）。
               # 默认 timeline：不切页面；page 会切到媒体页再切回（会闪一下）。
               "refresh_mode": "timeline",
               # 纠正词典：识别完先按「纠正词典.txt」换字再建 doc；只换字不动时间轴。
               "dict_fix": True,
               "dict_groups": [],
               # 标点风格（2026-12-30 16:40 起语义调整）：True = 落轨字幕去掉全部标点（默认）；
               # False = 落轨字幕保留标点。转录编辑页/转录 blob 恒保留标点，不受此开关影响
               # （去标点在钩子字幕行生成 0x27f3240 阶段执行，不再删 blob 词文本）。
               "strip_punct": True,
               # 同时导出 SRT 到素材目录（不可写时放 output\）。
               "srt_export": True,
               # 直接注入：在当前时间线素材的转录读取点，换入 Qwen 词表。
               "direct_inject": True,
               # 随 DaVinci 启停：Resolve 退出后守护自动退出（不再常驻）。
               "auto_exit_with_resolve": True}


class Stopped(Exception):
    """用户在识别过程中点了停止。"""


class _TakeoverCancelled(Exception):
    """接管官方转录后，用户在进度窗点了取消（或接管被超时放行）。"""


class _WaitResolve(Exception):
    """刚检测到 Resolve 进程启动/重开，先等它加载工程再连接脚本。"""


_LOG_ROT = {"checked": 0.0}
_LOG_MAX_BYTES = 5 * 1024 * 1024     # 单个日志上限：超过就转存 daemon.log.1


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        # ★ 2026-12-28：按大小轮转（只留一份旧的）。Resolve 长期没开时守护
        #   仍会周期性探测连接，以前日志只增不减；每 30 秒最多查一次大小。
        now = time.time()
        if now - _LOG_ROT["checked"] > 30:
            _LOG_ROT["checked"] = now
            try:
                if os.path.getsize(LOG_FILE) > _LOG_MAX_BYTES:
                    old = LOG_FILE + ".1"
                    try:
                        os.remove(old)
                    except OSError:
                        pass
                    os.replace(LOG_FILE, old)
            except OSError:
                pass
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass




_STATUS_LOCK = threading.RLock()


def write_status(**kw):
    """给 UI 读的状态文件：纯文本 key=value，一行一个。

    ★ 不用 Lua 表：UI 那边就不需要 dofile（避免"状态目录里被放一个文件
      就等于任意代码执行"的面），也不会因为素材名带换行把文件写坏。
    ★ 心跳线程与主线程都会写：加锁 + 唯一临时文件名，避免 Windows 上并发
      rename 互相踩到（EPERM）或读到半截。
    """
    tmp = ""
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        lines = []
        for k, v in kw.items():
            s = str(v)
            s = s.replace("\r", " ").replace("\n", " ").replace("\t", " ")
            lines.append("%s=%s" % (k, s))
        with _STATUS_LOCK:
            tmp = "%s.%d.%d.tmp" % (STATUS_LUA, os.getpid(), threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            os.replace(tmp, STATUS_LUA)   # 原子替换，UI 不会读到半截
            tmp = ""
    except OSError:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _write_json_atomic(path, data, tries=10):
    """小 JSON 文件原子写回（config.json）：失败时保留旧文件并清理临时文件。"""
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    last = None
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        for _ in range(tries):
            try:
                os.replace(tmp, path)
                return
            except OSError as e:
                last = e
                time.sleep(0.02)
        raise last
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


_last_pub = [0.0]
_Q = {"total": 0, "idx": 0}      # 当前队列：总数 / 第几个（给状态文件用）
_LOG_PROJECT = [""]              # 当前日志对应的工程（换工程就清空日志）
_JOB = {"status": "", "last": ""}   # 官方任务状态（Project 级 API）
_JOB_SEQ = [0]                      # 官方任务"完成"的次数；变了就说明有人转过

# Project.GetTranscribeAudioStatus() 返回 {'JobStatus': '...'}。
# 文档没列取值，实测见过 Inactive / Cancelled；下面按"非终态即运行中"处理。
_JOB_TERMINAL = {"", "inactive", "completed", "complete", "cancelled",
                 "canceled", "failed", "error", "done", "idle", "none"}


def _job_snapshot(proj, api="GetTranscribeAudioStatus"):
    """官方任务快照：(JobStatus, 是否在跑, 原始 dict, 给人看的说明串)。

    21.2.2 的 TranscribeAudioStatus 字段：JobStatus / CompletionPercentage /
    CurrentClipIndex / TotalClips / EstimatedTimeRemaining / Error。
    ★ 官方文档提醒：这是 app 级状态，可能滞后、不带素材标识 —— 所以这里
      只拿它补充提示、避免把"仍在跑"误判成完成；真正完成证据仍是
      GetTranscription() 非空。API 缺失/异常时返回空值（退回旧行为）。
    """
    try:
        fn = getattr(proj, api, None)
        raw = (fn() or {}) if fn is not None else {}
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    st = str(raw.get("JobStatus") or "")
    running = st.strip().lower() not in _JOB_TERMINAL
    bits = []
    if st:
        bits.append(st)
    try:
        pct = int(raw.get("CompletionPercentage"))
        if pct > 0:
            bits.append("%d%%" % pct)
    except (TypeError, ValueError):
        pass
    try:
        ci = int(raw.get("CurrentClipIndex"))
        tc = int(raw.get("TotalClips"))
        if tc > 0 and ci > 0:
            bits.append("片段 %d/%d" % (ci, tc))
    except (TypeError, ValueError):
        pass
    try:
        eta = int(raw.get("EstimatedTimeRemaining"))
        if eta > 0:
            bits.append("剩余约 %d 秒" % eta)
    except (TypeError, ValueError):
        pass
    err = str(raw.get("Error") or "").strip()
    if err:
        bits.append("错误：%s" % err[:80])
    return st, running, raw, "，".join(bits)


def _native_job(proj, api="GetTranscribeAudioStatus"):
    """(状态字符串, 是否正在跑)。API 不存在/异常时当"没在跑"。"""
    st, running, _raw, _txt = _job_snapshot(proj, api)
    return st, running






def _proj_drop_frame(proj=None, tl=None):
    """工程/时间线的 Drop-Frame 开关（都查不到当 False）。"""
    try:
        if tl is not None and TR.drop_frame_of(tl):
            return True
    except Exception:
        pass
    try:
        if proj is not None and TR.drop_frame_of(proj):
            return True
    except Exception:
        pass
    return False






def _clip_start_frame(media, fps, drop_frame=False):
    """素材 Start TC 的帧号（0 = 从 00:00:00:00 起算）。实现统一在 transcription。"""
    return TR.media_start_frame(media, fps, drop_frame=drop_frame)


def _clip_fps(media, default=30.0):
    """素材自身帧率（MediaPoolItem.GetClipProperty('FPS')）。

    官方 SetTranscription 校验时间码时按素材帧率（时间码字段 0..round(fps)-1），
    不是时间线帧率。例如 22fps 素材放进 30fps 时间线，30fps 编码的时间码里
    会出现 :22..:29，SetTranscription 会直接返回 False。
    读取失败/非法时退回时间线帧率。
    """
    try:
        raw = str(media.GetClipProperty("FPS") or "").strip()
        m = re.search(r"(\d+(?:\.\d+)?)", raw)
        if m:
            f = float(m.group(1))
            if 1.0 < f < 240.0:
                return f
    except Exception:
        pass
    try:
        return float(default or 30.0)
    except (TypeError, ValueError):
        return 30.0










def _force_refresh(rs, cfg):
    """让 Resolve 的转录面板重绘。

    官方转录完成时 Resolve 会自动打开/刷新转录面板；我们用 SetTranscription
    写进去之后面板**不会**自己重绘 —— 实测必须切一次页面再切回来才显示新文字。
    OpenPage 就是官方切页面的接口，所以用一次往返来触发同样的重绘。
    """
    mode = str(cfg.get("refresh_mode") or "timeline").strip().lower()
    if mode == "none":
        return "none"
    p = None
    try:
        p = rs.GetProjectManager().GetCurrentProject()
    except Exception:
        p = None
    if mode != "page" or p is None:
        try:
            t = p.GetCurrentTimeline() if p is not None else None
            if t is not None:
                p.SetCurrentTimeline(t)
                return "timeline"
        except Exception as e:
            log("  刷新面板失败（不影响写入）：%s" % e)
        return "none"
    try:
        cur = str(rs.GetCurrentPage() or "").strip().lower()
    except Exception:
        cur = ""
    if not cur:
        try:
            t = p.GetCurrentTimeline()
            if t is not None:
                p.SetCurrentTimeline(t)
                return "timeline"
        except Exception as e:
            log("  刷新面板失败（不影响写入）：%s" % e)
        return "none"
    other = "edit" if cur == "media" else "media"
    try:
        rs.OpenPage(other)
        time.sleep(0.4)
        rs.OpenPage(cur)
    except Exception as e:
        log("  刷新面板失败（不影响写入）：%s" % e)
        return "none"
    return "page:%s→%s→%s" % (cur, other, cur)


# ── 识别结果缓存：内存 + 磁盘两层，只缓存原始识别块/逐字时间 ────────────
#   ★ 2026-12-28：以前只有进程内内存（8 条、1 小时过期、重启即失），
#     所以"改词典不重跑识别"只在守护没重启/没被挤出/1 小时内成立；
#     切「去除标点」更是必未命中（键里带着 strip_punct）。现在把同一份
#     原始识别块落盘到 state/asr_cache/，键只用 ASR 产物签名（asr_sig：
#     模型/语言/热词/每行字数/批量），去标点/词典/AI 校正都不进键 ——
#     以后无论守护重启、切标点还是改词典，都能直接复用识别结果，
#     跳过 ffmpeg + VAD + 识别 + 对齐。doc 永远现算、不缓存（官方结构
#     可能被重新转录，缓存 doc 会拿旧结构覆盖新官方）。
_DOC_CACHE = {}
_DOC_CACHE_MAX = 8
_ASR_CACHE_DIR = os.path.join(STATE_DIR, "asr_cache")
_ASR_CACHE_KEEP = 100          # 磁盘缓存最多保留多少份素材（按最近使用淘汰）


def _asr_sig(cfg):
    """识别产物签名：状态设置签名 + 模型【内容】指纹。

    ★ 2026-12-28：磁盘缓存跨重启保留，模型目录若被原地覆盖（安装器重装、
      同名升级），只靠 0.6b/1.7b 这个名字会继续命中旧模型产出的文字与时间。
      追加引擎侧的模型内容指纹（与分段缓存同一函数，按 stat 记忆化，开销很小）；
      取不到模型信息时退回纯设置签名，不影响识别本身。
    """
    sig = statefile.asr_sig(cfg)
    try:
        import asr_engine as _AE
        asr_path, _align = _AE.resolve_models(cfg.get("asr_model"))
        msig = _AE._model_sig(asr_path)
        if msig:
            sig += "-M" + str(msig)
    except Exception:
        pass
    return sig


def _cache_key(media, mpath, cfg):
    """→ (内存键, 磁盘路径)。键只含会改变 ASR 产物本身的设置。"""
    try:
        st = os.stat(mpath)
        mtime, size = int(st.st_mtime), st.st_size
    except OSError:
        mtime, size = 0, 0
    try:
        uid = media.GetUniqueId() or mpath
    except Exception:
        uid = mpath
    slot = "%s|%d|%d" % (uid, mtime, size)
    key = "%s|%s" % (slot, _asr_sig(cfg))
    disk = os.path.join(
        _ASR_CACHE_DIR,
        hashlib.sha1(slot.encode("utf-8", "replace")).hexdigest()[:20] + ".json")
    return key, disk


def _mem_put(key, rec):
    _DOC_CACHE[key] = rec
    while len(_DOC_CACHE) > _DOC_CACHE_MAX:
        oldest = min(_DOC_CACHE, key=lambda k: _DOC_CACHE[k]["t"])
        _DOC_CACHE.pop(oldest, None)


def _cache_get(key, disk_path=None, sig="", need_words=False):
    """先查内存（1 小时内有效），再查磁盘（素材不变 + 签名相同就有效）。

    返回 None 或 {"blocks", "words", "need_words", "t"}；磁盘命中会回填内存。
    ★ need_words：原生转录要对齐官方结构，必须拿到逐字时间。文件夹模式
      识别时没有对齐（need_words=False，缓存里 words 为空），那份不能拿来
      满足原生转录，视为未命中重跑。
    """
    now = time.time()
    hit = _DOC_CACHE.get(key)
    if hit:
        try:
            stale = (now - float(hit.get("t") or 0)) > 3600
        except (TypeError, ValueError):
            stale = True
        if stale:
            _DOC_CACHE.pop(key, None)
            hit = None
        elif need_words and not (hit.get("need_words") and hit.get("words")):
            # ★ 2026-12-28 审查修正：内存记录标了 need_words 但词时间为空
            #   （识别成功、对齐降级）也不能给原生转录用，否则会退回假时间。
            hit = None
    if hit:
        return hit
    if not disk_path:
        return None
    try:
        with open(disk_path, "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("sig") != sig:
        return None
    # ★ 2026-12-28 审查加固：缓存文件损坏/被改写时不崩、不把坏时间送给对齐。
    #   块与词都要求是三段结构、时间有限且不倒退；文本必须是字符串。
    try:
        raw_blocks = d.get("blocks") or []
        raw_words = d.get("words") or []
        if not isinstance(raw_blocks, list) or not isinstance(raw_words, list):
            return None
        blocks = []
        for b in raw_blocks:
            if not isinstance(b, (list, tuple)) or len(b) < 3 \
                    or not isinstance(b[2], str):
                return None
            s0, e0 = float(b[0]), float(b[1])
            if not (math.isfinite(s0) and math.isfinite(e0)) or e0 < s0:
                return None
            blocks.append((s0, e0, b[2]))
        words = []
        for w in raw_words:
            if not isinstance(w, (list, tuple)) or len(w) != 3 \
                    or not isinstance(w[0], str):
                return None
            ws, we = float(w[1]), float(w[2])
            if not (math.isfinite(ws) and math.isfinite(we)) or we < ws:
                return None
            words.append([w[0], ws, we])
    except (TypeError, ValueError, IndexError):
        return None
    if not blocks:
        return None
    if need_words and not (d.get("need_words") and words):
        return None
    rec = {"blocks": blocks, "words": words,
           "need_words": bool(d.get("need_words")), "t": now}
    _mem_put(key, rec)
    return rec


def _prune_asr_cache():
    try:
        names = [n for n in os.listdir(_ASR_CACHE_DIR) if n.endswith(".json")]
    except OSError:
        return
    if len(names) <= _ASR_CACHE_KEEP:
        return
    paths = [os.path.join(_ASR_CACHE_DIR, n) for n in names]
    try:
        paths.sort(key=lambda p: os.path.getmtime(p))
    except OSError:
        return
    for p in paths[:len(paths) - _ASR_CACHE_KEEP]:
        try:
            os.remove(p)
        except OSError:
            pass


def _disk_put(disk_path, sig, blocks, words, need_words):
    tmp = "%s.%d.tmp" % (disk_path, os.getpid())
    try:
        os.makedirs(_ASR_CACHE_DIR, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"sig": sig, "need_words": bool(need_words),
                       "t": time.time(),
                       "blocks": [list(b) for b in blocks],
                       "words": [list(w) for w in (words or [])]}, f,
                      ensure_ascii=False)
        os.replace(tmp, disk_path)
    except (OSError, TypeError, ValueError) as e:
        # ★ 2026-12-28 审查修正：写失败时删掉残留的临时文件，避免越积越多
        try:
            os.remove(tmp)
        except OSError:
            pass
        log("  写识别磁盘缓存失败（不影响本次结果）：%s: %s"
            % (type(e).__name__, e))
        return
    _prune_asr_cache()


def _cache_put(key, blocks, words=None, disk_path=None, sig="",
               need_words=False):
    """只缓存**原始识别块**，不缓存 doc（doc 每次现算，见上）。

    ★ 1.3.6.4：逐字时间线（words）和块是同一份 ASR 产物，必须一起缓存 ——
      只缓存块的话，命中缓存的那一轮就退回"段内均分假时间"，同一素材
      两次运行的结果会不一致。
    ★ 2026-12-28：同时原子写磁盘；写失败只记一行，不影响本次识别结果。
    """
    rec = {"blocks": blocks, "words": words or [],
           "need_words": bool(need_words), "t": time.time()}
    _mem_put(key, rec)
    if disk_path:
        _disk_put(disk_path, sig, blocks, rec["words"], need_words)


def _rotate_log(project_name):
    """新工程/新会话：旧日志转存为 daemon.log.1，再开新日志（不直接丢弃）。"""
    try:
        old = LOG_FILE + ".1"
        moved = False
        try:
            os.remove(old)
        except OSError:
            pass
        try:
            os.replace(LOG_FILE, old)
            moved = True
        except OSError:
            moved = False
        # 轮转失败（例如旧日志被占用）时改为追加，不能把历史日志直接截断
        mode = "w" if (moved or not os.path.exists(LOG_FILE)) else "a"
        with open(LOG_FILE, mode, encoding="utf-8") as f:
            f.write("%s === 工程：%s ===\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), project_name or "（未命名）"))
    except OSError:
        pass


def _pub(cfg, **kw):
    """写状态 + 心跳。识别这种长任务期间也要调，否则 UI 会以为守护挂了。"""
    kw.setdefault("t", int(time.time()))
    kw.setdefault("running", 1)
    kw.setdefault("check_sec", int(cfg.get("check_sec") or 10))
    kw.setdefault("timeline", "")
    kw.setdefault("media", "")
    kw.setdefault("state", "")
    kw.setdefault("pct", 0)
    # 识别模型二选一：面板要把当前选择显示出来
    kw.setdefault("asr_model", str(cfg.get("asr_model") or "0.6b"))
    kw.setdefault("auto_exit", 1 if cfg.get("auto_exit_with_resolve", True) else 0)
    # 字幕联动：当前绑定（空 = 关）与面板可循环的选项列表
    kw.setdefault("subsync_track", str(cfg.get("subsync_track") or ""))
    kw.setdefault("subsync_opts", (SS.UI.get("opts") if SS is not None else "off|ST1=A1|ST1=V1"))
    with _STATUS_LOCK:
        write_status(**kw)
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(HB_FILE, "w", encoding="utf-8") as f:
                f.write("%d" % int(time.time()))
        except OSError:
            pass



REFRESH_FLAG = os.path.join(STATE_DIR, "refresh_mode.set")
# 识别模型二选一（1.7B 准 / 0.6B 快）—— 面板上的枚举按钮写这个标记文件
ASR_MODEL_FLAG = os.path.join(STATE_DIR, "asr_model.set")

# 等待循环要盯的全部信号文件：出现任何一个就立刻醒
# （否则用户点了开关要等一整轮 check_sec 才看到变化）
TRANSCRIBE_FLAG = os.path.join(STATE_DIR, "transcribe.set")   # 钩子拦截官方转录→唤醒守护
_SIGNALS = (CHECK_FILE, STOP_FILE, STRIP_FLAG, REFRESH_FLAG, ASR_MODEL_FLAG, TRANSCRIBE_FLAG,
            SUBSYNC_TRACK_FLAG)

# 取值类设置只认白名单里的值
_REFRESH_MODES = ("page", "timeline", "none")
# 识别模型二选一。1.7B 准但慢、显存 3.9 GB；0.6B 快、显存约 1.4 GB。
_ASR_MODELS = ("1.7b", "0.6b")

# 布尔类：(标记文件, 配置键, 面板上的名字, 配置里没这个键时的默认值)
_UI_FLAGS = ((STRIP_FLAG, "strip_punct", "去除标点", True),)
# 取值类：(标记文件, 配置键, 面板上的名字, 允许的取值；None = 任意字符串，另用 _UI_VALIDATORS 校验)
_UI_VALUES = ((REFRESH_FLAG, "refresh_mode", "写完刷新", _REFRESH_MODES),
              (ASR_MODEL_FLAG, "asr_model", "识别模型", _ASR_MODELS),
              (SUBSYNC_TRACK_FLAG, "subsync_track", "字幕联动", None))
# 取值校验（None = 不额外校验）：字幕联动只认 ""/off/STn=Xm。
# subsync 模块不可用时用内置校验（与 subsync.valid_binding_str 同规则），避免标记文件永远被拒。
def _valid_subsync_track(v):
    if SS is not None:
        return SS.valid_binding_str(v)
    s = str(v or '').strip()
    if s == '' or s.lower() == 'off':
        return True
    m = re.match(r'^ST(\d+)=([AV])(\d+)$', s.upper().replace(' ', ''))
    if not m:
        return False
    return 1 <= int(m.group(1)) <= 99 and 1 <= int(m.group(3)) <= 99


_UI_VALIDATORS = {"subsync_track": _valid_subsync_track}
# 取值归一（落盘前）："off" 统一存成空串
_UI_NORMALIZE = {"subsync_track": (lambda v: "" if str(v).strip().lower() in ("", "off") else str(v).strip().upper())}


def _read_flag(flag):
    """读一个面板标记文件并删掉它；返回内容（去首尾空白），没有/读失败返回 None。"""
    try:
        if not os.path.exists(flag):
            return None
        # ★ 用 utf-8-sig 读：记事本另存的标记文件带 BOM，
        #   utf-8 读出来前面会挂一个 \ufeff，取值就被白名单拒了
        #   （实测：写 "0.6b" 带 BOM → 日志报「忽略认不出的取值」）。
        with open(flag, "r", encoding="utf-8-sig") as f:
            raw = f.read().strip()
        os.remove(flag)
        return raw
    except OSError:
        return None


def _apply_ui_toggle(cfg):
    """面板改的设置：读 state\\*.set 标记文件 → 改 cfg → 写回 config.json。

    布尔类：内容不是 "0"/""/"false" 就当开。
    取值类：原样采用，但只认白名单里的值；
            认不出的值保持原样并记一行日志 —— 面板上一个手滑不至于把配置写坏。
    """
    changed = []
    for flag, key, label, default in _UI_FLAGS:
        raw = _read_flag(flag)
        if raw is None:
            continue
        want = raw not in ("0", "", "false", "False")
        if bool(cfg.get(key, default)) != want:
            cfg[key] = want
            changed.append("%s = %s" % (label, "开" if want else "关"))
    for flag, key, label, allowed in _UI_VALUES:
        raw = _read_flag(flag)
        if raw is None:
            continue
        val = raw
        if allowed is not None and val not in allowed:
            log("%s：忽略认不出的取值 %r（保持 %r）" % (label, val, cfg.get(key)))
            continue
        _vfn = _UI_VALIDATORS.get(key)
        if _vfn is not None and not _vfn(val):
            log("%s：忽略认不出的取值 %r（保持 %r）" % (label, val, cfg.get(key)))
            continue
        _nfn = _UI_NORMALIZE.get(key)
        if _nfn is not None:
            val = _nfn(val)
        if str(cfg.get(key) or "") != val:
            cfg[key] = val
            changed.append("%s = %s" % (label, val or "（无）"))
    if not changed:
        return cfg
    try:
        _write_json_atomic(os.path.join(ROOT, "config.json"), cfg)
        log("设置变更：" + "；".join(changed))
    except OSError as e:
        log("写配置失败：%s" % e)
    return cfg


def load_cfg():
    p = os.path.join(ROOT, "config.json")
    cfg = dict(DEFAULT_CFG)
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        if isinstance(d, dict):
            cfg.update(d)
    except (OSError, ValueError):
        pass
    return cfg


def _fp(tr):
    """转录内容指纹：所有 word 文本拼起来取 sha1，再带段数。"""
    return statefile.fp(tr)


def _same_text(doc_a, doc_b):
    """判断两份转录是不是同一段文字。

    Resolve 读回时会重新分段、插入 "(...)"，所以不能比指纹/段数；
    去标点后取前 24 字互相包含即可（足够区分"被官方覆盖"这种情况）。
    """
    def txt(d):
        try:
            segs = (d or {}).get("segments") or []
            return TR.strip_punctuation(
                "".join(w.get("text", "") for s in segs
                        for w in (s.get("words") or [])))
        except Exception:
            return ""
    a, b = txt(doc_a), txt(doc_b)
    if not a or not b:
        return False
    return a[:24] in b or b[:24] in a




def _load_state(media_path):
    return statefile.load(media_path)




def _cfg_sig(cfg):
    """状态指纹：识别风格 + 纠正词典。任一改动，已有素材都按新设置重做一遍。"""
    return statefile.sig(cfg)


def _save_state(media_path, fp, segs, sig="", job_seq=None, tr=None):
    try:
        statefile.save(media_path, fp, segs, sig,
                       job_seq=(_JOB_SEQ[0] if job_seq is None else job_seq),
                       struct_value=statefile.struct(tr) if tr else "",
                       tr=tr)
    except Exception as e:
        log("写状态失败：%s" % e)


def _needs_work(media, mpath, sig="", job_seq=None, fresh_secs=60.0):
    """(需要做吗, 原因)。

    ★ 快速通道：文件没变 + 没有新任务 + 最近刚查过（fresh_secs 内）
      就**不读整份转录**——长素材一次 GetTranscription 要序列化几千个词，
      每 3 秒读一遍是最大的开销。fresh_secs 必须明显大于轮询周期 check_sec
      （默认 60 秒 vs 10 秒），否则每个轮询周期都会落回全量读取。
    """
    try:
        st = os.stat(mpath)
    except OSError:
        return False, "文件不存在"
    stt = _load_state(mpath)
    same_file = bool(stt) and stt.get("mtime") == int(st.st_mtime) \
        and stt.get("size") == st.st_size
    if same_file:
        if stt.get("sig") != sig:
            return True, "设置改了（重新生成字幕风格）"
        if stt.get("fp") == "EMPTY":
            return False, "无语音（已跳过）"
        fresh = (time.time() - float(stt.get("t") or 0)) < fresh_secs
        no_new_job = (job_seq is None or stt.get("job_seq") == job_seq)
        if fresh and no_new_job:
            return False, "已就绪"
    cur = media.GetTranscription() or {}
    fp, segs = _fp(cur)
    if segs == 0:
        return True, "还没有转录"
    if same_file and stt.get("fp") == fp:
        # 指纹命中：回写状态刷新时间戳与 job_seq，让快速通道覆盖更久
        # （减少每轮 GetTranscription 的序列化开销），同时补上老状态缺的 struct。
        _save_state(mpath, fp, segs, sig, job_seq=job_seq, tr=cur)
        return False, "已替换"
    # ★ 人工改字保护（含在 Resolve 里拆分/合并段落）：
    #   开头 24 字一致 + 官方转录任务序号没变 ⇒ 文字是人改的，保留现文字。
    old_head = (stt or {}).get("head") or ""
    new_head = statefile.head(cur)
    job_same = bool(stt is not None and
                    (job_seq is None or stt.get("job_seq") == job_seq))
    head_near = False
    if old_head and new_head:
        if (old_head == new_head or old_head[:24] in new_head
                or new_head[:24] in old_head):
            head_near = True
        else:
            try:
                import difflib
                head_near = (difflib.SequenceMatcher(
                    None, old_head[:24], new_head[:24]).ratio() >= 0.6)
            except Exception:
                head_near = False
    if same_file and job_same and head_near:
        _save_state(mpath, fp, segs, sig, job_seq=job_seq, tr=cur)
        log("  文字被人工改过（开头一致），保留现文字，不重做")
        return False, "文字已人工修改（保留）"
    # 指纹变了不等于要重做：段边界、段数、说话人全都没动，说明只是**文字**
    # 被人改过（在 Resolve 面板里改字，或别的脚本写了文字）。这是人家想要的
    # 结果，拿原始 ASR 盖回去就是事故 —— 采纳现文字，把状态记成"我们的"。
    # 官方重新转录一定会动段边界，所以这条不会挡掉真正的重做。
    st_struct = (stt or {}).get("struct") or ""
    st_seq = (stt or {}).get("job_seq")
    seq_ok = (job_seq is None or st_seq is None or st_seq == job_seq)
    if same_file and seq_ok and st_struct and st_struct == statefile.struct(cur):
        _save_state(mpath, fp, segs, sig, job_seq=job_seq, tr=cur)
        log("  文字被人工改过（结构未变），保留现文字，不重做")
        return False, "文字已人工修改（保留）"
    return True, "转录不是我们的（或素材变了）"


# ── 失败退避：同一素材连续失败就拉开重试间隔，别每轮都重试、每轮都弹窗 ──
_FAIL = {}            # mpath -> {"n": 连续失败次数, "t": 上次失败时刻, "msg": 原因, "sig": 配置签名, "mtime": ..., "size": ...}
_FAIL_MAX = 3         # 超过这个次数后进入长冷却（不是永久放弃）
_FAIL_WAIT = (120, 600)   # 第 1 次失败后等 2 分钟，第 2 次后等 10 分钟
_FAIL_LONG_WAIT = 1800    # 连续失败 3 次以上：每 30 分钟再试一次
_LAST_FAIL = [""]     # 最近一次失败原因，供 do_direct → run_direct 传话
# 已预识别、但 Resolve 尚未建立转录句柄的素材：mpath -> {"t": 首次等待时刻}。
# 这类素材不重复识别、不计失败；等 Resolve 里出现转录后下一轮自动注入。
_WAIT = {}
_QH_ACTIVE = [False]  # 本轮是否有官方转录被 Qwen 接管（钩子 qhold）
_WAIT_LOG = {}        # mpath -> 上次“等待注入句柄”日志时刻（节流）
_WAIT_STATE = "已预识别，等待转录句柄（在 Resolve 转录后自动注入）"


def _fail_note(mpath, cfg, msg):
    """记一次失败，返回连续失败次数。"""
    fd = _FAIL.get(mpath)
    sig = _cfg_sig(cfg)
    if not fd or fd.get("sig") != sig:
        fd = {"n": 0, "sig": sig}
    fd["n"] = int(fd.get("n") or 0) + 1
    fd["t"] = time.time()
    fd["msg"] = msg or ""
    try:
        st = os.stat(mpath)
        fd["mtime"] = int(st.st_mtime)
        fd["size"] = st.st_size
    except OSError:
        pass
    _FAIL[mpath] = fd
    return fd["n"]


def _fail_gate(mpath, cfg):
    """要不要因为上次失败而跳过。返回 (跳过吗, 说明)。"""
    fd = _FAIL.get(mpath)
    if not fd or fd.get("sig") != _cfg_sig(cfg):
        return False, ""
    # 素材文件被替换/修改 → 重置失败计数，立刻重试
    try:
        st = os.stat(mpath)
        if (fd.get("mtime") is not None and fd.get("mtime") != int(st.st_mtime)) \
                or (fd.get("size") is not None and fd.get("size") != st.st_size):
            _FAIL.pop(mpath, None)
            return False, ""
    except OSError:
        pass
    n = int(fd.get("n") or 0)
    if n >= _FAIL_MAX:
        wait = _FAIL_LONG_WAIT
        note = "连续失败 %d 次：%s" % (n, fd.get("msg") or "")
    else:
        wait = _FAIL_WAIT[min(max(n, 1), len(_FAIL_WAIT)) - 1]
        note = fd.get("msg") or ""
    left = int(wait - (time.time() - float(fd.get("t") or 0)))
    if left > 0:
        return True, "上次失败，%d 秒后重试（%s）" % (left, note)
    return False, ""










class Worker:
    """识别后端 + 写入通道都从配置里取，换实现只改 config.json。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.backend = self._make_backend(cfg)
        self._bspec = self._spec_of(cfg)
        self.last_stats = {}          # 最近一次识别的诊断信息
        log("后端：%s（可用=%s）" % (self.backend.name, self.backend.available()))
        if not self.backend.available():
            log("后端不可用：%s" % self.backend.reason())

    @staticmethod
    def _spec_of(cfg):
        """当前配置下的（识别模型, 对齐器设备, 批量大小）—— 变了就得重建后端。"""
        return (((cfg.get("model") or None) or (cfg.get("asr_model") or None) or ""),
                (cfg.get("align_device") or ""),
                str(cfg.get("asr_batch") or ""),
                str(cfg.get("asr_lang") or ""),
                str(cfg.get("asr_prompt") or ""))

    @staticmethod
    def _make_backend(cfg):
        """按配置造后端。"""
        return backends.get(cfg.get("backend"),
                            # ★ 识别模型：model 是高级自定义路径（优先）；
                            #   asr_model 是面板上的规格二选一（1.7b / 0.6b）。
                            model=((cfg.get("model") or None)
                                   or (cfg.get("asr_model") or None)),
                            log=log,
                            # ★ 对齐器放哪个设备：gpu（默认）/ cpu / auto。
                            #   实测对齐器留在 GPU 才是快的那个：搬去 CPU 慢的
                            #   是对齐本身（28 倍），整条管线慢 2.9 倍
                            #   （详见 asr_engine.py 顶部 ALIGN_DEVICE）。
                            align_device=(cfg.get("align_device") or None),
                            # ★ 批量识别：一次 generate 处理几段（1 = 逐段跑）
                            asr_batch=(cfg.get("asr_batch") or None),
                            # ★ 识别语言 + 热词（默认 Chinese / 空，旧行为不变）
                            asr_prompt=(cfg.get("asr_prompt") or None),
                            lang=(cfg.get("asr_lang") or None))

    def sync_backend(self, cfg):
        """配置换了识别模型 / 对齐器设备 → 重建后端。

        ★ 为什么必须重建：Engine 是后端懒加载后缓存下来的，不重建的话
          用户在面板上把模型换成 0.6B，守护还在用 1.7B 跑 —— 界面上写着
          "0.6B"实际跑的是 1.7B，跟"字数限制永远 12"是同一类
          "看着生效其实没有"的坑。换之前先把旧模型卸掉，显存别白白占着。
        """
        self.cfg = cfg
        spec = self._spec_of(cfg)
        if spec == getattr(self, "_bspec", None):
            return False
        self._bspec = spec
        log("识别设置变更：模型 %s / 对齐器 %s / 批量 %s / 语言 %s / 提示词 %s → 重建后端"
            % (spec[0] or "0.6b（默认）", spec[1] or "gpu（默认）",
               spec[2] or "4（默认）", spec[3] or "Chinese",
               (spec[4] or "（空）")[:40]))
        try:
            self.backend.unload(log=log)
        except Exception as e:
            log("换模型时卸载旧模型失败：%s: %s" % (type(e).__name__, e))
        self.backend = self._make_backend(cfg)
        return True

    def transcribe(self, path, on_progress=None, on_stage=None, need_words=False,
                   on_batch=None):
        blocks = self.backend.transcribe(path,
                                          chars=int(self.cfg.get("chars") or 12),
                                          log=log, progress=on_progress,
                                          stage=on_stage,
                                          need_words=need_words,
                                          batch_progress=on_batch)
        # ★ 把后端的诊断信息带出来（失败段数 / 首个错误）。
        #   没有它，上层分不清"这段没声音"和"所有片段都抛异常"。
        self.last_stats = getattr(self.backend, "last_stats", None) or {}
        return blocks

    def unload(self):
        """空闲卸载后端模型（释放显存）。后端不支持时返回 0。"""
        try:
            return self.backend.unload(log=log)
        except Exception as e:
            log("卸载后端失败：%s: %s" % (type(e).__name__, e))
            return 0


# ── 空闲卸载：模型常驻约 3.6 GB 显存，空闲一段时间就还给 Resolve ─────
#   实测 8 GB 卡上，本地识别跑完后总占用 7.6 GB；此时用户再点官方转录，
#   官方还要 +0.3 GB，直接顶到上限。所以必须有这一步。
_IDLE = {"last": time.time(), "done": False}


def _touch_work():
    """有活干了：重置空闲计时，并允许下一次卸载。"""
    _IDLE["last"] = time.time()
    _IDLE["done"] = False


def _idle_unload(worker, cfg):
    sec = int(cfg.get("idle_unload_sec") or 0)
    if sec <= 0 or _IDLE["done"]:
        return
    idle = time.time() - _IDLE["last"]
    if idle < sec:
        return
    freed = worker.unload()
    _IDLE["done"] = True
    log("空闲 %d 秒，卸载模型（释放约 %d MB 显存）" % (int(idle), freed))


def _source_time_cues(blocks, fps):
    return [(_TC.seconds_to_frame(s, fps), _TC.seconds_to_frame(e, fps), t)
            for s, e, t in blocks]


def _fix_dict(blocks, cfg):
    """按纠正词典换字。返回新 blocks；没开或词典为空时原样返回。

    词典是"改一次永久生效"的那一层：不重跑 ASR、不动时间轴，只把识别出来
    的错字换成对的（某错字 → 某药材）。改完保存词典，下一轮自动按新词典重写。
    """
    if not cfg.get("dict_fix", True):
        return blocks
    try:
        rules = textfix.load(groups=cfg.get("dict_groups"))
    except Exception as e:
        log("  纠正词典读入失败（本轮不修正）：%s: %s" % (type(e).__name__, e))
        return blocks
    if not rules:
        for p in rules.problems[:3]:
            log("  纠正词典：%s" % p)
        return blocks
    if rules.enabled is not None:
        log("  纠正词典启用分组：%s（共 %d 条有效规则）"
            % ("、".join(sorted(rules.enabled)), len(rules)))
    for p in rules.problems[:3]:
        log("  纠正词典：%s" % p)
    new, tally = textfix.apply_blocks(blocks, rules)
    if tally:
        detail = "、".join("%s→%s×%d" % (w, r or "（删）", n)
                          for (w, r), n in sorted(tally.items(), key=lambda x: -x[1])[:6])
        log("  纠正词典命中 %d 处：%s" % (sum(tally.values()), detail))
    return new






def _srt_cues_from_doc(doc, fps, max_chars=12, clean=None, base_frame=0):
    """doc → SRT 的 [(开始秒, 结束秒, 文字), ...]：标准短行。

    ★ 为什么不能照抄 doc 的段：链式模式下 doc 的段是【官方转录结构】，
      官方一段可能几十秒、一百多字（实测 31 秒 / 130 字），
      直接写成一条根本不像字幕文件。
    ★ 拆法：用 doc 段自带的词槽（官方逐词时间，已铺到我们的文字上），
      断点落在词边界、时间取真实词时间 —— 和第三方字幕工具一个路子。
      没有词槽时退回按字数比例摊。
    ★ 文字一个都不改：先在【原文】上切行，切完再按标点策略洗每一行。
      反过来（先洗标点再切）会掉字：实测行首的逗号会被吃掉，
      「这挺好，就定下来了」变成「这挺好就定下来了」。
      实测同一份 doc，新旧两种写法拼起来的文字逐字一致（496 字 = 496 字）。
    """
    import asr_engine as _E
    if clean is None:
        clean = CHAIN.clean_out
    # ★ Start TC 非零：doc 的时间码是素材源时间（从 Start TC 起算），
    #   而伴随原视频的 SRT 要 0 基（从文件开头算），这里统一减掉基准。
    #   若 doc 实际是 0 基（首条比基准还小），不减，避免出现负时间。
    segs = doc.get("segments") or []
    base_s = _TC.frame_to_seconds(base_frame or 0, fps)
    if base_s > 0:
        try:
            first_seg = min(CHAIN.tc2s(s["start"], fps) for s in segs
                            if not CHAIN.is_placeholder(s.get("text"))
                            and s.get("start"))
        except Exception:
            first_seg = None
        if first_seg is not None and first_seg < base_s:
            base_s = 0.0
    cues = []
    for s in segs:
        if CHAIN.is_placeholder(s.get("text")):
            continue
        raw = s.get("text") or ""
        if not raw:
            continue
        try:
            st = CHAIN.tc2s(s["start"], fps) - base_s
            en = CHAIN.tc2s(s["end"], fps) - base_s
        except Exception:
            continue
        if en - st <= 1e-6:
            continue                    # 零时长段（官方原样保留，但没帧可显示）
        wrel = []
        for w in (s.get("words") or []):
            try:
                a = CHAIN.tc2s(w["start"], fps) - base_s - st
                b = CHAIN.tc2s(w["end"], fps) - base_s - st
            except Exception:
                continue                    # 官方没给词时间 → 跳过
            wrel.append((w.get("text") or "", a, b))
        try:
            pieces = _E.srt_cues_from_text(raw, st, en, wrel, max_chars)
        except Exception as e:
            log("  SRT 拆行失败（%s: %s），本段按原样写" % (type(e).__name__, e))
            pieces = [(st, en, raw)]
        for (a, b, tx) in pieces:
            t = clean(tx)
            if not t:
                continue
            cues.append((a, b, t))
    return cues






_CAP_WARNED = [""]
_SUBTITLE_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".sub", ".lrc", ".sbv")


def _is_subtitle_path(path):
    return os.path.splitext(str(path or ""))[1].lower() in _SUBTITLE_EXTS


_CAP_CACHE = [None, None]   # [rs 对象, (ok, msg)] —— IsStudio/GetVersionString 每轮各调一次纯属浪费


def _check_resolve_caps(rs):
    """前置能力检查 → (可用?, 原因)。免费版/过旧版本提前拦住，不白跑 ASR。"""
    if _CAP_CACHE[0] is rs and _CAP_CACHE[1] is not None:
        return _CAP_CACHE[1]
    is_studio = getattr(rs, "IsStudio", None)
    if callable(is_studio):
        try:
            studio = bool(is_studio())
        except Exception:
            studio = True
        if not studio:
            return False, "需要 DaVinci Resolve Studio（免费版不支持写转录）"
    gv = getattr(rs, "GetVersionString", None)
    ver = ""
    if callable(gv):
        try:
            ver = str(gv() or "").strip()
        except Exception:
            ver = ""
    if not ver:
        return False, "无法确认 Resolve 版本：直接注入钩子仅支持 DaVinci Resolve Studio 21.2.2"
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", ver)
    if not m:
        return False, "无法识别 Resolve 版本（%s）：直接注入钩子仅支持 21.2.2" % ver
    tup = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
    if tup != (21, 2, 2):
        return False, ("Resolve 版本不匹配（%s）：直接注入钩子只支持 21.2.2" % ver)
    _CAP_CACHE[0], _CAP_CACHE[1] = rs, (True, "")
    return True, ""





def _first_word_text(tr):
    """返回一份转录里第一个正常词的文本（跳过 (...)、换行标记）。"""
    for sg in (tr or {}).get("segments") or []:
        for w in sg.get("words") or []:
            t = w.get("text") or ""
            if t and t not in ("(...)", "\n", "\r"):
                return t
    return None


def _inject_ops_from_doc(doc, fps, drop_frame=False):
    """把转录 doc 摊平成 Resolve 内部词流（含 '\n' 分段标记与 '(...)' 静音标记）。

    ★ 2026-12-30 修正：Resolve 读回内部词流时按 '\n' 词元切段，但必须是
      连续两个 '\n'（单个会合并）；以前只在停顿 ≥1 秒处插标记，导致连续讲话
      的整个素材被并成一整段。现在每个 doc 段之间都写两个 '\n'；停顿 ≥1 秒
      时保留原来的 '(...)' 静音占位段，其余段间只写两个 '\n'。
    """
    ops = []
    prev_end = None
    for sg in (doc or {}).get("segments") or []:
        ws = []
        for w in sg.get("words") or []:
            txt = w.get("text") or ""
            try:
                sf = TR.tc_to_frame(w.get("start"), fps, drop_frame=drop_frame)
                ef = TR.tc_to_frame(w.get("end"), fps, drop_frame=drop_frame)
            except Exception:
                continue
            if ef <= sf:
                ef = sf + 1
            # 2026-12-30（自然断句方案B）：标点等级随词表传给钩子（WVS2），
            # 字幕文本保持「去除标点」时钩子仍可按原句读断行。
            try:
                pl = int(w.get("p") or 0)
            except (TypeError, ValueError):
                pl = 0
            ws.append({"t": txt, "s": sf / float(fps), "e": ef / float(fps),
                       "p": 0 if pl < 0 else (2 if pl > 2 else pl)})
        if not ws:
            continue
        start_s = ws[0]["s"]
        if prev_end is not None:
            gap = start_s - prev_end
            ops.append({"t": "\n", "s": prev_end, "e": prev_end})
            ops.append({"t": "\n", "s": prev_end, "e": prev_end})
            if gap >= 1.0 - 1e-6:
                ops.append({"t": "(...)", "s": prev_end, "e": start_s})
                ops.append({"t": "\n", "s": start_s, "e": start_s})
                ops.append({"t": "\n", "s": start_s, "e": start_s})
        ops.extend(ws)
        prev_end = ws[-1]["e"]
    return ops


def _official_and_segment_inject(media, doc, ops, blob, fps, df, doc_api=None):
    """先走官方 SetTranscription 刷新语言/说话人/媒体池缩略图徽标，再直注分段词流。

    官方 SetTranscription 会提交 UndoStack 动作并通知媒体池模型，缩略图左下角
    “已转录”徽标（Transcript）依赖这次官方提交；但官方把 doc 转内部词表时会把
    相邻短段合并，所以随后必须用 _inject_ops_from_doc（双 '\n' 标记）直注一次，
    才能同时保留短段显示与徽标。官方提交失败或不可用时不影响直注结果。
    返回 (ok, payload, cur2, blob_used)。
    """
    if direct is None:
        return False, {"m": "直接注入未启用"}, {}, blob
    if blob:
        try:
            direct.clear_prepared(blob)
        except Exception:
            pass
        try:
            # 2026-12-30 15:05（A1 修正）：清空后立刻重新登记同一份分段词表。
            # 官方 SetTranscription → Change Transcript::Do 内部会先写占位 "(...)"，
            # 并在同一次 Do 里触发「AI语音转录」文本对话框的读取链；只有 prepared
            # 里有词表时钩子才会在 SetSegments(ret 1f736fd) 把源换成 Qwen 词表
            # （native_commit replaced:true），对话框才读到真数据而不是占位。
            direct.register_blob(blob, ops)
        except Exception:
            pass
    try:
        # 官方提交按素材自身帧率校验时间码；doc_api 由调用方在素材帧率≠时间线帧率时单独构造。
        # 直接注入 ops 仍按时间线帧率编码，两者不能混用。
        # 传给官方 API 的 doc 必须去掉内部辅助键 p（只留契约字段 text/start/end）
        off_ok = bool(media.SetTranscription(
            TR.without_word_aux(doc_api if doc_api is not None else doc)))
        if off_ok:
            log("  官方提交完成：语言/说话人/媒体池缩略图徽标已刷新")
        else:
            log("  官方提交返回 False（跳过元数据刷新，继续直注）")
    except Exception as e:
        log("  官方提交异常（跳过元数据刷新，继续直注）：%s: %s" % (type(e).__name__, e))
    # 官方提交会重写内部词表（并合并相邻短段），重新读一次拿目标句柄再直注分段版
    seq0 = direct.state_seq()
    cur0 = media.GetTranscription() or {}
    first0 = _first_word_text(cur0)
    nw0 = sum(len(sg.get("words") or []) for sg in (cur0.get("segments") or []))
    blob_used = direct.wait_get(seq0, first_text=first0, timeout=1.5,
                                want_size=0 if nw0 == 0 else None) or blob
    job_id = direct.prepare_blob(blob_used, ops)
    ok, payload, cur2 = direct.trigger_and_inject(media, job_id)
    return ok, payload, cur2, blob_used


def do_direct(rs, worker, media, mpath, fps, cfg, tl_name="", tl_obj=None,
              why="", job_running=False):
    """单素材直接注入：Qwen 识别 → 拼词表 → 内部 SetSegments 换入 Resolve（不经过写 API）。"""
    base = os.path.basename(mpath)
    _touch_work()
    _pub(cfg, state="识别中…", timeline=tl_name, media=base, pct=1)
    takeover0 = (why == "官方转录被接管（Qwen 替换）")
    _saw_qh = [takeover0]   # 本轮是否经历过官方转录接管（含后台识别途中用户点了「转录」）

    def _qh_live():
        if _saw_qh[0]:
            return True
        if direct is not None:
            try:
                if direct.qhold_active():
                    _saw_qh[0] = True
                    return True
            except Exception:
                pass
        return False

    def _takeover_cancelled():
        if not _saw_qh[0] or direct is None:
            return False
        try:
            return not direct.qhold_active()
        except Exception:
            return False

    def _cancel_after_takeover(reason):
        log("  " + reason)
        _push_ui(-1)
        _pub(cfg, state="已取消", timeline=tl_name, media=base, pct=0)
        _WAIT[mpath] = {"t": time.time()}
        return "stopped"

    proj = rs.GetProjectManager().GetCurrentProject()
    df = _proj_drop_frame(proj, tl_obj)
    try:
        if _TC.is_df_tc(str(media.GetClipProperty("Start TC") or "")):
            df = True
    except Exception:
        pass

    key, cpath = _cache_key(media, mpath, cfg)
    _sig = _asr_sig(cfg)
    hit = _cache_get(key, disk_path=cpath, sig=_sig, need_words=False)
    _cur = {"state": "识别中…", "pct": 1}
    _pct_hi = [0]

    def _push_ui(pct, label=""):
        # 只有真接管（官方转录被挂起）才允许影响官方对话框的进度条/文案；
        # 普通后台识别的进度只写插件状态面板，绝不覆盖官方对话框。
        if direct is None:
            return
        if not takeover0 and not _qh_live():
            return
        try:
            direct.push_progress(pct, label)
        except Exception:
            pass

    def _pub_pct(pct):
        pct = max(1, min(99, int(pct)))
        if pct < _pct_hi[0]:
            pct = _pct_hi[0]
        else:
            _pct_hi[0] = pct
        _cur["state"] = "识别中 %d%%" % pct
        _cur["pct"] = pct
        _pub(cfg, state=_cur["state"], timeline=tl_name, media=base, pct=pct)
        _push_ui(pct)

    if takeover0:
        _push_ui(1, "正在准备…")

    def on_batch(cur, tot):
        if os.path.exists(STOP_FILE):
            raise Stopped()
        if _takeover_cancelled():
            raise _TakeoverCancelled()
        _qh_live()
        now = time.time()
        if now - _last_pub[0] >= 2.0:
            _last_pub[0] = now
            _pub_pct(10 + int(45 * cur / max(1, tot)))

    def on_prog(cur, tot):
        if os.path.exists(STOP_FILE):
            raise Stopped()
        if _takeover_cancelled():
            raise _TakeoverCancelled()
        _qh_live()
        now = time.time()
        if now - _last_pub[0] >= 2.0 or cur >= tot:
            _last_pub[0] = now
            _pub_pct(55 + int(44 * cur / max(1, tot)))

    _last_stage = [""]
    _stage_pct = [0]

    def on_stage(msg):
        if not msg or msg == _last_stage[0]:
            return
        _last_stage[0] = msg
        _cur["state"] = msg
        _cur["pct"] = 0
        try:
            _pub(cfg, state=msg, timeline=tl_name, media=base, pct=0)
        except Exception:
            pass
        if takeover0 or _qh_live():
            sp = _stage_pct[0]
            if "加载" in msg:
                sp = max(sp, 2)
            elif "提取" in msg:
                sp = max(sp, 5)
            elif "检测" in msg:
                sp = max(sp, 8)
            elif "识别" in msg:
                sp = max(sp, 10)
            if sp > _stage_pct[0]:
                _stage_pct[0] = sp
                _push_ui(sp, msg)

    import threading
    hb_stop = threading.Event()

    def _hb_loop():
        while not hb_stop.wait(2.0):
            if hb_stop.is_set():
                break
            try:
                with _STATUS_LOCK:
                    if hb_stop.is_set():
                        break
                    _pub(cfg, state=_cur["state"], timeline=tl_name, media=base,
                         pct=_cur["pct"])
                # 接管期间向钩子推保活进度：Qwen 长时间无回调（冷启动/单批很长）时，
                # 钩子的无进展看门狗（默认 30 秒）靠它区分「还在跑」与「服务失联」。
                if direct is not None and (takeover0 or _qh_live()):
                    try:
                        direct.push_progress(_cur["pct"], "", keepalive=True)
                    except Exception:
                        pass
            except Exception:
                pass

    words_abs = []
    did_asr = False
    if hit is not None:
        blocks = hit["blocks"]
        words_abs = hit.get("words") or []
        log("  命中识别缓存，直接构造注入词表")
    else:
        did_asr = True
        hb = threading.Thread(target=_hb_loop, daemon=True)
        hb.start()
        try:
            try:
                blocks = worker.transcribe(mpath, on_progress=on_prog, on_stage=on_stage,
                                           on_batch=on_batch, need_words=False)
            finally:
                # 先让心跳线程停下，再写终态；否则心跳可能在终态之后覆盖状态。
                hb_stop.set()
        except _TakeoverCancelled:
            return _cancel_after_takeover("接管已结束（用户取消/超时）：中止 Qwen 识别，不写入字幕")
        except Stopped:
            log("用户停止：中止当前识别")
            _push_ui(-1)
            _pub(cfg, state="已停止", timeline=tl_name, media=base, pct=0, running=0)
            return "stopped"
        except Exception as e:
            _LAST_FAIL[0] = "识别异常：%s: %s" % (type(e).__name__, e)
            log("  识别异常：%s: %s" % (type(e).__name__, e))
            _push_ui(-1)
            _pub(cfg, state="识别失败", timeline=tl_name, media=base, pct=0)
            return False
        if not blocks:
            stt = getattr(worker, "last_stats", None) or {}
            failed = int(stt.get("failed") or 0)
            if failed:
                err = str(stt.get("first_error") or "识别失败")
                _LAST_FAIL[0] = "识别失败：%s" % err
                _push_ui(-1)
                _pub(cfg, state="识别失败", timeline=tl_name, media=base, pct=0)
                return False
            log("  没有识别到字幕，记为无语音（不再重试）")
            _save_state(mpath, "EMPTY", 0, _cfg_sig(cfg))
            _push_ui(-1)
            _pub(cfg, state="无语音", timeline=tl_name, media=base, pct=0)
            return "empty"

        words_abs = (getattr(worker, "last_stats", None) or {}).get("words") or []
        _cache_put(key, blocks, words_abs, disk_path=cpath, sig=_sig,
                   need_words=bool(words_abs))

    blocks = _fix_dict(blocks, cfg)

    base_frame = _clip_start_frame(media, fps, df)
    cues = _source_time_cues(blocks, fps)
    try:
        # ★ 2026-12-30 16:40：doc 恒保留标点（转录编辑页/转录 blob 固定带标点）；
        # 「保留标点符号」开关只影响落轨字幕，由钩子在字幕行生成阶段按 qcheckKeep 去除。
        doc = TR.build_doc(cues, fps,
                           language=TR.doc_language(cfg.get("asr_lang")),
                           strip_punct=False,
                           base_frame=base_frame, drop_frame=df)
        doc = TR.format_doc_tc(doc, fps, df)
    except Exception as e:
        _LAST_FAIL[0] = "构造转录失败：%s: %s" % (type(e).__name__, e)
        log("  %s" % _LAST_FAIL[0])
        return False

    issues = TR.validate(doc, fps, drop_frame=df)
    if issues:
        _LAST_FAIL[0] = "转录结构不合规：" + "；".join(issues[:3])
        log("  %s" % _LAST_FAIL[0])
        _pub(cfg, state="注入失败", timeline=tl_name, media=base, pct=0)
        return False

    # SetTranscription 官方校验使用素材自身帧率（例如 22fps 素材 / 30fps 时间线）：
    # 按素材帧率另建一份时间码文档供官方提交，直接注入 ops 仍用上面按时间线帧率生成的 doc。
    doc_api = None
    clip_fps = _clip_fps(media, fps)
    if abs(clip_fps - fps) > 0.01:
        try:
            base_clip = _clip_start_frame(media, clip_fps, df)
            cues_clip = _source_time_cues(blocks, clip_fps)
            dc = TR.build_doc(cues_clip, clip_fps,
                              language=TR.doc_language(cfg.get("asr_lang")),
                              strip_punct=False,
                              base_frame=base_clip, drop_frame=df)
            dc = TR.format_doc_tc(dc, clip_fps, df)
            bad_clip = TR.validate(dc, clip_fps, drop_frame=df)
            if bad_clip:
                log("  素材帧率 %.3g 与时间线 %.3g 不同：官方提交文档按素材帧率校验失败（%s）"
                    % (clip_fps, fps, "；".join(bad_clip[:2])))
            else:
                doc_api = dc
                log("  素材帧率 %.3g 与时间线 %.3g 不同：官方提交按素材帧率编码时间码"
                    % (clip_fps, fps))
        except Exception as e:
            log("  构造素材帧率官方提交文档异常：%s: %s" % (type(e).__name__, e))

    nchars = sum(len(sg.get("text") or "") for sg in (doc.get("segments") or []))
    nsegs = len(doc.get("segments") or [])
    ops = _inject_ops_from_doc(doc, fps, df)
    if not ops:
        _LAST_FAIL[0] = "注入词表为空"
        log("  %s" % _LAST_FAIL[0])
        return False

    # 官方转录被接管（首次点击「转录」→ 挂起官方模型）：
    # 挂起期间直接把 Qwen 词表注入媒体转录 blob；注入成功后推 100%，钩子在 GUI 线程调用官方
    # 取消函数并放行挂起的 worker（官方模型不参与推理，对话框按取消收尾关闭）。
    qh_on = False
    if direct is not None:
        try:
            qh_on = bool(direct.qhold_active())
        except Exception:
            qh_on = False
    if takeover0 and not qh_on:
        # 识别（或命中缓存）期间用户在进度窗点了取消：不要事后把 Qwen 字幕写进去
        return _cancel_after_takeover("接管已结束（用户取消/超时）：放弃写入 Qwen 字幕")
    if _saw_qh[0] and not takeover0 and not qh_on:
        return _cancel_after_takeover("接管已结束（用户取消/超时）：放弃写入 Qwen 字幕")
    qh_inj = None
    if qh_on:
        qblob = ""
        try:
            seq0 = direct.state_seq()
            cur0 = media.GetTranscription() or {}
            # 只认本次等待之后钩子上报的新 getseg 事件；不能回退到 lastClear 的旧句柄
            # （旧句柄属于别的素材，注入会写到旧素材上，目标素材回读为空）。
            qblob = direct.wait_get(seq0, first_text=None, timeout=1.8)
            if not qblob and not (cur0.get("segments") or []):
                # 空转录首次点「转录」：GetTranscription 不调用 GetTranscriptionSegments，
                # 钩子拿不到 blob 指针。清空一次空转录（内容不变），迫使 Resolve 走
                # SetSegments(size=0)/GetTranscriptionSegments，从钩子事件带出 blob 指针。
                seq1 = direct.state_seq()
                media.ClearTranscription()
                qblob = direct.wait_get(seq1, first_text=None, timeout=1.8)
                if qblob:
                    log("  空转录首次接管：ClearTranscription 取得转录句柄 %s" % qblob)
                else:
                    log("  接管取转录句柄失败：ClearTranscription 后未见新的 getseg 事件")
        except Exception as e:
            log("  接管取转录句柄异常：%s" % e)
        if qblob:
            if _takeover_cancelled():
                return _cancel_after_takeover("接管已结束（写入前取消）：放弃写入 Qwen 字幕")
            _push_ui(99, "正在写入字幕…")
            try:
                job_id = direct.prepare_blob(qblob, ops)
                if _takeover_cancelled():
                    try:
                        direct.clear_prepared(qblob)
                    except Exception:
                        pass
                    return _cancel_after_takeover("接管已结束（注入前取消）：撤销待注入词表")
                okq, payloadq, cur2q = direct.apply_and_inject(media, qblob, job_id)
                if okq:
                    qnw = sum(len(sg.get("words") or []) for sg in (cur2q.get("segments") or []))
                    if qnw <= 0 or not (cur2q.get("segments") or []):
                        okq = False
                        payloadq = {"m": "回读为空（0 段 / 0 词），未写入目标素材"}
                    else:
                        qh_inj = (qblob, cur2q)
                        log("  接管注入成功：写入 %d 段 / %d 字，回读 %d 段 / %d 词（blob %s）"
                            % (nsegs, nchars, len(cur2q.get("segments") or []), qnw, qblob))
                if not okq:
                    log("  接管注入失败：%s" % (payloadq.get("m") if isinstance(payloadq, dict) else payloadq))
            except Exception as e:
                log("  接管注入异常：%s" % e)
        if qh_inj is None:
            # 注入没成功：解除接管，放行挂起的 worker 走官方模型（不让用户一直等）
            _push_ui(-1)
            log("  已放行官方转录（接管回退）")
            return "deferred"

    if qh_inj is not None:
        blob, cur2 = qh_inj
        ok = True
        payload = {}
        _push_ui(100)      # 触发钩子：取消官方对话框 + 放行 worker
        try:
            # 等 GUI 线程取消对话框并放行 worker（qrelease → qholdActive=False）后再保存/刷新
            tw = time.time()
            while time.time() - tw < 3.0 and direct.qhold_active():
                time.sleep(0.05)
            time.sleep(0.35)
        except Exception:
            pass
        # 对话框关闭后补一次官方提交（刷新缩略图“已转录”徽标/语言/说话人），
        # 再用双 '\n' 词流重注分段版，避免官方转换把相邻短段合并。
        try:
            ok_r, payload_r, cur_r, blob_r = _official_and_segment_inject(
                media, doc, ops, blob, fps, df, doc_api=doc_api)
            nwr = sum(len(sg.get("words") or []) for sg in (cur_r.get("segments") or []))
            if ok_r and nwr > 0 and (cur_r.get("segments") or []) and _same_text(doc, cur_r):
                cur2 = cur_r
                blob = blob_r
                log("  接管后官方刷新+分段重注成功：回读 %d 段 / %d 词（blob %s）"
                    % (len(cur_r.get("segments") or []), nwr, blob))
            else:
                log("  接管后官方刷新+分段重注失败（保留首次接管结果）：%s"
                    % (payload_r.get("m") if isinstance(payload_r, dict) else payload_r))
        except Exception as e:
            log("  接管后官方刷新+分段重注异常（保留首次接管结果）：%s" % e)
    else:
        # 只有本轮真跑了 Qwen 识别或正处于接管时才推 100%（普通命中缓存不推，避免盖住官方进度）
        if did_asr or qh_on:
            _push_ui(100)
        if job_running or _native_job(proj)[1]:
            log("  官方任务在跑：结果已缓存，等它结束再注入")
            _pub(cfg, state="已预识别，等官方任务结束", timeline=tl_name, media=base, pct=100)
            return "deferred"

        # 现场探测：调用读接口触发钩子，从钩子事件里拿当前素材对应的 blob 指针
        seq0 = direct.state_seq()
        cur = media.GetTranscription() or {}
        if not (cur.get("segments") or []):
            # Resolve 还没为这个素材建立转录结构（空转录不会调 GetTranscriptionSegments，
            # 钩子拿不到 blob）。Qwen 结果已识别并缓存：不计失败、不进失败退避；
            # 等 Resolve 建立转录（例如点原生「转录」）后下一轮自动注入。
            log("  尚无转录句柄：Qwen 结果已缓存，等待 Resolve 建立转录后自动注入（不计失败）")
            _pub(cfg, state=_WAIT_STATE, timeline=tl_name, media=base, pct=100)
            return "await_transcript"
        first_text = _first_word_text(cur)
        cur_words = sum(len(sg.get("words") or []) for sg in (cur.get("segments") or []))
        want_size = 0 if cur_words == 0 else None
        blob = direct.wait_get(seq0, first_text=first_text, timeout=2.0, want_size=want_size)
        if not blob:
            now = time.time()
            if now - float(_WAIT_LOG.get(mpath) or 0) >= 60.0:
                _WAIT_LOG[mpath] = now
                log("  暂时取不到素材注入句柄：下一轮自动重试（不计失败）")
            _pub(cfg, state="等待注入句柄（自动重试）", timeline=tl_name, media=base, pct=100)
            return "await_handle"

        _pub(cfg, state="写入中…", timeline=tl_name, media=base, pct=100)
        ok = False
        payload = {}
        cur2 = {}
        try:
            ok, payload, cur2, blob = _official_and_segment_inject(
                media, doc, ops, blob, fps, df, doc_api=doc_api)
        except Exception as e:
            ok, payload = False, {"m": "%s: %s" % (type(e).__name__, e)}

        if ok and not _same_text(doc, cur2):
            log("  注入后回读文字不一致，按当前句柄重试一次")
            try:
                seq1 = direct.state_seq()
                cur3 = media.GetTranscription() or {}
                first3 = _first_word_text(cur3)
                sizes3 = sum(len(sg.get("words") or []) for sg in (cur3.get("segments") or []))
                blob2 = direct.wait_get(seq1, first_text=first3, timeout=1.5,
                                        want_size=0 if sizes3 == 0 else None) or blob
                job_id = direct.prepare_blob(blob2, ops)
                ok, payload, cur2 = direct.trigger_and_inject(media, job_id)
                if ok and not _same_text(doc, cur2):
                    ok = False
                    payload = {"m": "回读文字与 Qwen 结果不一致"}
            except Exception as e:
                ok, payload = False, {"m": "%s: %s" % (type(e).__name__, e)}

        if not ok:
            msg = str(payload.get("m") if isinstance(payload, dict) else payload)
            _LAST_FAIL[0] = "直接注入失败：%s" % msg
            log("  %s" % _LAST_FAIL[0])
            _pub(cfg, state="注入失败", timeline=tl_name, media=base, pct=0)
            return False

    fp2, segs2 = _fp(cur2)
    rb_segs = len(cur2.get("segments") or [])
    rb_words = sum(len(sg.get("words") or []) for sg in (cur2.get("segments") or []))
    _save_state(mpath, fp2, segs2, _cfg_sig(cfg), tr=cur2)
    _FAIL.pop(mpath, None)
    _WAIT.pop(mpath, None)
    _WAIT_LOG.pop(mpath, None)
    log("  直接注入成功：写入 %d 段 / %d 字，回读 %d 段 / %d 词（词流 %d 项，blob %s）"
        % (nsegs, nchars, rb_segs, rb_words, len(ops), blob))

    _sp = bool(cfg.get("strip_punct", True))

    def _srt_txt(t):
        return TR.strip_punctuation(t) if _sp else CHAIN.clean_out(t)

    if cfg.get("srt_export", True):
        cues_srt = _srt_cues_from_doc(doc, fps, int(cfg.get("chars") or 12),
                                      _srt_txt, base_frame=base_frame)
        try:
            import asr_engine as _E
            srt_path = os.path.splitext(mpath)[0] + ".srt"
            _E.write_srt(cues_srt, srt_path)
            log("  SRT：%s（%d 条，与转录同一份）" % (srt_path, len(cues_srt)))
        except Exception as e:
            try:
                import asr_engine as _E
                srt_path = os.path.join(ROOT, "output",
                                        os.path.splitext(os.path.basename(mpath))[0] + ".srt")
                os.makedirs(os.path.dirname(srt_path), exist_ok=True)
                _E.write_srt(cues_srt, srt_path)
                log("  SRT（原目录不可写，改放这里）：%s（%d 条）" % (srt_path, len(cues_srt)))
            except Exception as e2:
                log("  写 SRT 失败（不影响转录）：%s / %s" % (e, e2))
    if qh_inj is None:
        _push_ui(-1)      # 接管路径已由 100 → 取消对话框收尾，不能再推 -1（会被当成失败回退官方）
    return True


def _direct_doc_from_blocks(blocks, fps, cfg, df, base_frame):
    """从 ASR 缓存 blocks 重建与 do_direct 相同的转录 doc（不启用 AI 校正）。"""
    blocks = _fix_dict(blocks, cfg)
    cues = _source_time_cues(blocks, fps)
    doc = TR.build_doc(cues, fps,
                       language=TR.doc_language(cfg.get("asr_lang")),
                       strip_punct=False,
                       base_frame=base_frame, drop_frame=df)
    return TR.format_doc_tc(doc, fps, df)


_PREP_CACHE = {}   # mpath -> {"key","sig","agent","blob","reg_id"} 上次已登记成功的词表信息


def _ensure_prepared(mi, mpath, fps, cfg, df):
    """把“已是我们写入”的素材词表登记到钩子，保证用户之后点原生「转录」时仍被 Qwen 接管。

    ★ 性能：旧实现每轮对每个已就绪素材都调一次 mi.GetTranscription()（跨脚本桥
      全量序列化几千词）并重建 ops；登记成功后其实什么都不用做。现在先看缓存 +
      代理状态：同一代理实例（agent pid 不变）里 prepared[blob].id 仍是上次登记的
      reg_id 就直接返回，彻底跳过 GetTranscription。
    """
    if direct is None or not cfg.get("direct_inject", True):
        return
    try:
        key, cpath = _cache_key(mi, mpath, cfg)
    except Exception:
        return
    sig = _asr_sig(cfg)
    try:
        agent_pid = int(direct.running_pid() or 0)
    except Exception:
        agent_pid = 0
    if agent_pid:
        ce = _PREP_CACHE.get(mpath)
        if ce is not None:
            if ce.get("agent") != agent_pid or ce.get("key") != key:
                _PREP_CACHE.pop(mpath, None)      # 代理换了/素材或配置变了：旧登记作废
            else:
                try:
                    prep = direct.state().get("prepared") or {}
                except Exception:
                    prep = {}
                curp = prep.get(ce.get("blob")) or {}
                if curp.get("id") == ce.get("reg_id"):
                    return
                _PREP_CACHE.pop(mpath, None)
    else:
        _PREP_CACHE.pop(mpath, None)
    hit = _cache_get(key, disk_path=cpath, sig=sig, need_words=False)
    if hit is None:
        return
    try:
        base_frame = _clip_start_frame(mi, fps, df)
        doc = _direct_doc_from_blocks(hit["blocks"], fps, cfg, df, base_frame)
        if TR.validate(doc, fps, drop_frame=df):
            return
        ops = _inject_ops_from_doc(doc, fps, df)
    except Exception:
        return
    if not ops:
        return
    seq0 = direct.state_seq()
    cur = mi.GetTranscription() or {}
    first = _first_word_text(cur)
    cur_words = sum(len(sg.get("words") or []) for sg in (cur.get("segments") or []))
    blob = direct.wait_get(seq0, first_text=first, timeout=1.2,
                           want_size=None if cur_words else 0)
    if not blob:
        return
    reg_id = "reg-" + hashlib.sha1(("%s|%s|%s" % (blob, sig, key)).encode()).hexdigest()[:12]
    direct.register_blob(blob, ops, reg_id=reg_id)
    if agent_pid:
        _PREP_CACHE[mpath] = {"key": key, "sig": sig, "agent": agent_pid,
                              "blob": blob, "reg_id": reg_id}


def run_direct(rs, worker, cfg, adopt=False):
    """单一模式：自动处理当前时间线上的素材（Qwen 识别 → 直接注入 Resolve 内存转录结构）。"""
    ok_cap, cap_msg = _check_resolve_caps(rs)
    if not ok_cap:
        if _CAP_WARNED[0] != cap_msg:
            _CAP_WARNED[0] = cap_msg
            log("环境不满足：%s" % cap_msg)
        return 0, 0, {"state": cap_msg}
    pm = rs.GetProjectManager()
    proj = pm.GetCurrentProject()
    if not proj:
        return 0, 0, {"state": "没有打开的工程"}
    tl = proj.GetCurrentTimeline()
    pname = proj.GetName() or ""
    if pname != _LOG_PROJECT[0]:
        _LOG_PROJECT[0] = pname
        _rotate_log(pname)
    if tl is None:
        return 0, 0, {"state": "没有打开时间线（把素材拖上时间线后自动处理）",
                      "timeline": "", "media": "", "queue": 0, "qi": 0}

    jstat, jrun = _native_job(proj)
    _JOB["status"] = jstat
    if jstat.strip().lower() in ("complete", "completed") \
            and _JOB.get("last", "").lower() not in ("complete", "completed"):
        _JOB_SEQ[0] += 1
        _FAIL.clear()          # 官方转录完成：清掉旧失败退避，下一轮用新句柄重试
    _JOB["last"] = jstat
    if jrun and _JOB.get("last_yield") != jstat:
        _JOB["last_yield"] = jstat
        log("官方正在转写（%s）：本轮只识别不注入，结果缓存到它结束" % jstat)
    if not jrun and _JOB.get("last_yield"):
        _JOB["last_yield"] = ""

    if direct is None or not cfg.get("direct_inject", True):
        return 0, 0, {"state": "直接注入未启用（direct_inject=false 或模块缺失）",
                      "timeline": tl.GetName() or "", "media": "", "queue": 0, "qi": 0}
    try:
        direct.ensure(cfg, log=log, project=pname)
    except Exception as e:
        log("直接注入代理管理异常：%s: %s" % (type(e).__name__, e))
    dst = direct.status()
    if not (dst.get("running") and dst.get("attached") and dst.get("hook_ready")):
        return 0, 0, {"state": "等待注入钩子连接 Resolve…", "timeline": tl.GetName() or "",
                      "media": "", "queue": 0, "qi": 0, "pending": 1}
    try:
        _QH_ACTIVE[0] = bool(direct.qhold_active())
    except Exception:
        _QH_ACTIVE[0] = False

    tlname = tl.GetName() or ""
    tl_fps = resolve_io.timeline_fps(tl)
    try:
        clips = TR.all_timeline_clips(tl)
    except Exception:
        clips = []
    seen, items = set(), []
    for c in clips:
        try:
            mi = c["item"].GetMediaPoolItem()
            if mi is None:
                continue
            path = mi.GetClipProperty("File Path") or ""
        except Exception:
            continue
        if not path or not os.path.exists(path) or _is_subtitle_path(path):
            continue
        try:
            uid = mi.GetUniqueId() or mi.GetName()
        except Exception:
            uid = path
        if uid in seen:
            continue
        seen.add(uid)
        items.append((mi, path, tl_fps))

    _paths = {p for _mi, p, _f in items}
    for _k in list(_WAIT):
        if _k not in _paths:
            _WAIT.pop(_k, None)
            _WAIT_LOG.pop(_k, None)

    todo = []
    keep = []
    df_keep = _proj_drop_frame(proj, tl)
    last_media, last_state = "", ""
    for mi, path, fps_use in items:
        base = os.path.basename(path)
        try:
            need, why = _needs_work(mi, path, _cfg_sig(cfg), job_seq=_JOB_SEQ[0])
        except Exception as e:
            log("素材 %s → 判定失败（%s: %s），本轮跳过" % (base, type(e).__name__, e))
            continue
        if _QH_ACTIVE[0] and (why == "还没有转录" or (not need and why in ("已就绪", "已替换"))):
            # 首次点击「转录」已挂起官方模型：无论素材之前是否已注入/等待句柄，立即用 Qwen 接管写入
            need, why = True, "官方转录被接管（Qwen 替换）"
        if not need:
            _WAIT.pop(path, None)
            keep.append((mi, path, fps_use))
        if adopt and not need:
            cur = mi.GetTranscription() or {}
            fpa, sega = _fp(cur)
            _save_state(path, fpa, sega, _cfg_sig(cfg), tr=cur)
            log("素材 %s → 接管（记为我们的）" % base)
            continue
        if adopt and need:
            cur = mi.GetTranscription() or {}
            if cur.get("segments"):
                fpa, sega = _fp(cur)
                _save_state(path, fpa, sega, _cfg_sig(cfg), tr=cur)
                log("素材 %s → 接管现有转录" % base)
                continue
        if not need:
            continue
        if why == "还没有转录":
            if path in _WAIT:
                last_media, last_state = base, _WAIT_STATE
                continue
        else:
            _WAIT.pop(path, None)
        skip, sreason = _fail_gate(path, cfg)
        if skip:
            log("素材 %s → %s" % (base, sreason))
            last_media, last_state = base, sreason
            continue
        if why != last_state or base != last_media:
            log("素材 %s → %s" % (base, why))
        last_media, last_state = base, why
        todo.append((mi, path, fps_use, why))

    # 已是我们写入的素材：把词表登记到钩子（持久），保证之后点原生「转录」仍被 Qwen 接管
    for mi, path, fps_use in keep:
        try:
            _ensure_prepared(mi, path, fps_use, cfg, df_keep)
        except Exception as e:
            log("登记已注入词表异常（%s）：%s: %s" % (os.path.basename(path), type(e).__name__, e))

    waiting = bool(jrun)
    if not todo:
        st = last_state or "没有需要处理的素材"
        _info = {"timeline": tlname, "media": last_media, "state": st,
                 "queue": 0, "qi": 0}
        if waiting:
            _info["waiting"] = 1
        return len(seen), 0, _info

    done = 0
    need_refresh = False
    total = len(todo)
    for qi, (mi, path, fps_use, why) in enumerate(todo, 1):
        if os.path.exists(STOP_FILE):
            log("发现 STOP 文件，停止")
            break
        log("开始处理（%d/%d）：%s" % (qi, total, os.path.basename(path)))
        last_media, last_state = os.path.basename(path), "识别中…"
        _Q["total"], _Q["idx"] = total, qi
        st = do_direct(rs, worker, mi, path, fps_use, cfg, tlname, tl,
                       why=why, job_running=jrun)
        if st is True:
            done += 1
            last_state = "已注入"
            need_refresh = True
            try:
                log("保存工程：%s" % pm.SaveProject())
            except Exception as e:
                log("保存工程失败：%s" % e)
        elif st == "deferred":
            last_state = "已预识别，等官方任务结束"
            waiting = True
        elif st == "empty":
            last_state = "无语音"
        elif st == "stopped":
            last_state = "已停止"
            break
        elif st == "await_transcript":
            _WAIT[path] = {"t": time.time()}
            last_state = _WAIT_STATE
        elif st == "await_handle":
            last_state = "等待注入句柄（自动重试）"
        else:
            try:
                dst2 = direct.status()
            except Exception:
                dst2 = {}
            ready2 = bool(dst2.get("running") and dst2.get("attached")
                          and dst2.get("hook_ready"))
            if ready2:
                last_state = "注入失败"
                _fail_note(path, cfg, _LAST_FAIL[0])
            else:
                # 代理未就绪/瞬态断开不计失败，下一轮自动重试
                last_state = "注入代理未就绪（下轮重试）"
    if need_refresh:
        how = _force_refresh(rs, cfg)
        if how != "none":
            log("已触发面板刷新（%s）" % how)
    _info = {"timeline": tlname, "media": last_media, "state": last_state,
             "queue": total, "qi": total}
    if waiting:
        _info["waiting"] = 1
    return len(seen), done, _info


def _resolve_proc_age():
    """Resolve.exe 进程已运行秒数；查不到返回 None。
    Resolve 启动后约 40~60 秒才完成工程加载/脚本服务器就绪，过早调用 scriptapp
    会让本次会话脚本接口失效，所以进程太新时先等待。"""
    try:
        pid = resolve_io._find_resolve_pid()
        if pid is None:
            import subprocess
            si, flags = None, 0
            if os.name == "nt":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0
                flags = 0x08000000
            r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Resolve.exe", "/NH", "/FO", "CSV"],
                               capture_output=True, timeout=10, startupinfo=si, creationflags=flags)
            pid = 0
            for ln in (r.stdout or b"").decode("mbcs", "ignore").splitlines():
                parts = [x.strip().strip('"') for x in ln.split('","')]
                if len(parts) >= 2 and parts[0].lower() == "resolve.exe":
                    try:
                        pid = int(parts[1])
                        break
                    except ValueError:
                        pass
        if not pid:
            return None
        import ctypes, ctypes.wintypes as wt
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)
        if not h:
            return None
        try:
            c, e, kt, u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
            if not k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(u)):
                return None
            created = ((c.dwHighDateTime << 32) | c.dwLowDateTime) / 1e7 - 11644473600
            return max(0.0, time.time() - created)
        finally:
            k.CloseHandle(h)
    except Exception:
        return None


def _stop_old_voice_swap():
    """旧版 VoiceSwap 若存在，写它的 STOP 文件让它优雅退出（不改旧目录的程序/配置/菜单）。
    开机自启时旧版守护可能晚于本进程启动：主循环每轮都会补写，确保它退出。"""
    try:
        old = os.path.join(os.path.dirname(ROOT), "VoiceSwap")
        if not os.path.isdir(old):
            return
        stop = os.path.join(old, "STOP")
        if not os.path.exists(stop):
            with open(stop, "w", encoding="utf-8") as f:
                f.write("1")
            log("检测到旧版 VoiceSwap：已写旧版 STOP，避免两个守护同时抢写转录")
    except Exception:
        pass


def main():
    once = "--once" in sys.argv
    adopt = "--adopt" in sys.argv
    cfg = load_cfg()
    if not cfg.get("enabled", True):
        log("config.json 里 enabled=false，退出")
        return 0

    # 单实例：开机自启 + 手动点启动 + 监视器重试 可能同时拉起多个，串起来会互相打架。
    # 以命名互斥量为准（内核原子、进程崩溃自动释放）；只有拿不到 API 时才退回旧心跳检查。
    if not once:
        _mut = _acquire_single_instance()
        if _mut == "busy":
            log("已有守护进程持有单实例互斥量，本进程退出（pid=%d）" % os.getpid())
            return 0
        if _mut == "noapi":
            try:
                with open(HB_FILE, "r", encoding="utf-8") as f:
                    last = float((f.read() or "0").strip() or 0)
                if time.time() - last < 60:
                    log("已有守护进程在运行（心跳 %d 秒前），本进程退出" % (time.time() - last))
                    return 0
            except (OSError, ValueError):
                pass
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(PID_FILE, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except OSError:
            pass

    _stop_old_voice_swap()
    log("AsrDirect 守护启动 v%s（每 %s 秒检查一次，%s）"
        % (DAEMON_VERSION, cfg.get("check_sec"), "单次模式" if once else "常驻"))
    # 字幕联动线程（v1.0.0 起并入守护进程：原 subsync.py worker 进程不再单独启动）
    _ss_runner = None
    if SS is not None:
        try:
            _ss_runner = SS.Runner(log=log, get_cfg=load_cfg, events_file=SUBSYNC_EVENTS)
            _ss_runner.start()
        except Exception as e:
            log("字幕联动线程启动失败：%s: %s" % (type(e).__name__, e))
            _ss_runner = None
    else:
        log("WARN subsync 模块不可用，字幕联动未启用")
    try:
        worker = Worker(cfg)
    except Exception as e:
        # 配置里写了不存在的后端名之类：不能让守护直接崩掉
        log("后端初始化失败，回退本地模型：%s: %s" % (type(e).__name__, e))
        cfg["backend"] = "local-qwen3"
        worker = Worker(cfg)
    info = {}
    _START_TS = time.time()
    _rs0 = resolve_io.resolve_running()
    _RS_SEEN = [bool(_rs0)]
    _RS_GONE = [None]
    # 守护启动/检测到 Resolve 新出现后先等 10 秒再首次连接脚本：
    # Resolve 启动早期（项目管理器/加载工程）脚本服务器握手会失败，
    # 失败后本次 Resolve 会话里外部脚本会一直连不上。
    _RS_APPEAR_TS = [time.time()]
    # ★ 状态文件只允许 _pub 写：字段集恒定，面板才不会把「字段缺了」误当成
    _pub(cfg, state="启动中", timeline="", media="")
    _LAST_WHY = ""            # 上一次"连不上"的原因，用于避免重复刷同样的详细日志
    _NO_RS = {"n": 0, "log_t": 0.0}   # Resolve 连续连不上的次数 / 上次打日志时刻
    _SVC = {"since": 0.0, "abort": 0.0, "hold": False}

    def _svc_health_check(proc_on, round_ok):
        """① 脚本服务健康检查：Resolve 在跑但脚本连接连续失败，而钩子还挂着转录接管
        （qholdActive，面板卡在「Qwen 转录中」）→ 让代理通知钩子中止接管、放行界面。
        返回要写入面板的状态文案；无事可做返回 None。"""
        if round_ok or not proc_on:
            _SVC["since"] = 0.0
            _SVC["abort"] = 0.0
            _SVC["hold"] = False
            return None
        now = time.time()
        if not _SVC["since"]:
            _SVC["since"] = now
        try:
            st = (direct.state() if direct is not None else None) or {}
            hold = bool(st.get("qholdActive"))
        except Exception:
            hold = False
        _SVC["hold"] = hold
        if not hold:
            return None
        lost = now - _SVC["since"]
        if lost < 6 or (now - _SVC["abort"] if _SVC["abort"] else 999) < 8:
            return None
        _SVC["abort"] = now
        ok = False
        try:
            ok = direct.abort_takeover("svc-down")
        except Exception:
            ok = False
        log("脚本连接不可用已 %d 秒且转录接管仍挂着：%s"
            % (int(lost), "已通知代理中止接管（不交回官方转录）" if ok else "通知代理中止接管失败"))
        return "脚本连接不可用，已中止卡住的转录"
    while True:
        rs = None
        cfg = load_cfg()          # ★ 每轮重读：UI 改设置立即生效
        cfg = _apply_ui_toggle(cfg)
        # 随 Resolve 启停：Resolve 退出（或监视器写 STOP）后守护退出
        _auto_exit = bool(cfg.get("auto_exit_with_resolve", True))
        _stop_old_voice_swap()
        # 随 DaVinci 启停：进程不在 → 退出；刚启动等待 Resolve 出现，超时也退出
        _proc_on = resolve_io.resolve_running()
        if _proc_on is None:
            # 查询失败（tasklist 超时等）：不据此判断 Resolve 已退出
            _RS_GONE[0] = None
        elif _proc_on:
            if not _RS_SEEN[0]:
                _RS_APPEAR_TS[0] = time.time()
                _RS_SEEN[0] = True
            elif _RS_GONE[0] is not None:
                _RS_APPEAR_TS[0] = time.time()
            _RS_GONE[0] = None
        else:
            if _RS_SEEN[0]:
                if _RS_GONE[0] is None:
                    _RS_GONE[0] = time.time()
                elif (time.time() - _RS_GONE[0] > 12
                      and _auto_exit):
                    log("Resolve 已退出：AsrDirect 守护随之退出")
                    info = {"state": "已停止（Resolve 已关闭）"}
                    break
            elif (time.time() - _START_TS > 120
                  and _auto_exit):
                log("等待 Resolve 启动超时（120 秒）：AsrDirect 守护退出")
                info = {"state": "已停止（等待 Resolve 超时）"}
                break
        # ★ 换了识别模型 / 对齐器设备 → 重建后端（否则新设置不生效）
        try:
            worker.sync_backend(cfg)
        except Exception as e:
            log("重建后端失败：%s: %s" % (type(e).__name__, e))
        # 配置关闭 direct_inject 时这里只负责停掉已运行的代理；
        # 启用时等连上 Resolve 并通过版本门禁后再启动（避免不兼容版本上挂钩）。
        if direct is not None and not cfg.get("direct_inject", True):
            try:
                direct.ensure(cfg, log=log)
            except Exception as e:
                log("直接注入代理管理异常：%s: %s" % (type(e).__name__, e))
        if direct is not None and cfg.get("direct_inject", True) and _proc_on:
            # 提前挂载：Resolve 一出现就拉起代理并 attach（代理内部按 150ms 重试），
            # 不等脚本服务器就绪，保证用户第一次点「转录」时钩子已经在位。
            try:
                direct.ensure(cfg, log=log)
            except Exception as e:
                log("提前启动直接注入代理异常：%s: %s" % (type(e).__name__, e))
        if os.path.exists(STOP_FILE):
            log("发现 STOP 文件，退出")
            # ★ 把闩拔掉再退：否则这个残留的 STOP 会让下一次启动秒退
            #   （面板的「启动」会自己删，但开机自启 / 手动启动不会删）
            try:
                os.remove(STOP_FILE)
            except OSError:
                pass
            break
        _round_ok = False
        try:
            if _RS_APPEAR_TS[0] is not None:
                _el = time.time() - _RS_APPEAR_TS[0]
                _wait_ready = _el < 10
                if not _wait_ready:
                    _age = _resolve_proc_age()
                    if _age is None:
                        _wait_ready = _el < 45
                    elif _age < 55:
                        _wait_ready = True
                if _wait_ready:
                    info = {"state": "等待 Resolve 就绪…"}
                    raise _WaitResolve()
            # ★ 2026-12-28：Resolve 没开时不再每轮刷两行日志 —— 首次/每 5 分钟
            #   记一次，中间轮次静默探测（connect 传空 log），等待时间指数退避。
            now_c = time.time()
            quiet = (_NO_RS["n"] > 0 and now_c - _NO_RS["log_t"] < 300)
            rs = resolve_io.connect(log=(lambda m: None) if quiet else log)
            if rs:
                _round_ok = True
                _RS_APPEAR_TS[0] = None
                if _NO_RS["n"]:
                    log("已重新连上 Resolve（此前连续失败 %d 次）" % _NO_RS["n"])
                _NO_RS["n"], _NO_RS["log_t"] = 0, 0.0
                _LAST_WHY = ""
                _ok_cap, _cap_msg = _check_resolve_caps(rs)
                if not _ok_cap:
                    if _CAP_WARNED[0] != _cap_msg:
                        _CAP_WARNED[0] = _cap_msg
                        log("环境不满足：%s" % _cap_msg)
                    if direct is not None and direct.running_pid():
                        try:
                            direct.stop(log=log)
                        except Exception as e:
                            log("停止不兼容的直接注入代理失败：%s: %s" % (type(e).__name__, e))
                    info = {"state": _cap_msg}
                    n, done = 0, 0
                else:
                    if direct is not None:
                        try:
                            _p = rs.GetProjectManager().GetCurrentProject()
                            direct.ensure(cfg, log=log, project=(_p.GetName() if _p else ""))
                        except Exception as e:
                            log("直接注入代理项目切换处理失败：%s: %s" % (type(e).__name__, e))
                    n, done, info = run_direct(rs, worker, cfg, adopt=adopt)
                    log("本轮：检查 %d 个素材，处理 %d 个" % (n, done))
                # 空闲卸载：没有活、也没有官方任务在等时，把模型显存还给 Resolve
                if done:
                    _touch_work()
                elif (not info.get("waiting") and not info.get("pending")
                      and not info.get("queue")):
                    _idle_unload(worker, cfg)
            else:
                why = getattr(resolve_io, "LAST_ERROR", "") or "原因未知"
                info = {"state": "连不上 Resolve"}
                # Resolve 没开就干不了活：把模型显存也让出来
                _idle_unload(worker, cfg)
                _NO_RS["n"] += 1
                if not quiet:
                    _NO_RS["log_t"] = now_c
                    if why != _LAST_WHY:
                        _LAST_WHY = why
                        log("连不上 Resolve：%s（之后静默退避重试，最长 60 秒一轮）" % why)
                    else:
                        log("连不上 Resolve（%s），已连续 %d 次，静默重试中"
                            % (why, _NO_RS["n"]))
        except _WaitResolve:
            _round_ok = False
        except (TypeError, AttributeError) as e:
            # Resolve 退出/连接失效时脚本对象会变成 None 或方法消失（例如
            # 'NoneType' object is not callable）；安静记录状态并等待下一轮重连。
            _round_ok = False
            info = {"state": "Resolve 连接已断开（等待重连）"}
            log("本轮连接失效（Resolve 可能已退出）：%s: %s"
                % (type(e).__name__, e))
        except Exception as e:
            _round_ok = False
            info = {"state": "异常：%s" % e}
            log("本轮异常：%s: %s" % (type(e).__name__, e))
            log(traceback.format_exc().strip())
        _svc_note = _svc_health_check(_proc_on, _round_ok)
        if _svc_note:
            info["state"] = _svc_note
        _pub(cfg,
              timeline=info.get("timeline", ""),
              media=info.get("media", ""),
              state=info.get("state", ""))
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(HB_FILE, "w", encoding="utf-8") as f:
                f.write("%d" % int(time.time()))
        except OSError:
            pass
        if once:
            break
        # 可被「立即检查」/「停止」打断的等待
        wait = max(3, int(cfg.get("check_sec") or 10))
        if info.get("waiting"):
            # 官方任务正在跑：1 秒看一次，它一结束就立刻接手
            wait = 1
        elif info.get("pending"):
            # 有素材要处理 → 3 秒一轮
            wait = 3
        if rs is None:
            if _auto_exit:
                # 随 DaVinci 启动模式：Resolve 可能在加载中，2 秒一轮快速接上
                wait = 2
            else:
                # ★ Resolve 没开：指数退避 10s→20s→40s→60s（封顶），别每 10 秒空转
                wait = min(60, wait * (2 ** min(max(_NO_RS["n"] - 1, 0), 3)))
        if _SVC["hold"]:
            wait = min(wait, 3)   # 接管还挂着但脚本不通：3 秒一轮，尽快发现并中止
        t0 = time.time()
        while time.time() - t0 < wait:
            # 有信号文件（立即检查/停止/UI 改了设置）就马上醒，
            # 否则用户点了模式要等 10 秒才看到颜色变化
            if any(os.path.exists(p) for p in _SIGNALS):
                break
            time.sleep(0.5)
        if os.path.exists(CHECK_FILE):
            try:
                os.remove(CHECK_FILE)
            except OSError:
                pass
        if os.path.exists(TRANSCRIBE_FLAG):
            try:
                os.remove(TRANSCRIBE_FLAG)
            except OSError:
                pass
    if direct is not None:
        try:
            direct.stop(log=log)
        except Exception as e:
            log("停止直接注入代理失败：%s: %s" % (type(e).__name__, e))
    if _ss_runner is not None:
        try:
            _ss_runner.stop()
            _ss_runner.join(timeout=2.5)
        except Exception:
            pass
    # ★ 退出时也要写全字段：只写 running/state 的话，面板会把模式开关
    #   和模式专属设置全读成"没有" → 停止后看起来像全被关掉了
    _pub(cfg, state="已停止", running=0, pct=0)
    # ★ 退出时清掉心跳：否则 60 秒内重启会被单实例检查挡掉（表现为"启动没反应"）
    #   PID 文件只在内容仍是本进程号时才删：--once 诊断实例不得删掉常驻守护的 pid 文件
    for p in (HB_FILE, PID_FILE):
        try:
            if p == PID_FILE:
                with open(p, "r", encoding="utf-8") as f:
                    if (f.read() or "").strip() != str(os.getpid()):
                        continue
            os.remove(p)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
