# -*- coding: utf-8 -*-
"""状态文件：守护进程靠它记住"这份转录是我们写的"。

为什么单独成一个模块
--------------------
导回字幕（srt_roundtrip）写完 Resolve 之后，必须把**回读到的**新指纹写进
同一个状态文件。否则守护下一轮（10 秒内）会拿旧指纹比对，判定"转录不是
我们的"，把你刚改好的文字整份重写成原始 ASR 结果 —— 改完看着对，回头又
变回错字。两边共用这一份实现，就不会各算各的指纹。

状态文件内容（state/<sha1(路径)前16位>.json）：
    path      素材绝对路径
    mtime     素材修改时间（秒）
    size      素材大小
    fp        转录内容指纹（所有 word 文字拼起来取 sha1 前 16 位）
    segments  段数
    sig       识别风格 + 纠正词典签名（任一改动就重做）
    struct    结构指纹（段数 + 每段起止 + speaker，不含文字）
    job_seq   官方转录任务序号（对不上就重新读一遍转录确认）
    t         写入时刻
"""
import hashlib
import io
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATE_DIR = os.path.join(ROOT, "state")

try:
    import textfix
except ImportError:            # 极端情况（被单独拷走）：词典签名退化为 d0
    textfix = None




def base_sig(cfg):
    """识别风格指纹：字符数 / 去标点 / **识别模型**。

    ★ 模型必须算进来（2026-12-12 修复）：以前只有 chars + strip_punct，于是切模型后
      守护进程内的 _DOC_CACHE 仍然命中旧模型的识别块 —— 界面和状态都写着
      1.7B，写回去的还是 0.6B 的文字（实测指纹与 0.6B 首跑完全一致）。
      放进指纹后，切模型 = 设置变了 → 该素材按新模型重做（README 承诺的行为）。
    """
    model = str(cfg.get("model") or cfg.get("asr_model") or "").strip().lower() or "default"
    s = "c%s-p%d-m%s-l" % (int(cfg.get("chars") or 12),
                           1 if cfg.get("strip_punct") else 0, model)
    # ★ 2026-12-13：语言/热词会改变识别结果，必须进指纹；但默认值不加后缀，
    #   保证老素材升级后不会因为签名变了而全部重跑一遍。
    lang = str(cfg.get("asr_lang") or "").strip().lower()
    if lang and lang not in ("chinese", "zh", "zh-cn", "zh_cn"):
        s += "-L" + lang.replace(" ", "")
    prompt = str(cfg.get("asr_prompt") or "").strip()
    if prompt:
        s += "-H" + hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:8]
    return s


def asr_sig(cfg):
    """ASR 产物签名：只包含真正会改变【原始识别块/逐字时间】的设置。

    ★ 2026-12-28：从 base_sig 拆出来给识别缓存（daemon 内存 + 磁盘）用。
      base_sig 里带 strip_punct 是为了让状态判定"设置改了要重做"；但去标点
      只在建 doc / SRT 时才生效（daemon.py:build_doc / _chain_doc），根本
      不进识别。以前缓存的键用的是 base_sig，于是切换「去除标点」必然
      未命中，得重新走一遍 ffmpeg + VAD + 分段重建（改词典若过了内存
      缓存有效期或重启过也是一样）。
      模型 / 语言 / 热词 / 每行字数（识别阶段就切行）/ 批量大小会改变识别
      块本身，必须留在签名里。词典、AI 校正、去标点都不在这里。
    """
    model = str(cfg.get("model") or cfg.get("asr_model") or "").strip().lower() or "default"
    s = "m%s-c%s" % (model, int(cfg.get("chars") or 12))
    lang = str(cfg.get("asr_lang") or "").strip().lower()
    if lang and lang not in ("chinese", "zh", "zh-cn", "zh_cn"):
        s += "-L" + lang.replace(" ", "")
    prompt = str(cfg.get("asr_prompt") or "").strip()
    if prompt:
        s += "-H" + hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:8]
    batch = str(cfg.get("asr_batch") or 4).strip().lower() or "4"
    s += "-b" + batch
    # ★ 2026-12-29：抽取音频补时间间隙的修订（-t2）。旧缓存里的逐字时间是
    #   压缩过的（1229 片尾早 3 秒），必须让旧缓存键失效重跑一次识别。
    s += "-t2"
    return s


def dict_sig(cfg=None):
    """词典签名。带上启用分组：切领域也要让已有素材按新设置重写。"""
    groups = (cfg if isinstance(cfg, dict) else {}).get("dict_groups")
    return textfix.sig(groups=groups) if textfix else "d0"


# ★ 对齐算法修订号：改了切点/占位段补入等对齐逻辑后 +1，让已有素材按
#   已保存的官方基线自动重对齐一次（只改 doc/SRT 文字，不重跑 ASR）。
#   必须放在 sig() 而不是 base_sig()：base_sig 是识别风格指纹（有测试固定
#   格式），sig 才是"要不要重做"的状态指纹。
# 2026-12-30：分段规则回退为「停顿 ≥1 秒换段」（去掉 28 字/句末标点切分），
# 已有素材需要按新结构重做一次，故 +1。
ALIGN_REV = "a5"


def sig(cfg):
    """状态指纹 = 识别风格 + 纠正词典（含分组选择）+ 对齐修订号。"""
    return "%s|%s|%s" % (base_sig(cfg), dict_sig(cfg), ALIGN_REV)


def fp(tr):
    """转录内容指纹：所有 word 文本拼起来取 sha1，再带段数。"""
    segs = (tr or {}).get("segments") or []
    text = "".join(w.get("text", "") for s in segs for w in (s.get("words") or []))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16], len(segs)


def struct(tr):
    """结构指纹：段数 + 每段起止 + speaker，**不含文字、也不含词级时间**。

    用途是区分两件外观相似的事：
      - 官方重新转录了 → 段边界一定变 → 结构指纹变 → 该重做；
      - 有人只把文字改了（Resolve 面板里改字、别的脚本写文字）→ 结构指纹不变
        → 这是他想要的结果，不能拿原始 ASR 盖回去。
    故意不含词级时间：Resolve 在文字长度变化时会自己重算词时间，
    把它算进来会让"改了一个字"看起来像"重新转录"。
    """
    segs = (tr or {}).get("segments") or []
    parts = ["%s~%s~%s" % (s.get("start") or "", s.get("end") or "",
                           s.get("speaker") or "") for s in segs]
    raw = "%d#%s" % (len(segs), ";".join(parts))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def head(tr, n=24):
    """开头文字指纹（前 n 个字，跳过静音/换行占位）。

    用于识别人工改字（含在 Resolve 里拆分/合并段落）：只要开头文字没变、
    官方任务序号也没变，就认为文字是人工改的，保留现文字不拿原始 ASR 盖回去。
    """
    segs = (tr or {}).get("segments") or []
    parts = []
    for s in segs:
        for w in (s.get("words") or []):
            t = str(w.get("text") or "")
            if not t or t in ("(...)", "\n", "\r"):
                continue
            parts.append(t)
    text = "".join(parts).replace("\n", "").replace("\r", "").strip()
    return text[:n]


def state_path(media_path):
    h = hashlib.sha1(os.path.abspath(media_path).encode("utf-8", "replace")).hexdigest()[:16]
    return os.path.join(STATE_DIR, h + ".json")


def load(media_path):
    try:
        with io.open(state_path(media_path), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def save(media_path, fp_value, segs, sig_value="", job_seq=None, struct_value="",
         tr=None, head_value=None):
    """写状态。job_seq=None 时沿用旧状态里的序号（导回字幕走这条）。

    struct_value 给空就沿用旧值 —— 老调用点（只关心文字指纹）不会把结构指纹抹掉。
    tr 给了就按它算开头文字指纹 head；head_value 可显式覆盖。
    原子写：先写同目录临时文件，再 os.replace 换上去，避免半截 JSON。
    """
    try:
        st = os.stat(media_path)
    except OSError:
        return False
    old = load(media_path) or {}
    if not isinstance(old, dict):
        old = {}
    if job_seq is None:
        job_seq = old.get("job_seq")
    if not struct_value:
        struct_value = old.get("struct") or ""
    if head_value is not None:
        head_v = head_value
    elif tr is not None:
        head_v = head(tr)
    else:
        head_v = old.get("head") or ""
    if fp_value == "EMPTY":
        head_v = ""
    p = state_path(media_path)
    tmp = "%s.%d.tmp" % (p, os.getpid())
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump({"path": os.path.abspath(media_path),
                       "mtime": int(st.st_mtime), "size": st.st_size,
                       "fp": fp_value, "segments": segs, "sig": sig_value,
                       "struct": struct_value, "job_seq": job_seq,
                       "head": head_v,
                       "t": int(__import__("time").time())}, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
